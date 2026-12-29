"""
AI Photo Cover - 写实风格封面生成

用 Agnes 文生图生成「AI 相关写实元素」背景（数据中心 / 芯片 / 机械臂 / 实验室…），
再本地叠加标题、署名与日期，输出公众号封面标准尺寸 1440×810。

设计要点（对齐 AGENTS.md）：
- 主题按标题关键词挑选 + 按日期轮换，避免每天同一张图造成模板化观感。
- 图片一律先落地 output/ 再上传，绝不把远端 URL 直接塞给微信。
- 任何一步失败都返回 None，由调用方降级回本地渐变封面，绝不中断发布链路。
"""

import io
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

import requests

from src.config import load_config, get_agnes_config

logger = logging.getLogger(__name__)

COVER_WIDTH = 1440
COVER_HEIGHT = 810  # 16:9，公众号封面标准尺寸
# 默认地址；实际用的地址由 config.yaml 的 agnes.base_url 覆盖（文本 LLM 用的是同一个键）
AGNES_API_BASE = "https://api.agnes-ai.cn/v1"


def _image_endpoint(config: dict) -> str:
    """文生图端点：跟文本 LLM 共用 agnes.base_url，不填就用默认。"""
    base = (get_agnes_config(config).get("base_url") or AGNES_API_BASE).rstrip("/")
    return f"{base}/images/generations"


# 写实风格主题池：key -> (关键词, 英文出图提示词)
# 提示词统一要求 photo / photorealistic，并显式排除文字与水印，
# 因为标题是本地叠加的，图上再出现文字就会打架。
_NO_TEXT = "no text, no letters, no watermark, no logo, no people's faces"
_THEMES = {
    "datacenter": {
        "keywords": [
            "数据中心",
            "算力",
            "服务器",
            "集群",
            "训练",
            "推理",
            "云",
            "能耗",
            "电力",
        ],
        "prompt": (
            "Ultra-realistic photograph of a modern AI data center aisle at night. "
            "Rows of GPU server racks with dense blue and green indicator LEDs, "
            "visible fiber optic cabling, brushed metal panels, cold aisle containment, "
            "shallow depth of field, moody cinematic lighting, teal and deep blue color grading, "
            "shot on 35mm lens, commercial photography quality. " + _NO_TEXT
        ),
    },
    "chip": {
        "keywords": [
            "芯片",
            "半导体",
            "制程",
            "晶圆",
            "硅",
            "封装",
            "光刻",
            "材料",
            "铜",
            "硬件",
            "物质",
            "沙子",
            "晶体管",
            "摩尔定律",
        ],
        "prompt": (
            "Extreme macro photograph of an advanced AI processor die on a dark PCB. "
            "Golden and copper micro traces catching raking light, silicon surface reflections, "
            "tiny capacitors and solder bumps in sharp focus, extremely shallow depth of field, "
            "thin film interference colors, dark background, studio macro lighting. "
            + _NO_TEXT
        ),
    },
    "robot": {
        # “自动化”故意不放这里：“XX 自动化”在 AI 资讯里多半指流程/办公自动化，
        # 真工业场景的标题几乎都会同时出现“机器人/机械/工厂/产线”，照样能命中。
        "keywords": [
            "机器人",
            "具身",
            "机械",
            "工厂",
            "产线",
            "制造",
            "无人",
            "驾驶",
            "汽车",
        ],
        "prompt": (
            "Photorealistic close-up of an industrial robotic arm in a clean modern factory, "
            "precision joint actuators and cabling, motion-blurred movement, "
            "cool white and blue industrial lighting, polished floor reflections, "
            "shallow depth of field, editorial technology photography. " + _NO_TEXT
        ),
    },
    "lab": {
        "keywords": [
            "医疗",
            "生物",
            "药物",
            "科研",
            "实验",
            "基因",
            "蛋白",
            "材料",
            "科学",
            "物理",
        ],
        "prompt": (
            "Realistic laboratory photograph: glassware with glowing cyan liquid, "
            "an electron microscope in the background, precise scientific instruments, "
            "clean stainless steel surfaces, dark room lit by instrument glow, "
            "shallow depth of field, editorial science photography. " + _NO_TEXT
        ),
    },
    "network": {
        "keywords": [
            "模型",
            "大模型",
            "神经网络",
            "开源",
            "安全",
            "对齐",
            "伦理",
            "监管",
            "广告",
            "商业",
            "资本",
            "投资",
        ],
        "prompt": (
            "Abstract photorealistic render of a neural network: thousands of luminous nodes "
            "connected by glowing fiber strands in dark space, depth haze, bokeh particles, "
            "teal blue and violet palette with warm amber accents, ultra-detailed, "
            "long exposure light trails, 3D render cinematic quality. " + _NO_TEXT
        ),
    },
    "office": {
        "keywords": [
            "产品",
            "发布",
            "公司",
            "团队",
            "办公",
            "创业",
            "会议",
            "生态",
            "合作",
            "大会",
            "编程",
            "代码",
            "开发",
            "部署",
            "调试",
            "IDE",
        ],
        "prompt": (
            "Photorealistic modern tech workspace at dusk: ultrawide curved monitors showing "
            "abstract data visualizations, mechanical keyboard, code reflections on a desk, "
            "city skyline through floor-to-ceiling windows, warm desk lamp against cool ambient light, "
            "shallow depth of field, editorial photography. " + _NO_TEXT
        ),
    },
    # 办公 AI 工具/职场工作台类文章用这个：要的是“桌面 + 多任务面板 + 职场”，
    # 而不是 industrial 场景。不要指望关键词能猜对（“自动化”会被 robot 抢走），
    # 产品类文章请在调用方显式传 theme="workbench"。
    "workbench": {
        "keywords": [
            "工作台",
            "职场",
            "同事",
            "助理",
            "助手",
            "文档",
            "表格",
            "汇报",
            "日报",
            "岗位",
            "简历",
            "会议纪要",
            "自动化",
            "智能体",
            "Agent",
            "工具",
            "横评",
            "工作流",
        ],
        "prompt": (
            "Photorealistic editorial photograph of a bright modern office desk in daylight: "
            "an open laptop next to a second monitor showing abstract side-by-side task panels "
            "and progress bars, a paper notebook, a coffee cup, a smartphone, "
            "soft window light from the left, clean minimal workspace, no people, "
            "shallow depth of field, muted warm grey and cool blue color grading, "
            "shot on 35mm lens, commercial photography quality. " + _NO_TEXT
        ),
    },
}


