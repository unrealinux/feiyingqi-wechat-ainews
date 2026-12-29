"""封面线索：出图 prompt 要贴着文章内容，不是只靠标题选固定主题。

2026-11-20：封面只看标题 → pick_theme → 固定英文 prompt，正文写了什么完全无关。
Agnes 出图接口只吃文字（image_url 被明确拒绝），所以走语义层注入。
"""

from unittest.mock import patch

from src.fetcher import NewsItem
from src.cover_context import cover_context, product_names, scene_hints


SPEC = {
    "title": "Agnes 把 Agent 成本砍到 1/27",
    "subtitle": "双系统决策让智能体提速 14 倍",
    "sections": [
        {"heading": "成本结构变了，不是跑分变了"},
        {"heading": "办公文档里怎么落地"},
    ],
}
ITEMS = [NewsItem("Agnes 让 Agent 效率提速 14 倍", "https://a", "量子位", "成本降到 1/27")]


def test_context_combines_spec_and_material():
    ctx = cover_context(SPEC, ITEMS)
    assert "双系统决策" in ctx
    assert "成本结构" in ctx
    assert "Agnes" in ctx
    assert ctx.count("Agnes") <= 2, "重复片段应去重"


def test_product_names_and_scene_hints():
    names = product_names(SPEC, ITEMS)
    assert any("Agnes" in n for n in names)
    hints = scene_hints("办公文档里的智能体工作台")
    assert "办公" in hints and "文档" in hints


def test_cover_prompt_includes_article_context():
    """端到端：generate_ai_photo_cover 发给 Agnes 的 prompt 带文章线索。"""
    from src import ai_photo_cover as apc

    captured = {}

    def fake_fetch(api_key, prompt, endpoint="", size="", timeout=0):
        captured["prompt"] = prompt
        return b"fake-jpeg"  # 走不到 _compose 没关系，这里只验证 prompt

    with patch.object(apc, "_fetch_agnes_image", side_effect=fake_fetch), \
         patch("src.config.load_config", return_value={
             "agnes": {"api_key": "sk-test", "base_url": "https://api.agnes-ai.cn/v1"}
         }), \
         patch.object(apc, "_compose", return_value=b"out"):
        apc.generate_ai_photo_cover(
            "Agnes 把成本砍到 1/27", "/tmp/x.jpg", spec=SPEC, news_items=ITEMS
        )

    p = captured["prompt"]
    assert "Agnes" in p
    assert "双系统决策" in p or "成本结构" in p
    assert "Claude" in p or "Agnes" in p


def test_baoyu_failure_falls_back_to_direct_agnes(monkeypatch):
    """baoyu-image-gen 挂了（脚本缺失/超时）要能退回直连 Agnes，不中断出稿。"""
    from src import ai_photo_cover as apc

    monkeypatch.setattr(apc, "_fetch_baoyu_image", lambda *a, **k: None)
    called = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": [{"url": "https://img.example/x.png"}]}

    class _Img:
        status_code = 200
        content = b"bytes"

    def fake_post(url, **kw):
        called["post"] = url
        return _Resp()

    monkeypatch.setattr(apc.requests, "post", fake_post)
    monkeypatch.setattr(apc.requests, "get", lambda *a, **k: _Img())
    raw = apc._fetch_agnes_image("sk-test", "p", "https://api.agnes-ai.cn/v1/images/generations")
    assert raw == b"bytes"
    assert "images/generations" in called["post"]


def test_ark_image_uses_plan_endpoint_and_seedream_model(monkeypatch):
    """Ark 出图：必须走 plan 端点 + doubao-seedream-5.0-flash + 16:9 大图（2026-12-29 实测）。"""
    from src import ai_photo_cover as apc

    seen = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"data": [{"url": "https://img.example/a.png"}]}

    class _Img:
        status_code = 200
        content = b"ark-bytes"

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, json=json)
        return _Resp()

    monkeypatch.setattr(apc.requests, "post", fake_post)
    monkeypatch.setattr(apc.requests, "get", lambda *a, **k: _Img())
    cfg = {"ark": {"api_key": "ark-test", "base_url": "https://ark.cn-beijing.volces.com/api/plan/v3"}}
    raw = apc._fetch_ark_image(cfg, "prompt")
    assert raw == b"ark-bytes"
    assert seen["url"].endswith("/api/plan/v3/images/generations")
    assert seen["json"]["model"] == "doubao-seedream-5.0-flash"
    assert seen["json"]["size"] == "2048x1152"


