"""正文插图：按 baoyu-article-illustrator 规则为每篇草稿生成 1 张信息图并插入正文。

2026-12-29 接入。默认给 08:00 新闻稿和 15:00 工具指南各配 1 张：
- 类型 infographic / 风格 sketch-notes / 配色 macaron / 16:9 / 中文
- 用 Ark Seedream 5.5 出图（当前项目出图后端）
- 图片落在 output/illustrations/{slug}/，正文里用相对路径，建草稿时由
  publisher 上传到微信并替换成 mmbiz URL；失败只 warning，不阻断出稿。
"""

import hashlib
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_IMG_STYLE = "max-width:100%; height:auto; border-radius:8px;"


def _slug(title: str) -> str:
    return hashlib.md5(title.encode("utf-8")).hexdigest()[:8]


def build_prompt(title: str, spec: Optional[dict] = None) -> str:
    """按 baoyu-article-illustrator 的 infographic + sketch-notes 模板组装 prompt。"""
    from src.cover_context import article_keywords, main_theme_for

    keywords = article_keywords(spec, None) or []
    main_theme = main_theme_for(keywords)
    headings = [
        str((s or {}).get("heading", "")).strip()
        for s in ((spec or {}).get("sections") or [])
        if isinstance(s, dict)
    ]
    headings = [h for h in headings if h][:5]
    zones = headings or keywords[:5] or [title]
    zone_lines = "\n".join(
        f"  {i + 1}. {z} — short label + one simple icon" for i, z in enumerate(zones)
    )
    labels = " / ".join(keywords[:6] or zones)
    return f"""---
illustration_id: 01
type: infographic
style: sketch-notes
palette: macaron
---

{title} - 文章要点信息图

Single-page hand-drawn educational infographic in a clean presentation style.
Warm cream paper background, black hand-drawn lines with slight wobble, soft pastel color blocks.
Diagram-style visuals ONLY — no realistic or photographic images.

LAYOUT (top → bottom):
- TOP: Bold hand-lettered title "{title}" with a small doodle underline.
- MIDDLE: {len(zones)} rounded-rectangle info boxes in a clean grid/row, each with one simple icon and a short keyword:
{zone_lines}
- BOTTOM: one short takeaway sentence summarizing the article.

LABELS: {labels}
MAIN THEME: {main_theme}

PALETTE: macaron — Warm Cream background (#F5F0E8); Black (#1A1A1A) for lines/text/arrows; Light Blue (#A8D8EA), Mint Green (#B5E5CF), Lavender (#D5C6E0), Peach (#FFD5C2) fills; Coral Red (#E8655A) only for one or two emphasis points.

STYLE: Minimal, well-organized, airy, hand-drawn sketch notes. ALL text hand-lettered, short labels only, never long paragraphs. Generous white space.

Color values and color names are rendering guidance only — do NOT display color names, hex codes, or palette labels as visible text in the image.
Clean composition with generous white space. Simple or no background. Main elements centered or positioned by content needs.
ASPECT: 16:9
"""


def _insert_into_html(html: str, img_src: str, alt: str) -> str:
    """把插图插在第二节标题前（即第一节内容之后）；只有一节就放末尾。"""
    img = (
        f'<p style="text-align:center; margin:0 0 24px;">'
        f'<img src="{img_src}" alt="{alt}" data-article-illustration="1" style="{_IMG_STYLE}" /></p>'
    )
    if "data-article-illustration" in html:
        return html
    marks = [m.start() for m in re.finditer(r'data-section-heading="1"|font-size:20px', html)]
    if len(marks) >= 2:
        p_start = html.rfind("<p", 0, marks[1])
        if p_start >= 0:
            return html[:p_start] + img + html[p_start:]
    end = html.rfind("</section>")
    if end >= 0:
        return html[:end] + img + html[end:]
    return html + img


def illustrate_article(
    title: str,
    spec: Optional[dict],
    html: str,
    output_root: str = "output/illustrations",
) -> str:
    """生成 1 张信息图并插入正文；任何一步失败都返回原 html（不阻断出稿）。"""
    try:
        from src.ai_photo_cover import _fetch_ark_image
        from src.config import load_config

        slug = _slug(title)
        out_dir = Path(output_root) / slug
        prompt = build_prompt(title, spec)
        (out_dir / "prompts").mkdir(parents=True, exist_ok=True)
        (out_dir / "prompts" / f"01-infographic-{slug}.md").write_text(
            prompt, encoding="utf-8"
        )
        (out_dir / "outline.md").write_text(
            f"---\ntype: infographic\ndensity: minimal\nstyle: sketch-notes\n"
            f"palette: macaron\nlanguage: zh\nimage_count: 1\n---\n\n"
            f"# 01. {title}\n- 位置: 第一节之后、第二节之前\n",
            encoding="utf-8",
        )
        raw = _fetch_ark_image(load_config(), prompt)
        if not raw:
            logger.warning("[插图] Ark 出图失败，本篇不配插图")
            return html
        img_path = out_dir / f"01-infographic-{slug}.png"
        img_path.write_bytes(raw)
        # 相对 output/*.html 的路径（output/illustrations/...）
        rel_src = f"illustrations/{slug}/{img_path.name}"
        alt = re.sub(r'"', "&quot;", title)
        logger.info(f"[插图] 已生成并插入正文: {img_path}")
        return _insert_into_html(html, rel_src, alt)
    except Exception as e:
        logger.warning(f"[插图] 生成/插入失败，本篇不配插图: {e}")
        return html
