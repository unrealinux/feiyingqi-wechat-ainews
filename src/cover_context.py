"""从文章 spec / 素材里提取封面出图线索。

背景（2026-11-20）：封面只用标题 pick_theme() 选一个固定英文 prompt，
正文写了什么、素材里有什么具体产品/数字，跟画面完全无关。
Agnes 出图接口只吃 prompt（image_url 字段被明确拒绝），所以只能走语义层：
把"这篇文章到底在讲什么"压缩成一句出图线索，喂进 prompt。

不引入素材外的新事实（AGENTS.md 禁编造）：线索只从 spec 的 subtitle/lead/
heading 与素材标题/摘要里取，且只取文本片段，不改写数字。
"""

import re
from typing import List, Optional

# 这些词出现时说明标题/正文在讲具体产品，直接作为画面主体线索
_SCENE_HINTS = [
    "数据中心",
    "服务器",
    "芯片",
    "半导体",
    "机器人",
    "具身",
    "工厂",
    "自动驾驶",
    "办公",
    "文档",
    "表格",
    "会议",
    "代码",
    "编辑器",
    "终端",
    "命令行",
    "连接器",
    "接口",
    "工作台",
    "知识库",
    "搜索",
    "浏览器",
    "手机",
    "客户",
    "实验室",
    "湿实验",
    "基准",
    "论文",
    "工厂",
    "流水线",
    "产线",
]

