"""
AI News Scheduler - 调度器模块

支持定时任务、手动运行、进度显示
"""

import time
import signal
import sys
import logging
from datetime import datetime, timedelta
from typing import Callable

from src.config import load_config, get_scheduler_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _refetch_more(current: list, limit: int = 30) -> list:
    """再抓一轮素材并与原素材合并（只增不减，按 URL/标题去重）。

    用于"素材太薄"：模型写不出人味往往是因为素材里没数字可写，多给一份素材
    比把同一份重写第三次有用。补抓失败就维持原样，不因此中断流水线。
    """
    from src.fetcher import fetch_news

    try:
        fresh = fetch_news()
    except Exception as e:
        logger.warning(f"补抓素材失败，沿用原有素材: {e}")
        return current

    seen = {item.url or item.title for item in current}
    merged = list(current)
    for item in fresh:
        key = item.url or item.title
        if key and key not in seen:
            seen.add(key)
            merged.append(item)
    return merged[:limit]


def failure_kind(reason: str) -> str:
    """按失败原因分桶：闸门拦稿和"网络挂了"要能分开统计。"""
    text = str(reason)
    if "工具级变化" in text:
        return "gate_no_tool_change"
    if "标题不合格" in text:
        return "gate_title"
    if "可复制块" in text:
        return "gate_no_copyable"
    if "AI 味" in text:
        return "ai_tone"
    if "JSON 解析失败" in text or "被截断" in text:
        return "llm_bad_output"
    if "invalid ip" in text or "白名单" in text:
        return "wechat_ip"
    if "LLM" in text or "API Key" in text:
        return "llm_unavailable"
    return "run_failed"


def _notify_failure(reason: str, kind: str = "") -> None:
    """失败要有声音。定时任务跑在后台，日志没人看；

    AI 味门禁/LLM 失败都会让当天"没稿"，不说一声就和网络挂掉分不出来。
    复用已有的监控通道（未配置 webhook 时是 no-op），且通知本身出错不得影响主流程。
    """
    try:
        from src.monitoring import record_alert, send_run_notification

        send_run_notification("error", {"error": reason})
        record_alert(reason, kind=kind or failure_kind(reason))
    except Exception as e:
        logger.warning(f"失败通知发送失败（不影响主流程）: {e}")


