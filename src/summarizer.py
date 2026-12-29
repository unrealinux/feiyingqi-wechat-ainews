"""
AI News Summarizer - AI 摘要生成模块

使用 OpenAI GPT 生成专业的公众号文章
"""

import os
import re
import time
import logging
from datetime import datetime
from typing import List, Optional
from pathlib import Path

from src.config import load_config, get_llm_config
from src.fetcher import NewsItem

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


class LLMUnavailableError(RuntimeError):
    """LLM 不可用（未配置 / 调用失败）时抛出。

    AGENTS.md 红线：禁止用模板拼贴的 mock 文本充当原创内容。
    因此定时流水线必须 fail-closed：宁可本次不产出，也不往草稿箱塞低质稿。
    """


class ThinMaterialError(LLMUnavailableError):
    """素材太薄：两稿都写不出人味，说明素材里没有具体细节可写。

    区别对待两种失败：LLM 挂了重试无用，但"没东西可写"应该换一批素材再试，
    而不是把同一份干巴巴的素材翻来覆去重写第三次。
    """


# 文本 LLM 提供商表：name -> (config 段, 默认 base_url, 默认模型, 环境变量, 段内模型键)
# 只要目标服务兼容 OpenAI /chat/completions，就能直接接入。
# 注意 agnes 段的 model 是封面图模型，所以文本模型另用 text_model 键，避免拿图片模型去写文章。
_LLM_PROVIDERS = {
    "agnes": (
        "agnes",
        "https://api.agnes-ai.cn/v1",
        "agnes-3.0-flash",
        "AGNES_API_KEY",
        "text_model",
    ),
    "ark": (
        "ark",
        "https://ark.cn-beijing.volces.com/api/plan/v3",
        "deepseek-v4.1-flash-1214",
        "ARK_API_KEY",
        "model",
    ),
    "deepseek": (
        "deepseek",
        "https://api.deepseek.com/v1",
        "deepseek-chat",
        "DEEPSEEK_API_KEY",
        "model",
    ),
    "zhipu": (
        "zhipu",
        "https://open.bigmodel.cn/api/paas/v4",
        "glm-4-flash",
        "ZHIPU_API_KEY",
        "model",
    ),
    "siliconflow": (
        "siliconflow",
        "https://api.siliconflow.cn/v1",
        "Qwen/Qwen2.5-7B-Instruct",
        "SILICONFLOW_API_KEY",
        "model",
    ),
    "openrouter": (
        "openrouter",
        "https://openrouter.ai/api/v1",
        "google/gemini-2.0-flash-001",
        "OPENROUTER_API_KEY",
        "model",
    ),
    "openai": ("openai", None, "gpt-4o-mini", "OPENAI_API_KEY", "model"),
}

# llm.provider = auto 时的探测顺序（先挑当前最可用的）
_AUTO_ORDER = ["agnes", "ark", "deepseek", "zhipu", "siliconflow", "openrouter", "openai"]

# 单次生成调用的超时与尝试次数。agnes 实测很慢（5 个 token 要 24s），
# 180s 跑 2500~3500 字的完整 JSON 经常不够：2026-10-27/28 两次定时任务都是
# 超时失败、当天没稿。宁可等到 300s，也不要因为慢就丢掉一篇。
LLM_CALL_TIMEOUT = 300
# 内容问题（AI 味/JSON 不合规）只重写 2 次，第 3 次交给调度层换素材；
# 传输问题（超时/断连）不是素材的错，多给一次机会。
LLM_CONTENT_ATTEMPTS = 2
LLM_TRANSPORT_ATTEMPTS = 3


def _is_transport_error(err: Exception) -> bool:
    """超时/断连一类错误：换素材没用，重试同一次调用才有用。"""
    if type(err).__name__ in {
        "RateLimitError",
        "APITimeoutError",
        "APIConnectionError",
        "ConnectError",
        "ReadTimeout",
        "RemoteProtocolError",
        "TimeoutError",
        "ConnectionError",
        "ConnectionResetError",
    }:
        return True
    text = str(err).lower()
    if "rate limit" in text or "429" in text or "max connections" in text:
        return True
    return (
        "timed out" in text or "connection error" in text or "connection reset" in text
    )