_PRODUCT_RE = re.compile(
    r"[A-Z][A-Za-z0-9\.\-]{2,}|"
    r"[\u4e00-\u9fa5]{2,6}(?:大模型|智能体|工作台|处理器|芯片|机器人|编辑器|浏览器)",
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def cover_context(
    spec: Optional[dict] = None, news_items: Optional[List] = None
) -> str:
    """生成一句出图线索（中文，直接拼进英文 prompt 也可读）。

    优先级：spec 的 subtitle + 各节 heading + 素材标题；最多 6 个片段，总长 ≤ 400。
    """
    parts: List[str] = []
    if spec:
        for key in ("subtitle",):
            v = _clean(spec.get(key))
            if v:
                parts.append(v)
        for sec in spec.get("sections") or []:
            v = _clean(sec.get("heading"))
            if v:
                parts.append(v)
    for item in (news_items or [])[:6]:
        v = _clean(getattr(item, "title", ""))
        if v:
            parts.append(v)

    # 去重保序
    seen, unique = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            unique.append(p)

    text = "；".join(unique[:6])
    return text[:400]


def product_names(
    spec: Optional[dict] = None, news_items: Optional[List] = None
) -> List[str]:
    """从 spec / 素材里抽产品名，最多 4 个（用于"画面里要有这类东西"）。"""
    found: List[str] = []
    for text in (
        [str(spec.get(k, "")) for k in ("title", "subtitle")]
        + [_clean(x.get("heading")) for x in (spec or {}).get("sections") or []]
        + [_clean(getattr(x, "title", "")) for x in (news_items or [])[:6]]
        if spec
        else [_clean(getattr(x, "title", "")) for x in (news_items or [])[:6]]
    ):
        for m in _PRODUCT_RE.findall(text):
            if len(m) >= 3 and m not in found:
                found.append(m)
    return found[:4]


def scene_hints(text: str) -> List[str]:
    """正文/素材里出现的场景词（用于定构图）。"""
    t = str(text or "")
    return [h for h in _SCENE_HINTS if h in t][:5]

# 2026-12-29：封面元素要跟整篇文章的关键词走，不能只靠标题。
_KEYWORD_CANDIDATES = [
    "大模型", "模型", "智能体", "Agent", "AI", "算力", "芯片", "服务器", "数据中心",
    "代码", "编程", "开发者", "编辑器", "终端", "命令行", "API", "接口", "连接器",
    "办公", "文档", "表格", "会议", "工作台", "工作流", "自动化", "任务", "定时",
    "搜索", "浏览器", "手机", "客户端", "插件", "扩展", "知识库", "数据库",
    "机器人", "具身", "自动驾驶", "工厂", "流水线", "产线", "实验室", "论文",
    "成本", "效率", "提速", "翻倍", "降价", "免费", "开源", "闭源", "发布", "更新",
    "安全", "漏洞", "权限", "限制", "额度", "隐私", "风险", "攻击", "防护",
    "图像", "视频", "语音", "多模态", "提示词", "训练", "推理", "微调", "蒸馏",
    "基准", "评测", "对比", "排名", "数据", "指标", "用户", "团队", "产品",
]

_KEYWORD_ELEMENT_MAP = [
    (("代码", "编程", "开发者", "编辑器", "终端", "命令行", "API", "接口", "连接器", "插件"),
     "code window, terminal, API brackets, gear"),
    (("大模型", "模型", "智能体", "Agent", "AI", "训练", "推理", "微调", "蒸馏", "提示词", "多模态"),
     "brain, neural network, robot, circuit"),
    (("成本", "效率", "提速", "翻倍", "降价", "增长", "指标", "数据", "对比", "排名"),
     "chart, upward arrow, balance scale, coin"),
    (("安全", "漏洞", "权限", "限制", "额度", "隐私", "风险", "攻击", "防护"),
     "lock, shield, key, warning triangle"),
    (("办公", "文档", "表格", "会议", "工作台", "工作流", "自动化", "任务", "定时"),
     "document, spreadsheet, calendar, checklist, chat bubble"),
    (("芯片", "算力", "服务器", "数据中心", "工厂", "流水线", "产线", "实验室"),
     "chip, server rack, factory, circuit board"),
    (("搜索", "浏览器", "手机", "客户端", "知识库", "数据库"),
     "magnifier, browser window, smartphone, database cylinder"),
    (("机器人", "具身", "自动驾驶", "论文", "基准", "评测"),
     "robot arm, sensor, paper, test tube"),
    (("图像", "视频", "语音"),
     "image frame, play button, sound wave"),
]


def article_keywords(
    spec: Optional[dict] = None,
    news_items: Optional[List] = None,
    limit: int = 8,
) -> List[str]:
    """从整篇文章抽关键词；标题/副标题/章节权重高，正文只做补充。

    2026-12-29：之前正文提一句「服务器/芯片」就会把服务器画成封面主体，
    把标题里的「编程」「Claude / GPT-6.3」挤掉。现在按位置加权。
    """
    weighted: List[tuple] = []  # (text, weight)
    if spec:
        for key in ("title", "subtitle"):
            weighted.append((_clean(spec.get(key)), 5))
        for x in spec.get("lead") or []:
            weighted.append((_clean(x), 2))
        for sec in spec.get("sections") or []:
            weighted.append((_clean(sec.get("heading")), 3))
            for b in sec.get("blocks") or []:
                if not isinstance(b, dict):
                    continue
                for key in ("text", "caption"):
                    weighted.append((_clean(b.get(key)), 1))
                for key in ("items", "lines", "rows"):
                    for it in b.get(key) or []:
                        if isinstance(it, dict):
                            for k in ("title", "detail", "label", "note", "value"):
                                weighted.append((_clean(it.get(k)), 1))
                        else:
                            weighted.append((_clean(it), 1))
        for x in spec.get("closing") or []:
            weighted.append((_clean(x), 1))
    for item in (news_items or [])[:6]:
        weighted.append((_clean(getattr(item, "title", "")), 2))
        weighted.append((_clean(getattr(item, "description", "")), 1))
    weighted = [(t, w) for t, w in weighted if t]
    if not weighted:
        return []
    scores = {}
    for term in _KEYWORD_CANDIDATES:
        score = 0
        for t, w in weighted:
            n = t.lower().count(term.lower())
            if n:
                score += n * w
        if score:
            scores[term] = score
    # 标题里出现的主体（Claude / GPT-6.3）权重最高
    title_text = _clean((spec or {}).get("title", ""))
    for name in product_names(spec, news_items):
        bonus = 10 if name.lower() in title_text.lower() else 3
        scores[name] = scores.get(name, 0) + bonus
    for hint in scene_hints(" ".join(t for t, _ in weighted)):
        scores[hint] = scores.get(hint, 0) + 2
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    return [k for k, _ in ordered[:limit]]


def primary_subjects(spec: Optional[dict] = None, news_items: Optional[List] = None) -> List[str]:
    """文章标题里最关键的主体（如 Claude 5.6、GPT-6.3 Astra），封面必须画出来。

    2026-12-29：同一家的版本/代号要并成一个主体（Astra 是 GPT 这边的，
    不能拆成第三个独立 logo）。
    """
    title = _clean((spec or {}).get("title", ""))
    # 品牌 + 可选版本号 + 可选代号（如 GPT-6.3 Astra / Claude 5.6）
    pattern = re.compile(
        r"(Claude|GPT(?:-\d+(?:\.\d+)?)?|Gemini|DeepSeek|Qwen|Llama|Kimi|"
        r"豆包|通义|文心|元宝|混元)(?:[\s-]*\d+(?:\.\d+)?)?"
        r"(?:\s+[A-Z][A-Za-z0-9]{2,})?"
    )
    found = [m.group(0).strip() for m in pattern.finditer(title)]
    # 去掉被更长主体包含的短名（如 GPT-6.3 被 GPT-6.3 Astra 包含）
    dedup = []
    for f in found:
        if any(f != g and f.lower() in g.lower() for g in found):
            continue
        if f not in dedup:
            dedup.append(f)
    if dedup:
        return dedup[:3]
    names = product_names(spec, news_items)
    if not names and title:
        names = [m for m in _PRODUCT_RE.findall(title) if len(m) >= 3]
    in_title = [n for n in names if n.lower() in title.lower()]
    return (in_title or names)[:3]


def main_theme_for(keywords: List[str]) -> str:
    """从关键词判断文章主主题（封面主视觉），如 programming / cost / security。"""
    joined = " ".join(keywords or [])
    if any(k in joined for k in ("编程", "代码", "开发者", "IDE", "终端", "命令行")):
        return "programming / code competition"
    if any(k in joined for k in ("成本", "效率", "提速", "翻倍", "降价")):
        return "cost and efficiency comparison"
    if any(k in joined for k in ("安全", "漏洞", "权限", "风险", "防护")):
        return "security and risk"
    if any(k in joined for k in ("办公", "文档", "表格", "会议", "工作流", "自动化")):
        return "office workflow"
    return "AI technology comparison"


def visual_elements_for(keywords: List[str], main_theme: str = "") -> List[str]:
    """把关键词映射成 baoyu-cover-image 的图标/元素词汇（去重）。

    主主题是编程时把代码/终端/对比元素放最前，服务器/芯片/工厂这类环境元素
    只有排在关键词前 4 才保留，避免背景设施抢走画面。
    """
    out: List[str] = []
    joined = " ".join(keywords or [])
    env_terms = ("服务器", "数据中心", "工厂", "流水线", "产线", "实验室", "芯片", "算力")
    primary = set((keywords or [])[:4])
    for terms, elements in _KEYWORD_ELEMENT_MAP:
        matched = [t for t in terms if t.lower() in joined.lower()]
        if not matched:
            continue
        if any(t in env_terms for t in matched) and not any(t in primary for t in matched):
            continue
        for e in elements.split(", "):
            if e not in out:
                out.append(e)
    if "programming" in (main_theme or ""):
        code_first = ["code window", "terminal", "split-screen comparison", "trophy", "API brackets"]
        out = code_first + [e for e in out if e not in code_first]
    if "office" in (main_theme or ""):
        office_first = [
            "document", "spreadsheet", "presentation slide", "checklist",
            "calendar", "chat bubble",
        ]
        # 办公主题别让通用 AI 脑图/机器人抢画面
        ai_generic = {"brain", "neural network", "robot", "circuit"}
        out = office_first + [
            e for e in out if e not in office_first and e not in ai_generic
        ]
    return out[:8]