class Scheduler:
    """定时任务调度器"""

    def __init__(self, task_func: Callable):
        self.task_func = task_func
        self.running = False
        config = load_config()
        scheduler_config = get_scheduler_config(config)

        self.target_time = scheduler_config.get("time", "08:00")
        self.timezone = scheduler_config.get("timezone", "Asia/Shanghai")
        self.interval_days = int(scheduler_config.get("interval_days", 1))
        self.enabled = scheduler_config.get("enabled", False)

        # 真正按配置时区计算（此前 timezone 只打日志、不生效）
        try:
            from zoneinfo import ZoneInfo

            self.tz = ZoneInfo(self.timezone)
        except Exception as e:
            logger.warning(f"时区 {self.timezone!r} 不可用（{e}），回退本机时区")
            self.tz = None

        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _now(self) -> datetime:
        """当前时间（配置时区；不可用时回退本机时区）。"""
        if self.tz is not None:
            return datetime.now(self.tz)
        return datetime.now()

    def _signal_handler(self, signum, frame):
        logger.info("\nReceived shutdown signal. Stopping...")
        self.running = False
        sys.exit(0)

    def run(self):
        if not self.enabled:
            logger.info("Scheduler is disabled in config.yaml")
            logger.info("Set scheduler.enabled: true to enable daily scheduling")
            return

        logger.info("=" * 50)
        tz_note = str(self.tz) if self.tz is not None else "本机时区"
        logger.info(
            f"Scheduler started - Every {self.interval_days} day(s) at {self.target_time} ({tz_note})"
        )
        logger.info("=" * 50)

        self.running = True

        while self.running:
            now = self._now()
            target_hour, target_minute = map(int, self.target_time.split(":"))

            target = now.replace(
                hour=target_hour, minute=target_minute, second=0, microsecond=0
            )

            if now >= target:
                target = target + timedelta(days=self.interval_days)

            wait_seconds = (target - now).total_seconds()
            next_run = target.strftime("%Y-%m-%d %H:%M:%S")

            logger.info(f"Next run: {next_run} (in {int(wait_seconds / 60)} minutes)")
            logger.info("Press Ctrl+C to stop")

            time.sleep(wait_seconds)

            if self.running:
                self._run_task()

    def _run_task(self):
        logger.info("\n" + "=" * 50)
        logger.info(f"Running task at {self._now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 50)

        try:
            self.task_func()
            logger.info("Task completed successfully!")
        except Exception as e:
            logger.error(f"Task failed: {e}", exc_info=True)

        logger.info("=" * 50 + "\n")


def start_scheduler(task_func: Callable):
    """启动调度器"""
    scheduler = Scheduler(task_func)
    scheduler.run()


def run_once() -> bool:
    """运行一次完整流程：抓新闻 → LLM 产出结构化内容 → 固定排版渲染 → 写草稿。"""
    from src.fetcher import fetch_news
    from src.summarizer import Summarizer, ThinMaterialError
    from src.publisher import publish_article
    from src import editorial_template

    start_time = time.time()

    logger.info("\n" + "=" * 50)
    logger.info("AI News Publisher - Starting")
    logger.info("=" * 50)

    try:
        # 日产上限：默认 1 篇（AGENTS.md）。用户显式调高（scheduler.max_drafts_per_day）
        # 时才允许一天多篇；当天已经写过就自动让路，不重复产出。
        from src.publisher import count_drafts_created_today
        from src.config import load_config, get_scheduler_config

        max_per_day = int(
            get_scheduler_config(load_config()).get("max_drafts_per_day", 1) or 1
        )
        already = count_drafts_created_today()
        if already >= max_per_day:
            logger.info(
                f"今天已有 {already} 篇草稿（上限 {max_per_day}），跳过本次产出"
            )
            return True

        # IP 白名单经常变（家用宽带），token 拿不到就没法建草稿：
        # 先验一次，省掉一次注定白跑的 LLM 调用，也给出能对上号的告警分类。
        # 失败时把微信原文（含当前出口 IP）带进告警，事后能统计 IP 漂移频率。
        from src.netinfo import probe_token

        _token, token_err = probe_token()
        if not _token:
            raise RuntimeError(f"获取 access_token 失败: {token_err}")

        logger.info("\n[1/4] Fetching latest AI news...")
        news_items = fetch_news()

        if not news_items:
            # 不用 get_mock_news 兜底：里面是“GPT-5 发布”这类虚构新闻，
            # 照它写出来就是编造事实（AGENTS.md 红线）。宁可今天没稿。
            raise RuntimeError("没抓到任何新闻素材（所有新闻源都空），本次不生成")

        # 百度热搜是通用榜，会混进"养老金""伊朗"这类条目：先按 AI 相关词筛，
        # 再限制送进模型的条数（噪声既稀释选题又烧 token）。
        from src.relevance import select_relevant

        max_for_llm = int(
            get_scheduler_config(load_config()).get("max_material", 8) or 8
        )
        before = len(news_items)
        news_items = select_relevant(news_items, limit=max_for_llm)
        logger.info(
            f"Fetched {before} news items → 相关素材 {len(news_items)} 条（上限 {max_for_llm}）"
        )

        logger.info("\n[2/4] Generating structured content with AI...")
        # 近 48 小时已发主题：同一件事（同产品、同一变化、同一结论）两天内不写第二遍。
        # 2026-11-21：Agnes 成本稿 11-20 17:49 刚发，次日素材里还是同一条。
        from src.monitoring import recent_titles

        recent = recent_titles(48)
        dedup_hint = ""
        if recent:
            dedup_hint = (
                "近 48 小时本号已发过这些主题，禁止重写同一件事"
                "（同产品、同一变化、同一结论）：\n"
                + "\n".join(f"- {t}" for t in recent)
                + "\n若本次素材与上面重合，换用其他条目或换角度写新信息，不要复制旧结论。"
            )
            logger.info(f"近 48 小时已发 {len(recent)} 篇 → 作为去重提示传给模型")
        # allow_mock=False：LLM 欠费/掉线时宁可本次失败，也不生成 mock 拼贴稿
        summarizer = Summarizer()
        for material_attempt in (1, 2):
            try:
                spec = summarizer.generate_editorial_spec(
                    news_items,
                    allow_mock=False,
                    require_tool_change=True,
                    extra_instruction=dedup_hint,
                )
                break
            except ThinMaterialError as e:
                if material_attempt == 2:
                    raise
                logger.warning(f"素材太薄（{e}），补抓一批素材后重试")
                news_items = _refetch_more(news_items)
        title = editorial_template.draft_title(spec)
        logger.info(f"Title: {title}")

        logger.info("\n[3/4] Rendering fixed editorial layout...")
        article_html = editorial_template.render(spec)
        # 2026-12-29：每篇正文自动配 1 张 baoyu-article-illustrator 信息图；失败不阻断
        try:
            from src.article_illustrator import illustrate_article

            article_html = illustrate_article(title, spec, article_html)
        except Exception as e:
            logger.warning(f"正文插图生成失败，沿用无插图版本: {e}")
        logger.info(f"Article rendered ({len(article_html)} characters)")

        # 生成封面：优先写实风（Agnes 出图），失败则降级到本地渐变封面
        from src.cover_generator import generate_gradient_cover
        import datetime as _dt

        cover_path = f"output/cv_auto_{_dt.datetime.now().strftime('%Y%m%d')}.jpg"
        cover_result = None
        try:
            from src.ai_photo_cover import generate_ai_photo_cover

            cover_result, _theme = generate_ai_photo_cover(
                title, cover_path, spec=spec, news_items=news_items
            )
        except Exception as e:
            logger.warning(f"写实封面生成异常，改用渐变封面: {e}")
        if not cover_result:
            # 降级封面必须带标题：2026-11-05 Agnes 超时，降级出的纯渐变图在列表里
            # 既没标题也没信息量，等于没封面。
            logger.info("改用本地渐变封面（带标题）")
            cover_result = generate_gradient_cover(title, cover_path, with_text=True)
        if not cover_result:
            logger.warning("渐变封面生成失败，将使用默认封面")
            cover_path = ""

        logger.info("\n[4/4] Publishing to WeChat...")
        success = publish_article(
            title=title,
            content=article_html,
            cover_path=cover_path,
            auto_publish=False,
            export_html=True,
            content_is_html=True,
        )

        elapsed = time.time() - start_time

        logger.info("\n" + "=" * 50)
        if success:
            logger.info("✅ All done! Article saved to:")
            logger.info(f"   - output/article_{datetime.now().strftime('%Y%m%d')}.html")
            logger.info("\nLogin to mp.weixin.qq.com to publish")
        else:
            logger.error("Failed to publish article")
            # 不猜原因：实测最常见的就是 IP 白名单（invalid ip），其次是门禁/网络
            _notify_failure(
                "发布步骤返回失败（详细原因见上文日志；常见：出口 IP 不在白名单 / "
                "AI 味门禁拦截 / 网络或凭证问题）"
            )
        logger.info(f"Total time: {elapsed:.1f}s")
        logger.info("=" * 50)

        return success

    except Exception as e:
        logger.error(f"Error in run_once: {e}", exc_info=True)
        logger.error("本次不创建草稿。修复后重跑：python main.py daily")
        _notify_failure(str(e))
        return False


if __name__ == "__main__":
    print("Running once...")
    run_once()