def _log_llm_usage(source: str, model: str, response) -> None:
    """把 chat.completions 响应的 usage 落到 logs/usage.jsonl（失败不打断生成）。"""
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        if hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        elif not isinstance(usage, dict):
            usage = {k: getattr(usage, k) for k in ("prompt_tokens", "completion_tokens", "total_tokens") if hasattr(usage, k)}
        from src.monitoring import record_usage

        record_usage(source, model, usage)
    except Exception as e:
        logger.warning(f"记录 LLM 用量失败（不影响主流程）: {e}")

def _resolve_provider(config: dict, name: str) -> Optional[dict]:
    """按提供商名解析出 api_key / base_url / model（密钥优先取环境变量/.env）。"""
    spec = _LLM_PROVIDERS.get(name)
    if not spec:
        return None
    section, default_base, default_model, env_name, model_key = spec
    cfg = config.get(section, {}) or {}
    api_key = cfg.get("api_key") or os.environ.get(env_name, "")
    # 配置样例里的占位符（your_deepseek_api_key_here 等）不是真 key：
    # 不过滤就会拿它去打接口，报 401 把人引到“key 过期”的错误方向。
    if re.fullmatch(r"your_[a-z0-9_]*here", str(api_key)):
        api_key = ""
    return {
        "provider": name,
        "api_key": api_key,
        "base_url": cfg.get("base_url") or default_base,
        "model": cfg.get(model_key) or default_model,
    }


def _concrete_facts(material: str, limit: int = 3) -> List[str]:
    """从素材里挑出带数字的句子，给「AI 味重写」当抓手。

    模型写得没人味，多数时候不是用词的问题，是没东西可写、只能抽象。重写时把
    素材里现成的数字/规模甩回去，比再多禁词都管用。这些句子全部取自素材本身，
    不引入任何新事实（AGENTS.md 禁编造）。
    """
    facts: List[str] = []
    for chunk in re.split(r"[\n。；;]", material):
        chunk = chunk.strip()
        if not chunk or not re.search(r"\d", chunk):
            continue
        if chunk not in facts:
            facts.append(chunk[:120])
        if len(facts) >= limit:
            break
    return facts


# AI 腔结构禁用清单（蒸馏自 humanizer skill ~~/.agents/skills/humanizer~~ 的 §1–§5，
# 只保留“一眼命中就该改”的结构层 tell）。词层 tell 由 src/ai_score.py 在发布前网关。
EDITORIAL_STYLE_RULES = (
    "\n\n以下这些“AI 腔”结构一旦出现就要重写（不是换词，是换写法）："
    "①“不是 X 而是 Y / 不只是 X，更是 Y”——先否定再抬高，直接说结论；"
    "②单独成段的收尾短句（“这才是关键。”）和连续短句排比——除非它带来新事实；"
    "③“本质上是 / 归根结底 / 真正的关键在于 / X 是 Y 的语言”把普通观点包装成洞见；"
    "④“让我们来看看 / 说白了 / 不得不说 / 坦率地讲”这类开场前的铺垫；"
    "⑤反驳一个文章里并不存在的观点（“有人会说……但”“这不是……的问题”）；"
    "⑥为凑工整硬凑三项排比；破折号当万能连接词；每节结尾都用同一句收束。"
)