def test_baoyu_cover_prompt_uses_skill_template(tmp_path):
    """封面 prompt 走 baoyu-cover-image：读 EXTEND 偏好、含标题与 no text、落盘 cover.md。"""
    from src.baoyu_cover import build_prompt, load_prefs

    prefs = load_prefs()
    assert prefs["preferred_palette"] == "elegant"
    prompt = build_prompt("Claude 5.6 编程双超 GPT-6.3", context="双系统决策", output_dir=str(tmp_path))
    assert "Claude 5.6 编程双超 GPT-6.3" in prompt
    assert "elegant" in prompt
    assert "Claude 5.6 编程双超 GPT-6.3" in prompt
    assert (tmp_path / "prompts" / "cover.md").is_file()


def test_article_keywords_and_visual_elements_from_full_text():
    """关键词来自整篇文章（章节/块/素材），不是只从标题取。"""
    from src.cover_context import article_keywords, visual_elements_for

    spec = {
        "title": "Claude 5.6 编程双超 GPT-6.3",
        "subtitle": "成本降 72% 之后怎么选",
        "sections": [
            {"heading": "代码窗口与终端里的实测", "blocks": [
                {"type": "p", "text": "团队把推理成本压到 1/27，芯片和服务器也受影响"},
            ]},
        ],
    }
    kws = article_keywords(spec, [])
    assert any(k in kws for k in ("代码", "成本", "芯片", "服务器")), kws
    elements = visual_elements_for(kws)
    assert elements, "应映射出画面元素"


def test_cover_focuses_on_title_subjects_and_programming_not_infra():
    """2026-12-29 回归：标题里的 Claude/GPT-6.3 与编程主题必须当主体，
    正文提一句服务器/芯片不能把服务器货架画成封面主角。"""
    from src.cover_context import (
        article_keywords,
        main_theme_for,
        primary_subjects,
        visual_elements_for,
    )

    spec = {
        "title": "Claude 5.6连发两弹 编程双超GPT-6.3 Astra之后",
        "subtitle": "代码实测、成本与芯片算力的连锁反应",
        "sections": [{"heading": "代码窗口与终端里的实测", "blocks": [
            {"type": "p", "text": "团队把推理成本降了 72%，服务器和芯片供给也被拉动"},
        ]}],
    }
    kws = article_keywords(spec, [])
    subjects = primary_subjects(spec, [])
    theme = main_theme_for(kws)
    elements = visual_elements_for(kws, theme)

    assert any("Claude" in x for x in subjects), subjects
    assert any("GPT-6.3" in x and "Astra" in x for x in subjects), subjects
    assert not any(x == "Astra" for x in subjects), "Astra 属于 GPT 这边，不能拆成独立主体"
    assert "programming" in theme
    assert "code window" in elements
    assert "server rack" not in elements, "正文顺带提到的服务器不能进画面元素"


def test_baoyu_prompt_includes_recognizable_logo_emblems():
    from src.baoyu_cover import build_prompt

    prompt = build_prompt(
        "Claude 5.6 编程双超 GPT-6.3",
        primary_subjects=["Claude", "GPT-6.3"],
        main_theme="programming / code competition",
        keywords=["编程", "Claude", "GPT-6.3"],
        visual_elements=["code window", "split-screen comparison"],
    )
    assert "Brand emblem treatment" in prompt
    assert "Claude" in prompt and "asterisk" in prompt
    assert "GPT" in prompt and "blossom" in prompt
