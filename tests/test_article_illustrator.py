"""正文自动插图：prompt/插入/上传替换（2026-12-29）。"""

from pathlib import Path

import src.article_illustrator as ai
import src.publisher as publisher_module


def test_illustrate_article_inserts_image_after_first_section(tmp_path, monkeypatch):
    html = (
        '<section><p style="font-size:20px">壹 第一节</p><p>正文一</p>'
        '<p style="font-size:20px">贰 第二节</p><p>正文二</p></section>'
    )
    import src.ai_photo_cover as apc
    monkeypatch.setattr(apc, "_fetch_ark_image", lambda *a, **k: b"PNGDATA")
    spec = {"title": "测试标题", "sections": [{"heading": "第一节"}, {"heading": "第二节"}]}
    out = ai.illustrate_article("测试标题", spec, html, output_root=str(tmp_path))
    assert "data-article-illustration" in out
    assert out.index("data-article-illustration") < out.index("贰 第二节")
    assert list(tmp_path.rglob("*.png"))


def test_publisher_replaces_local_image_with_wechat_url(monkeypatch, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"x")
    pub = publisher_module.WeChatPublisher.__new__(publisher_module.WeChatPublisher)
    monkeypatch.setattr(pub, "_resolve_local_image", lambda src: img)
    monkeypatch.setattr(pub, "_upload_article_image", lambda path: "https://mmbiz.qpic.cn/x.png")
    content = '<p><img src="illustrations/x/a.png" style="width:100%"></p>'
    out = pub._upload_local_content_images(content)
    assert "https://mmbiz.qpic.cn/x.png" in out
    assert "illustrations/x/a.png" not in out