class Summarizer:
    """AI 摘要生成器"""

    def _extra_body(self) -> dict:
        """ark 的 deepseek-v4.1 是推理模型：reasoning 会把 max_tokens 吃光、content 留空。

        2026-12-23 切 ark 后首跑就撞上（finish_reason=length，0 字符），写稿不需要
        思考链，关掉。其他 provider 不传。
        """
        if getattr(self, "provider", None) == "ark":
            return {"thinking": {"type": "disabled"}}
        return {}

    def __init__(self):
        config = load_config()
        llm_config = get_llm_config(config)
        requested = (llm_config.get("provider") or "auto").strip().lower()

        if requested in _LLM_PROVIDERS:
            candidates = [requested]
        else:
            if requested != "auto":
                logger.warning(f"未知的 llm.provider='{requested}'，回退到 auto 探测")
            candidates = _AUTO_ORDER

        # 选定第一个真正带 api_key 的提供商
        chosen = None
        for name in candidates:
            resolved = _resolve_provider(config, name)
            if resolved and resolved["api_key"]:
                chosen = resolved
                break

        if not chosen:
            logger.warning(
                "未找到可用的 LLM API Key（检查 .env 与 llm.provider）。将拒绝生成 mock 稿件。"
            )
            self.provider = None
            self.api_key = ""
            self.model = ""
            self.base_url = None
            self.client = None
        else:
            self.provider = chosen["provider"]
            self.api_key = chosen["api_key"]
            # llm.model 仅在显式指定 provider 时生效；auto 模式一律用该提供商默认模型
            override = llm_config.get("model") if requested in _LLM_PROVIDERS else ""
            self.model = override or chosen["model"]
            self.base_url = chosen["base_url"]
            logger.info(
                f"LLM provider: {self.provider} | model: {self.model} | base_url: {self.base_url}"
            )

        if not self.api_key:
            self.client = None
        else:
            try:
                from openai import OpenAI

                # 设置超时和重试参数
                kwargs = {
                    "api_key": self.api_key,
                    "timeout": 30.0,  # 30秒超时
                    "max_retries": 1,  # 最多重试1次
                }
                if self.base_url:
                    kwargs["base_url"] = self.base_url

                self.client = OpenAI(**kwargs)
                logger.info(
                    f"OpenAI client initialized ({self.model}, base_url={self.base_url})"
                )
            except ImportError:
                logger.warning("openai library not installed")
                self.client = None

    def summarize_news(
        self, news_items: List[NewsItem], allow_mock: bool = True
    ) -> str:
        """生成公众号文章

        Args:
            news_items: 新闻素材
            allow_mock: 是否允许在 LLM 不可用时降级为模板拼贴。
                默认 True 仅为兼容测试/本地预览；定时发布链传 False，
                这样 LLM 失败会抛错而不是生成低质稿（详见 AGENTS.md）。
        """
        if not self.client or not news_items:
            if not allow_mock:
                raise LLMUnavailableError(
                    "LLM 客户端不可用（未配置 API Key 或 openai 库缺失），拒绝生成 mock 稿件"
                )
            return self._mock_summarize(news_items)

        news_content = self._prepare_news_content(news_items)

        system_prompt = (
            """你是一位资深 AI 领域深度观察者，擅长从新闻素材中提炼独特视角，写出有观点、有深度的原创评论。
写作要求：每篇独立构思，杜绝模板化套路；标题不落俗套，有钩子但不过度夸张；避免反复使用固定句式和结构。
对每条素材做事实性转述，不编造数据、不虚构人物，所有论断都必须来自给定素材。"""
            + EDITORIAL_STYLE_RULES
        )

        user_prompt = f"""请基于以下 AI 新闻素材，为微信公众号撰写一篇深度原创文章。

写作要求：
1. 从多条素材中提炼一个有价值的核心观点或主题，围绕它展开（而非逐条罗列成日报）
2. 标题要有辨识度，能引发思考，不使用"XX日报""今日速递"类模板词，不用 emoji 堆砌
3. 结构自然流畅，可以有小标题分区，但不要固定分类；允许"引申/反问/对比"等评论性段落
4. 每条重要事实后标注来源（Markdown 格式 [来源](链接)），确保可溯源
5. 结尾有一段作者视角的总结，发出值得读者思考的问题，输出观点而非情绪
6. 语言专业但有温度，去 AI 味

今日 AI 新闻素材：

{news_content}

请直接输出公众号文章内容（Markdown 格式），不要添加额外说明。"""

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.9,
                max_tokens=4000,
                timeout=60,
                extra_body=self._extra_body(),
            )

            _log_llm_usage("summarize_news", self.model, response)
            article = response.choices[0].message.content
            if article:
                logger.info(f"Article generated by {self.model}")
                return article
            if not allow_mock:
                raise LLMUnavailableError("LLM 返回空内容，拒绝生成 mock 稿件")
            return self._mock_summarize(news_items)

        except LLMUnavailableError:
            raise
        except Exception as e:
            logger.error(f"Error calling OpenAI API: {e}")
            if not allow_mock:
                raise LLMUnavailableError(f"LLM 调用失败: {e}") from e
            return self._mock_summarize(news_items)

    def generate_editorial_spec(
        self,
        news_items: List[NewsItem],
        allow_mock: bool = False,
        extra_instruction: str = "",
        require_tool_change: bool = False,
    ) -> dict:
        """生成「深读」结构化内容（供 src/editorial_template 渲染固定排版）。

        与 summarize_news 的区别：这里让模型只输出 **内容字段的 JSON**，
        排版由本地模版确定性拼装，避免模型手写 CSS 造成各篇观感漂移。

        Args:
            extra_instruction: 追回到 user prompt 的额外约束。用于非常规素材源，
                比如“蓝皮书是社区整理的，出处要写清、界面/价格以官方为准”。
            require_tool_change: 新闻素材专用闸门。素材里没有“工具级变化”就
                抛 ThinMaterialError（宁缺毋滥，见 src/editorial_rules.py）。
                产品手册类素材（WorkBuddy/豆包）本身即工具级，保持 False。
        """
        from src.ai_score import check_ai_score, DEFAULT_THRESHOLD
        from src.monitoring import record_ai_score
        from src.editorial_template import (
            EDITORIAL_SCHEMA_DOC,
            EditorialSpecError,
            extract_json,
            validate_spec,
            ground_numeric_blocks,
            find_blacklisted_terms,
            normalize_meta_date,
            find_ungrounded_numbers,
            render,
        )
        from src.utils import html_to_text

        if not self.client or not news_items:
            raise LLMUnavailableError(
                "LLM 客户端不可用（未配置 API Key 或 openai 库缺失），拒绝生成内容"
            )

        from src.editorial_rules import (
            TITLE_MAX,
            TITLE_MIN,
            TITLE_SWEET_MAX,
            TITLE_SWEET_MIN,
            candidate_tools,
            has_copyable_block,
            has_writable_material,
            title_problems,
        )

        if require_tool_change and not has_writable_material(news_items):
            # 2026-11-16 回采：泛趋势选题（"三款模型…""这周换了三件事"）阅读 0–6，
            # 而"具体对象 + 具体事实"能做到 70–108。素材没落点就不写。
            # 2026-11-21：闸门放宽到"有对象加数字也算"，不再死报版本/定价词。
            raise ThinMaterialError(
                "素材里既没有工具级变化，也没有具体对象+具体事实，本次不写趋势稿"
            )

        news_content = self._prepare_news_content(news_items)
        today = datetime.now().strftime("%Y年%m月%d日")

        system_prompt = (
            "你是资深 AI 领域深度观察者，写有观点、有出处的原创分析。"
            "你只能使用给定的新闻素材和公开可查的信息，禁止编造数据、人物、机构或引语。"
            "绝对禁止模板句式与空话（如“不是替代……而是让……更……”“总而言之机遇与挑战并存”）。"
        ) + EDITORIAL_STYLE_RULES

        user_prompt = f"""基于下面的 AI 新闻素材，写一篇公众号「深读」文章，并**只输出一个 JSON 对象**（不要 Markdown 围栏、不要多余说明）。

JSON 结构如下：
{EDITORIAL_SCHEMA_DOC}

写作要求：
0. meta_line 必须以今天的日期开头，格式：{today} ｜ 一句话说明本篇看什么（不要用新闻发生日）。
1. 从多条素材中找一条**能立得住的主线**，围绕它展开观点，绝不逐条罗列新闻。
   选题优先往"工具/产品层面的具体变化"走：新版发布、能力调整、定价或额度变化、用法变化、
   开源项目的新能力。写成"它变了什么、你会碰到什么、该怎么用"，而不是抽象趋势综述。
2. title 要有辨识度和钩子，可用 \\n 手工断行，不超过 30 字；禁止“日报/速递/盘点”类模板词，不用 emoji。
3. sections 写 4～6 节，每节 2～4 个内容块；accent 在 red / green 之间交替。
4. 至少用 1 个 datacard 或 bars 承载具体数字；**数字必须直接来自上面的素材文本**（原文里没出现的百分比、年份、金额一律不写）。
5. **素材中没有的具体数字、材料名、公司名、人物名一律不得写入**；宁少勿编。
6. sources 至少 3 条，写清“机构/文章名 + 链接或可查标识”；**正文里引用过哪条新闻，sources 里就必须列出哪条**（含中文媒体来源）。
7. closing 用两段收束，给出作者视角的判断，不发散情绪；全文观点必须一致，不得出现与主线相矛盾的表述（例如一边论证算力受限，一边又说“算力过剩”）。
8. 英文专有名词按本义翻译：mouse=小鼠（**不是鼠标**）、model=模型、agent=智能体；不确定的译名宁可用英文原名。
9. 全文中文，总长约 2500～3500 字；段落可用 **加粗** 强调关键词。
10. title 必须同时满足：含**具体工具/产品名**（Cursor / WorkBuddy / ChatGPT / 豆包…）、
    不准是泛趋势/日报腔（这周 / 三款 / 盘点 / 趋势），长度 {TITLE_SWEET_MIN}–{TITLE_SWEET_MAX} 字最稳。
    反面例子：“AI工具这周换了三件事”“三款新模型把多模态推到哪一步”（没人有落点）。
11. 至少一个**可复制块**：steps 块，或 ≥3 条的 bullets 清单。读者要能把某段直接抄走用
    —— 这是唯一能带来分享的东西（本号 54 篇里只有 5 篇有分享，其余全 0）。

今日 AI 新闻素材：

{news_content}
"""

        last_error = None
        last_failure_was_ai_tone = False
        ai_feedback = ""
        max_attempts = LLM_CONTENT_ATTEMPTS
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            last_failure_was_ai_tone = False
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": user_prompt + extra_instruction + ai_feedback,
                        },
                    ],
                    # 第二次：结构性错误（JSON 不合规/译名错）要更保守，AI 味重写要更放得开
                    # —— 否则同一个模型只会把同款套话再写一遍。
                    temperature=0.85 if attempt == 1 else (1.0 if ai_feedback else 0.5),
                    max_tokens=6000,
                    timeout=LLM_CALL_TIMEOUT,
                    extra_body=self._extra_body(),
                )
                _log_llm_usage("editorial_spec", self.model, response)
                raw = response.choices[0].message.content or ""
                finish = getattr(response.choices[0], "finish_reason", None)
                if finish == "length":
                    # 被 max_tokens 截断：JSON 一定不完整，重试同一个长度只会再截一次
                    logger.warning(
                        f"模型输出被截断（finish_reason=length, {len(raw)} 字符），"
                        "本次按'写太长'处理"
                    )
                    raise EditorialSpecError(
                        f"上一稿被截断（{len(raw)} 字符就到底了）。这次压缩篇幅："
                        "sections 减到 4 节、每节 2～3 个块、sources 最多 4 条，"
                        "总字数压到 2200 字以内，先保证输出完整。"
                    )
                spec = extract_json(raw)
                validate_spec(spec)

                # 译名雷区（如 mouse→鼠标）命中则整体重生成，不放过
                bad_terms = find_blacklisted_terms(spec)
                if bad_terms:
                    raise EditorialSpecError(f"译名错误: {'、'.join(bad_terms)}")

                # 数字溯源：素材里没有的数字不允许上图（AGENTS.md 禁编造数据）
                dropped = ground_numeric_blocks(spec, news_content)
                if dropped:
                    logger.warning("剔除无出处的图表数据: " + "; ".join(dropped))

                normalize_meta_date(spec)
                validate_spec(spec)

                # 最后一次机会放宽"必须有工具名"（仍拦日报腔）：
                # 2026-11-17 08:00 两次被这条拦死（「算力翻5倍也白搭：量子位湿实验基准给 AI 选型划了条线」），
                # 代价是一整天没有文章，收益却只是一个更具体的标题。
                # 标题不合格时只重拟标题：一次要 3 个候选、本地挑第一个过闸门的。
                # 整篇重写（4000+ 字）只为改一行标题，既贵又容易顺手改坏正文。
                problems = title_problems(spec.get("title", ""))
                if problems:
                    better = self._repick_title(spec, news_items)
                    if better:
                        logger.info(
                            f"标题被换掉：{spec.get('title', '')!r} → {better!r}"
                        )
                        spec["title"] = better
                    else:
                        # 候选里也没有合格的就按最后一次的标准放宽工具名（日报腔仍拦）
                        remaining = title_problems(spec.get("title", ""), strict=False)
                        if remaining:
                            raise EditorialSpecError(
                                f"标题不合格（{spec.get('title', '')}）："
                                + "；".join(remaining)
                            )
                        logger.warning(
                            f"标题只放宽到：{spec.get('title', '')!r}（{problems}）"
                        )
                if not has_copyable_block(spec):
                    raise EditorialSpecError(
                        "缺少可复制块：至少要一个 steps 块或 ≥3 条清单，读者才能照抄"
                    )

                ungrounded = find_ungrounded_numbers(spec, news_content)
                if ungrounded:
                    logger.warning(
                        "正文中存在素材未出现的数字（请人工复核是否真实）: "
                        + "、".join(ungrounded)
                    )

                # AI 味不合格就带着命中词重写一次（重试用尽则 fail-closed，
                # 发布层的门禁还会再拦一道）。
                ai_passed, ai_report = check_ai_score(
                    html_to_text(render(spec)), threshold=DEFAULT_THRESHOLD
                )
                record_ai_score(
                    "generation",
                    spec.get("title", ""),
                    ai_report,
                    DEFAULT_THRESHOLD,
                    ai_passed,
                )
                if not ai_passed:
                    last_failure_was_ai_tone = True
                    hits = "、".join(ai_report["hit_phrases"] + ai_report["hit_vocab"])
                    ai_feedback = (
                        f"\n\n上一稿被判「AI 味过重」（{ai_report['total_score']}/100）。"
                        f"命中的问题：{hits or '句子长度过于均匀，没有起伏'}。"
                        "重写时：这些词与句式一个都不准再出现；不要用「首先/其次/最后」式结构；"
                        "长短句交错（每 3-4 个长句里插一句 5-12 字的短句）；写具体的人和事，不要抽象总结。"
                    )
                    facts = _concrete_facts(news_content)
                    if facts:
                        ai_feedback += "第二稿必须把这些素材里的具体事实写进正文（数字照抄，不许改）：" + "；".join(
                            facts
                        )
                    raise EditorialSpecError(
                        f"AI 味过重（{ai_report['total_score']} >= {DEFAULT_THRESHOLD}）"
                    )

                logger.info(
                    f"Editorial spec generated by {self.model} "
                    f"({len(spec.get('sections', []))} 节, {len(raw)} 字符)"
                )
                return spec
            except LLMUnavailableError:
                raise
            except Exception as e:
                last_error = e
                logger.warning(f"结构化内容第 {attempt} 次生成失败: {e}")
                # JSON 不合法要告诉模型错在哪，否则它只会照着原样再错一遍
                # （2026-10-28 16:00 定时任务连续两次都死在 JSON 解析）。
                if "标题不合格" in str(e):
                    # 2026-11-16 08:00 定时任务就是两次都死在标题上：第一次"没有工具名"、
                    # 第二次"没有动作词"。原因是没有把"能用哪些工具名"告诉模型。
                    tools = (
                        "、".join(candidate_tools(news_items)) or "素材里出现的具体产品"
                    )
                    ai_feedback = (
                        f"\n\n上一稿标题不合格（{e}）。重写标题时："
                        f"① 标题里必须出现一个具体工具/产品名，可用：{tools}；"
                        f"② 不准写泛趋势/日报腔（这周 / 三款 / 盘点 / 趋势 / 展望…），要落到具体变化；"
                        f"③ 长度 {TITLE_MIN}–{TITLE_MAX} 字，不要用「三款模型」「这周」「趋势」这类泛化说法。"
                        "正文内容可以基本沿用上一稿，只改标题与受影响的副标题/开头。"
                    )
                if "缺少可复制块" in str(e):
                    ai_feedback = (
                        f"\n\n上一稿缺少可复制块（{e}）。"
                        "补一个 steps 块（items 为 [{title, detail}]，title 写动作、detail 写点哪里/填什么/会看到什么），"
                        "或补一节 ≥3 条的 bullets 清单，让读者能直接抄走。"
                    )
                if "JSON 解析失败" in str(e):
                    logger.warning(f"JSON 解析失败，原始输出 {len(raw)} 字符")
                    ai_feedback = (
                        "\n\n上一稿不是合法 JSON（" + str(e) + "）。"
                        "只输出一个 JSON 对象本身：不要 Markdown 围栏、不要在前后加解释、"
                        "字符串里不要有裸换行、不要有尾随逗号、中文引号不要当定界符。"
                    )
                if _is_transport_error(e) and max_attempts < LLM_TRANSPORT_ATTEMPTS:
                    max_attempts += 1
                    logger.info(
                        f"传输层失败，再试一次（最多 {LLM_TRANSPORT_ATTEMPTS} 次）"
                    )
                    if "rate limit" in str(e).lower() or "429" in str(e):
                        time.sleep(30)  # 限流：立刻重试只会再被拒

        if last_failure_was_ai_tone:
            raise ThinMaterialError(
                f"两稿都被判 AI 味过重（最后 {last_error}）——素材里没具体的数字/事实可写，"
                f"重写无用，需换一批素材。"
            )
        raise LLMUnavailableError(f"结构化内容生成失败: {last_error}")

    def _repick_title(self, spec: dict, news_items: List[NewsItem]) -> str:
        """让模型给 3 个候选标题，返回第一个过闸门的；都不合格返回空串。

        只改标题、不动正文：比整篇重写便宜两个数量级，也不会把已通过的正文改坏。
        """
        from src.editorial_rules import (
            TITLE_SWEET_MAX,
            TITLE_SWEET_MIN,
            title_problems,
        )
        from src.editorial_template import extract_json

        if not self.client:
            return ""
        lead = " ".join(str(x) for x in (spec.get("lead") or [])[:2])[:400]
        sections = "、".join(
            str(sec.get("heading", "")) for sec in (spec.get("sections") or [])[:4]
        )
        prompt = (
            "给下面这篇文章拟 3 个**能互相替换**的标题，只输出 JSON："
            '{"titles": ["…", "…", "…"]}\n\n'
            f"当前标题（不合格）：{spec.get('title', '')}\n"
            f"副标题：{spec.get('subtitle', '')}\n"
            f"开头：{lead}\n"
            f"小标题：{sections}\n\n"
            "硬要求：① 每个标题都要含一个具体工具/产品名（可用正文里出现的）；"
            "② 不准日报腔（这周/三款/盘点/趋势/展望）；"
            f"③ 长度 {TITLE_SWEET_MIN}–{TITLE_SWEET_MAX} 字最稳，硬上限 40 字；"
            "④ 三个标题用不同角度，不要只换一个词。"
        )
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "你是中文科技媒体的标题编辑。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.9,
                max_tokens=300,
                timeout=LLM_CALL_TIMEOUT,
            )
            _log_llm_usage("title_rewrite", self.model, resp)
            raw = resp.choices[0].message.content or ""
            payload = extract_json(raw)
            candidates = payload.get("titles") or payload.get("标题") or []
        except Exception as e:
            logger.warning(f"重拟标题失败（沿用原标题走放宽逻辑）: {e}")
            return ""
        for cand in candidates if isinstance(candidates, list) else []:
            title = str(cand).strip()
            if title and not title_problems(title):
                return title
        logger.warning(f"3 个候选标题都没过闸门: {candidates}")
        return ""

    def _prepare_news_content(self, news_items: List[NewsItem]) -> str:
        """准备新闻素材文本"""
        content_parts = []

        for i, item in enumerate(news_items, 1):
            source_info = f"[{item.source}]" if item.source else ""
            content_parts.append(f"""
{i}. {source_info}{item.title}
   摘要：{item.description or "暂无摘要"}
   链接：{item.url}
""")

        return "\n".join(content_parts)

    def _mock_summarize(self, news_items: List[NewsItem]) -> str:
        """模拟摘要（无 API 时使用）"""
        today = datetime.now().strftime("%Y年%m月%d日")

        categories = self._categorize_news(news_items)

        article_parts = [
            f"# 🎯 {today} AI 资讯日报",
            "",
            f"各位读者朋友们，大家好！今天是{today}，让我们一起来看看 AI 领域又有哪些最新动态。",
            "",
            "---",
            "",
        ]

        for category, items in categories.items():
            emoji = self._get_category_emoji(category)
            article_parts.append(f"## {emoji} {category}")
            article_parts.append("")

            for item in items:
                article_parts.append(f"**{item.title}**")
                if item.description:
                    article_parts.append(f">{item.description}")
                if item.url:
                    article_parts.append(f"[原文链接]({item.url})")
                article_parts.append("")

        article_parts.extend(
            [
                "---",
                "",
                "## 💡 今日点评",
                "",
                "AI 领域正在经历快速发展期，各大科技公司纷纷加码布局。"
                + "从今天的资讯来看，大模型能力和应用场景都在持续扩展。"
                + "建议读者朋友们持续关注这一领域的最新发展。",
                "",
                "---",
                "",
                f"📢 *本文由 AI 自动整理汇总，发布于{today}*",
            ]
        )

        logger.info("Mock summary generated")
        return "\n".join(article_parts)

    def _categorize_news(self, news_items: List[NewsItem]) -> dict:
        """简单分类"""
        categories = {}

        for item in news_items:
            source = item.source.lower() if item.source else ""

            if any(kw in source for kw in ["openai"]):
                cat = "OpenAI 动态"
            elif any(kw in source for kw in ["google", "deepmind"]):
                cat = "Google DeepMind 动态"
            elif any(kw in source for kw in ["microsoft"]):
                cat = "Microsoft 动态"
            elif any(kw in source for kw in ["anthropic"]):
                cat = "Anthropic 动态"
            elif any(kw in source for kw in ["meta"]):
                cat = "Meta 动态"
            else:
                cat = "行业资讯"

            if cat not in categories:
                categories[cat] = []
            categories[cat].append(item)

        return categories

    def _get_category_emoji(self, category: str) -> str:
        """获取分类 emoji"""
        emojis = {
            "OpenAI 动态": "🟢",
            "Google DeepMind 动态": "🔵",
            "Microsoft 动态": "💻",
            "Anthropic 动态": "🤖",
            "Meta 动态": "📘",
            "行业资讯": "📰",
        }
        return emojis.get(category, "📌")


def generate_article(
    news_items: List[NewsItem], save_to_file: bool = True, allow_mock: bool = True
) -> str:
    """生成文章的便捷函数

    allow_mock=False 时，LLM 不可用会抛 LLMUnavailableError（定时发布链路用）。
    """
    summarizer = Summarizer()
    article = summarizer.summarize_news(news_items, allow_mock=allow_mock)

    if save_to_file:
        output_dir = Path("output")
        output_dir.mkdir(exist_ok=True)

        today = datetime.now().strftime("%Y%m%d")
        md_filename = output_dir / f"article_{today}.md"

        with open(md_filename, "w", encoding="utf-8") as f:
            f.write(article)

        logger.info(f"Article saved: {md_filename}")

    return article


if __name__ == "__main__":
    from src.fetcher import get_mock_news

    print("Testing summarizer with mock data...")
    mock_news = get_mock_news(5)

    article = generate_article(mock_news)
    print("\n" + "=" * 50)
    print(article[:2000])