def pick_theme(title: str, seed: Optional[int] = None) -> str:
    """按标题关键词选主题；没有关键词命中时按日期轮换，保证封面不重样。"""
    scores = {}
    for name, spec in _THEMES.items():
        scores[name] = sum(1 for kw in spec["keywords"] if kw in title)

    best = max(scores.values())
    if best > 0:
        winners = sorted([n for n, v in scores.items() if v == best])
        # 同分时用日期做确定性选择，避免同一天多次调用得到不同主题
        return winners[
            (seed if seed is not None else datetime.now().toordinal()) % len(winners)
        ]

    names = sorted(_THEMES.keys())
    return names[
        (seed if seed is not None else datetime.now().toordinal()) % len(names)
    ]


def _load_font(size: int):
    from src.fonts import load_font

    return load_font(size)


def _baoyu_script() -> Path:
    return Path(__file__).resolve().parents[1] / ".agents" / "skills" / "baoyu-image-gen" / "scripts" / "main.ts"


def _bun_bin() -> str:
    import shutil

    return shutil.which("bun") or str(Path.home() / ".bun" / "bin" / "bun")


def _fetch_baoyu_image(api_key: str, prompt: str, endpoint: str, timeout: int) -> Optional[bytes]:
    """走项目里的 baoyu-image-gen 技能（bun 脚本）出图；失败返回 None，由调用方降级。

    2026-12-29 接入。脚本默认 apihub + 2.1 模型会超时，必须按 config.yaml
    的 agnes.base_url / 2.5 模型覆盖（AGNES_BASE_URL / AGNES_IMAGE_MODEL）。
    """
    import os
    import subprocess
    import tempfile

    script = _baoyu_script()
    bun = _bun_bin()
    if not script.is_file() or not Path(bun).is_file():
        return None
    base = endpoint.rsplit("/images/generations", 1)[0] if endpoint else AGNES_API_BASE
    env = dict(os.environ)
    env.update(
        AGNES_API_KEY=api_key,
        AGNES_BASE_URL=base,
        AGNES_IMAGE_MODEL=os.environ.get("AGNES_IMAGE_MODEL", "agnes-image-2.5-flash"),
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "cover.png"
        try:
            proc = subprocess.run(
                [
                    bun, str(script),
                    "--prompt", prompt,
                    "--image", str(out),
                    "--provider", "agnes",
                    "--ar", "16:9",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as e:
            logger.warning(f"[封面] baoyu-image-gen 调用异常: {e}")
            return None
        if proc.returncode != 0 or not out.is_file():
            logger.warning(
                f"[封面] baoyu-image-gen 失败(rc={proc.returncode}): {(proc.stderr or proc.stdout or '')[:200]}"
            )
            return None
        return out.read_bytes()


def _fetch_ark_image(config: dict, prompt: str, timeout: int = 180) -> Optional[bytes]:
    """用火山方舟 Agent Plan 的 Seedream 出图；未配 key 或失败返回 None。

    2026-12-29 实测：plan 端点只认 doubao-seedream-5.x，size 必须 ≥ 9216 面积，
    用 2048x1152（16:9）。模型/地址读 config.yaml 的 ark 段，key 读 ARK_API_KEY。
    """
    import os

    ark = config.get("ark", {}) or {}
    api_key = ark.get("api_key") or os.environ.get("ARK_API_KEY", "")
    if not api_key:
        return None
    base = (ark.get("base_url") or "https://ark.cn-beijing.volces.com/api/plan/v3").rstrip("/")
    model = ark.get("image_model") or "doubao-seedream-5.0-flash"
    try:
        resp = requests.post(
            f"{base}/images/generations",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model, "prompt": prompt, "size": "2048x1152", "response_format": "url"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning(f"[封面] Ark 出图返回 {resp.status_code}: {resp.text[:200]}")
            return None
        payload = resp.json() or {}
        try:
            from src.monitoring import record_usage

            record_usage("cover_image", model, payload.get("usage"), provider="ark")
        except Exception as e:
            logger.warning(f"记录出图用量失败（不影响主流程）: {e}")
        data = payload.get("data") or []
        url = data[0].get("url") if data else None
        if not url:
            logger.warning("[封面] Ark 响应缺少图片 URL")
            return None
        img = requests.get(url, timeout=timeout)
        if img.status_code != 200:
            logger.warning(f"[封面] 下载 Ark 图片失败: {img.status_code}")
            return None
        return img.content
    except Exception as e:
        logger.warning(f"[封面] Ark 出图异常: {e}")
        return None


def _fetch_agnes_image(
    api_key: str,
    prompt: str,
    endpoint: str = "",
    size: str = "1024x1024",
    timeout: int = 180,
) -> Optional[bytes]:
    """优先 Ark Seedream，失败走 baoyu-image-gen，再失败直连 Agnes；全挂返回 None。"""
    ark_raw = _fetch_ark_image(load_config(), prompt, timeout)
    if ark_raw:
        logger.info("[封面] Ark Seedream 出图成功")
        return ark_raw
    logger.warning("[封面] Ark 出图不可用，回退 baoyu-image-gen/Agnes")
    raw = _fetch_baoyu_image(api_key, prompt, endpoint, timeout)
    if raw:
        logger.info("[封面] baoyu-image-gen 出图成功")
        return raw
    logger.warning("[封面] baoyu-image-gen 不可用，回退直连 Agnes")
    try:
        resp = requests.post(
            endpoint or f"{AGNES_API_BASE}/images/generations",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"model": "agnes-image-2.5-flash", "prompt": prompt, "size": size},
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning(f"[封面] Agnes 返回 {resp.status_code}: {resp.text[:200]}")
            return None
        payload = resp.json()
        data = payload.get("data") or []
        url = data[0].get("url") if data else None
        if not url:
            logger.warning(f"[封面] Agnes 响应缺少图片 URL: {str(payload)[:200]}")
            return None
        img = requests.get(url, timeout=timeout)
        if img.status_code != 200:
            logger.warning(f"[封面] 下载 Agnes 图片失败: {img.status_code}")
            return None
        return img.content
    except Exception as e:
        logger.warning(f"[封面] Agnes 出图异常: {e}")
        return None


def _compose(
    img_bytes: bytes, title: str, date_text: str, author: str, with_text: bool = False
) -> bytes:
    """把写实底图裁成 16:9，输出干净封面。

    默认 **不叠加任何文字**：标题/署名/日期一律不上图。
    仅做必要的剪裁 + 轻微四角压暗（让画面更聚焦）。
    with_text=True 时才画标题（保留给需要文字版的场景）。
    """
    from PIL import Image, ImageDraw

    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")

    # --- 等比裁剪到 16:9（居中，尽量保留主体） ---
    target_ratio = COVER_WIDTH / COVER_HEIGHT
    ratio = img.width / img.height
    if ratio > target_ratio:
        new_w = int(img.height * target_ratio)
        left = (img.width - new_w) // 2
        img = img.crop((left, 0, left + new_w, img.height))
    else:
        new_h = int(img.width / target_ratio)
        top = int((img.height - new_h) * 0.35)  # 略偏上，避免裁掉主体
        img = img.crop((0, top, img.width, top + new_h))
    img = img.resize((COVER_WIDTH, COVER_HEIGHT), Image.Resampling.LANCZOS)

    if with_text:
        # --- 压暗：左侧横向渐变（放标题）+ 底部渐晕，保证白字可读 ---
        # 左侧约 30% 宽保持高不透明度，之后衰减到 0，避免标题落在亮部（如金色走线）上发虚
        scrim = Image.new("L", (COVER_WIDTH, 1))
        for x in range(COVER_WIDTH):
            pos = x / COVER_WIDTH
            if pos <= 0.30:
                alpha = 232
            else:
                alpha = int(232 * max(0.0, 1.0 - (pos - 0.30) / 0.52))
            scrim.putpixel((x, 0), alpha)
        scrim = scrim.resize((COVER_WIDTH, COVER_HEIGHT))
        img = Image.composite(Image.new("RGB", img.size, (4, 12, 14)), img, scrim)

        bottom = Image.new("L", (1, COVER_HEIGHT))
        for y in range(COVER_HEIGHT):
            t = y / COVER_HEIGHT
            bottom.putpixel((0, y), int(150 * max(0.0, (t - 0.55) / 0.45) ** 1.4))
        bottom = bottom.resize((COVER_WIDTH, COVER_HEIGHT))
        img = Image.composite(Image.new("RGB", img.size, (3, 10, 12)), img, bottom)

        draw = ImageDraw.Draw(img)

        # --- 顶部品牌标识 ---
        accent = (46, 214, 168)
        draw.rectangle([(88, 96), (88 + 120, 96 + 7)], fill=accent)
        draw.text((236, 92), author, font=_load_font(30), fill=(232, 240, 238))

        # --- 标题：自动折行，最多 3 行 ---
        font_title = _load_font(76)
        max_width = COVER_WIDTH - 220
        lines, current = [], ""
        for ch in title:
            probe = current + ch
            if draw.textlength(probe, font=font_title) > max_width and current:
                lines.append(current)
                current = ch
            else:
                current = probe
        if current:
            lines.append(current)
        lines = lines[:3]

        y = 300 if len(lines) <= 2 else 250
        for line in lines:
            draw.text((90 + 3, y + 3), line, font=font_title, fill=(0, 0, 0))
            draw.text((90, y), line, font=font_title, fill=(255, 255, 255))
            y += 100

        # --- 底部日期 ---
        draw.text(
            (COVER_WIDTH - 90, COVER_HEIGHT - 76),
            f"{author} · {date_text}",
            font=_load_font(28),
            fill=(198, 214, 210),
            anchor="ra",
        )
    else:
        pass  # 纯图模式：不叠字、不压暗，保留照片原貌

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92, optimize=True)
    return out.getvalue()


def generate_ai_photo_cover(
    title: str,
    output_path: str = "output/cover_ai.jpg",
    author: str = "AI前沿观察",
    date_text: Optional[str] = None,
    theme: Optional[str] = None,
    with_text: bool = False,
    spec: Optional[dict] = None,
    news_items: Optional[List] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """生成写实风封面。

    Args:
        with_text: 默认 False —— 只出纯图，不叠加标题/署名/日期。
        spec / news_items: 文章结构化内容与原始素材，用来让画面贴着正文走
            （不再只靠标题选一个固定主题）。

    Returns:
        (图片路径, 主题名)；失败时返回 (None, None)，调用方应降级到渐变封面。
    """
    config = load_config()
    api_key = get_agnes_config(config).get("api_key", "")
    if not api_key:
        logger.warning("[封面] 未配置 AGNES_API_KEY，跳过写实封面")
        return None, None

    theme = theme or pick_theme(title)
    prompt = _THEMES.get(theme, _THEMES["datacenter"])["prompt"]
    date_text = date_text or datetime.now().strftime("%Y年%m月%d日")

    # 用文章真实内容补充 prompt：Agnes 出图只吃文字（image_url 被接口明确拒绝），
    # 所以"贴着正文"只能在语义层做——把 spec/素材里的产品、场景、数字线索喂进去。
    if spec or news_items:
        from src.cover_context import cover_context, product_names, scene_hints

        context = cover_context(spec, news_items)
        products = product_names(spec, news_items)
        hints = scene_hints(f"{title} {context}")
        extra = []
        if products:
            extra.append("the concrete subject is about: " + ", ".join(products))
        if hints:
            extra.append("visual cues from the article: " + ", ".join(hints))
        if context:
            extra.append(
                "article context (do not render any of this as text): " + context
            )
        if extra:
            prompt += " " + " ".join(extra)
            logger.info(f"[封面] 已注入文章线索（{len(extra)} 组）")

    # 2026-12-29：封面 prompt 改按 baoyu-cover-image 技能规范组装（EXTEND.md 偏好），
    # prompt 落盘到 output/cover-image/{date-hash}/prompts/cover.md 便于复现。
    context = ""
    keywords = []
    elements = []
    if spec or news_items:
        from src.cover_context import (
            article_keywords,
            cover_context,
            main_theme_for,
            primary_subjects,
            product_names,
            scene_hints,
            visual_elements_for,
        )

        context = cover_context(spec, news_items)
        products = product_names(spec, news_items)
        hints = scene_hints(f"{title} {context}")
        keywords = article_keywords(spec, news_items)
        main_theme = main_theme_for(keywords)
        subjects = primary_subjects(spec, news_items)
        elements = visual_elements_for(keywords, main_theme)
        extra_bits = []
        if products:
            extra_bits.append("subject: " + ", ".join(subjects or products))
        if hints:
            extra_bits.append("visual cues: " + ", ".join(hints))
        if keywords:
            extra_bits.append("article keywords: " + ", ".join(keywords))
        if elements:
            extra_bits.append("visual elements: " + ", ".join(elements))
        if subjects:
            extra_bits.append("primary subjects: " + ", ".join(subjects))
        if main_theme:
            extra_bits.append("main theme: " + main_theme)
        if extra_bits:
            context = (context + " " + " ".join(extra_bits)).strip()
    try:
        from src.baoyu_cover import build_prompt, SKILL_DIR

        if SKILL_DIR.is_dir():
            import hashlib

            slug = hashlib.md5(title.encode("utf-8")).hexdigest()[:8]
            cover_dir = f"output/cover-image/{datetime.now().strftime('%Y%m%d')}-{slug}"
            baoyu_theme = (
                f"{main_theme}: " + ", ".join((subjects or []) + elements[:4])
                if (subjects or elements)
                else prompt
            )
            prompt = build_prompt(
                title, context=context, theme_prompt=baoyu_theme, output_dir=cover_dir,
                keywords=keywords, visual_elements=elements,
                primary_subjects=subjects, main_theme=main_theme,
            )
            logger.info(f"[封面] 使用 baoyu-cover-image prompt（{cover_dir}/prompts/cover.md）")
    except Exception as e:
        logger.warning(f"[封面] baoyu-cover-image prompt 组装失败，沿用旧 prompt: {e}")

    logger.info(f"[封面] 主题={theme}，生成底图（优先 Ark Seedream）…")
    raw = _fetch_agnes_image(api_key, prompt, _image_endpoint(config))
    if not raw:
        return None, None

    try:
        composed = _compose(raw, title, date_text, author, with_text=with_text)
    except Exception as e:
        logger.warning(f"[封面] 合成失败: {e}")
        return None, None

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(composed)
    logger.info(
        f"[封面] 写实封面已生成: {out} ({len(composed) // 1024} KB, 主题={theme})"
    )
    return str(out), theme


if __name__ == "__main__":
    import sys

    t = sys.argv[1] if len(sys.argv) > 1 else "AI 军备竞赛的隐形维度"
    p, th = generate_ai_photo_cover(t, output_path="output/_cover_preview.jpg")
    print("结果:", p, "| 主题:", th or "（生成失败）")
