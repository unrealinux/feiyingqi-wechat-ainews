"""用量台账：文本 LLM 与出图调用的 usage 落盘（2026-12-29）。"""

import json
from types import SimpleNamespace

import src.monitoring as monitoring
from src.summarizer import _log_llm_usage


def test_record_usage_writes_jsonl():
    monitoring.record_usage("editorial_spec", "deepseek-v4.1-flash-1214",
                            {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30})
    rows = [json.loads(l) for l in monitoring.USAGE_LOG.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["source"] == "editorial_spec"
    assert rows[-1]["usage"]["total_tokens"] == 30


def test_log_llm_usage_accepts_sdk_usage_object():
    resp = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=7, total_tokens=12))
    _log_llm_usage("editorial_spec", "m", resp)
    row = json.loads(monitoring.USAGE_LOG.read_text(encoding="utf-8").splitlines()[-1])
    assert row["usage"]["total_tokens"] == 12
