"""按 baoyu-cover-image 技能规范组装封面 prompt（2026-12-29 接入）。

技能本体在 .agents/skills/baoyu-cover-image/（含 base-prompt 与配色/风格参考），
项目偏好读 .baoyu-skills/baoyu-cover-image/EXTEND.md。这里只做确定性拼装，
出图仍走 ai_photo_cover 的现有后端（优先 Ark Seedream）。
"""

import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

SKILL_DIR = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "baoyu-cover-image"
REF_DIR = SKILL_DIR / "references"
EXTEND = Path(__file__).resolve().parents[1] / ".baoyu-skills" / "baoyu-cover-image" / "EXTEND.md"

_DEFAULT_PREFS = {
    "preferred_palette": "elegant",
    "preferred_rendering": "hand-drawn",
    "preferred_text": "none",
    "default_aspect": "16:9",
    "language": "zh",
    "watermark_enabled": "false",
    "watermark_content": "",
    "watermark_position": "bottom-right",
}


def load_prefs() -> dict:
    """从 EXTEND.md 读扁平键；缺省用技能默认值。"""
    prefs = dict(_DEFAULT_PREFS)
    if not EXTEND.is_file():
        return prefs
    text = EXTEND.read_text(encoding="utf-8")
    for key in ("preferred_palette", "preferred_rendering", "preferred_text",
                "default_aspect", "language", "preferred_image_backend"):
        m = re.search(rf"^{key}:\s*([^\s#]+)", text, re.M)
        if m and m.group(1).lower() not in ("null", "none") or (m and key == "preferred_text" and m.group(1) == "none"):
            prefs[key] = m.group(1).strip('"\'')
    m = re.search(r"^\s*enabled:\s*(true|false)", text, re.M)
    if m:
        prefs["watermark_enabled"] = m.group(1)
    for key in ("content", "position"):
        m = re.search(rf"^\s*{key}:\s*([^\s#]+)", text, re.M)
        if m:
            prefs[f"watermark_{key}"] = m.group(1).strip('"\'')
    return prefs



def _emblem_hint(subject: str) -> str:
    """给标题里的关键主体一个可识别的 logo 风格画法（用户 2026-12-29 明确要求）。"""
    s = (subject or "").lower()
    if "claude" in s or "anthropic" in s:
        wordmark = subject.strip() or "Claude"
        return (
            "Claude (Anthropic): warm terracotta/orange sunburst asterisk emblem, "
            f"clean vector logo mark, plus the wordmark text \"{wordmark}\" in brand style"
        )
    if "gpt" in s or "openai" in s:
        wordmark = subject.strip() or "GPT-6.3"
        return (
            "GPT / OpenAI: teal-green hexagonal blossom knot emblem, "
            f"clean vector logo mark, plus the wordmark text \"{wordmark}\" in brand style"
        )
    if "gemini" in s or "google" in s:
        return "Gemini: blue-purple four-point sparkle emblem, clean vector logo mark"
    if "deepseek" in s:
        return "DeepSeek: blue whale-inspired geometric emblem, clean vector logo mark"
    return f"{subject}: distinctive brand-style vector emblem, clearly recognizable"

def _pick_type(title: str) -> str:
    """按标题选构图类型（技能允许 auto，这里给确定性规则）。"""
    if re.search(r"怎么|指南|教程|步骤|上手|清单|避坑|实操|闭环", title):
        return "minimal"
    if re.search(r"发布|上线|实测|评测|翻倍|降|涨|突破|首", title):
        return "hero"
    if re.search(r"成本|效率|对比|选择|架构|原因|为什么", title):
        return "conceptual"
    return "conceptual"


def _read_ref(*parts: str) -> str:
    p = REF_DIR.joinpath(*parts)
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def build_prompt(
    title: str,
    context: str = "",
    theme_prompt: str = "",
    output_dir: Optional[str] = None,
    keywords: Optional[list] = None,
    visual_elements: Optional[list] = None,
    primary_subjects: Optional[list] = None,
    main_theme: str = "",
) -> str:
    """按 prompt-template 组装完整 prompt，并落盘 prompts/cover.md 供复现。

    keywords / visual_elements 来自整篇文章（不只是标题），2026-12-29 加：
    让画面里出现正文讲到的具体元素（代码窗、图表、芯片、文档等）。
    """
    prefs = load_prefs()
    palette = prefs["preferred_palette"]
    rendering = prefs["preferred_rendering"]
    text_level = prefs["preferred_text"]
    aspect = prefs["default_aspect"]
    lang = prefs["language"]
    cover_type = _pick_type(title)

    base = _read_ref("base-prompt.md")
    palette_doc = _read_ref("palettes", f"{palette}.md")
    rendering_doc = _read_ref("renderings", f"{rendering}.md")

    text_line = {
        "none": "No text elements — no text, no letters, no watermark.",
        "title-only": f"Title: {title} — render this exact title text clearly, integrated into the composition, not as a separate caption bar.",
        "title-subtitle": f"Title: {title} — render this exact title text integrated into the composition.",
        "text-rich": f"Title: {title} — render this exact title text integrated into the composition.",
    }.get(text_level, "No text elements — no text, no letters, no watermark.")

    parts = [
        base.strip(),
        "\n# Content Context",
        f"Article title: {title}",
        f"Content summary: {context or title}",
        f"Keywords: {', '.join(keywords or [title])}",
        f"Language: {lang}",
        "\n# Visual Design",
        f"Cover theme: {theme_prompt or 'AI technology editorial cover'}",
        f"Main theme (dominant visual): {main_theme or 'AI technology comparison'}",
        "Primary subjects (MUST be the largest focal point, center of the image): "
        + (", ".join(primary_subjects) if primary_subjects else title),
        "Brand emblem treatment (MUST be recognizable logo style): "
        + " | ".join(_emblem_hint(x) for x in (primary_subjects or [title])),
        "Render the subjects as clean vector brand logos/emblems with strong silhouettes and brand colors; "
        "logo marks should be instantly recognizable, not generic robots or abstract blobs.",
        f"Type: {cover_type}",
        f"Palette: {palette}",
        f"Rendering: {rendering}",
        f"Text level: {text_level}",
        f"Aspect ratio: {aspect}",
        f"Language: {lang}",
        "\n# Text Elements",
        text_line,
        "\n# Composition",
        f"Type composition: {cover_type} layout with generous whitespace; main visual centered or left.",
        "Color constraint: hex codes and palette labels are guidance only, never visible text.",
        "Visual elements to include (article keywords): "
        + (", ".join(visual_elements) if visual_elements else "conceptual icons derived from the article"),
        "Represent these elements as simple icon-based imagery/metaphors; do not render keywords as text.",
        "Composition priority: the primary subjects and the main theme must dominate 60-70% of the frame. "
        "Infrastructure/environment elements (server racks, data centers, chips, office furniture) are background only, "
        "small and secondary — never let them take over the cover.",
        "When two models/entities are named, show them as two distinct, recognizable abstract emblems/characters "
        "competing side by side (e.g. facing off over a code editor or benchmark board).",
        "\n# Palette Reference",
        palette_doc.strip(),
        "\n# Rendering Reference",
        rendering_doc.strip(),
    ]
    if prefs.get("watermark_enabled") == "true" and prefs.get("watermark_content"):
        parts.append(
            f"\n# Watermark\nInclude a subtle watermark \"{prefs['watermark_content']}\" "
            f"positioned at {prefs.get('watermark_position', 'bottom-right')}."
        )
    prompt = "\n".join(p for p in parts if p)

    if output_dir:
        out = Path(output_dir)
        (out / "prompts").mkdir(parents=True, exist_ok=True)
        (out / "prompts" / "cover.md").write_text(prompt, encoding="utf-8")
    return prompt
