"""用持久事件验证运行详情中的缓存计数、归档回读和实际折叠次数。"""

from uuid import uuid4

import pytest

from agent_harness.schemas import RunEvent
from agent_harness.web.service import _context_view


def _events(records: list[tuple[str, dict]]) -> list[RunEvent]:
    """把 records 的事件名、载荷配对编号，返回同一运行的已准备上下文及其后续事件。"""
    run_id = uuid4()
    items = [("context_prepared", {"instruction": {"status": "missing"}}), *records]
    return [RunEvent(run_id=run_id, seq=i, elapsed_ms=i, type=kind, payload=data)
            for i, (kind, data) in enumerate(items, 1)]


@pytest.mark.parametrize(("usage", "expected"), [
    ({"prompt_tokens": 80, "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 20}, (60, 40)),
    ({"prompt_tokens": 80, "prompt_tokens_details": {"cached_tokens": 0}}, (0, 100)),
    ({"prompt_tokens": 80}, (None, None)),
    ({"prompt_tokens": 80, "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 30}, (None, None)),
    (None, (None, None)),
])
def test_segment_cache_counts_require_complete_provider_details(usage: dict | None, expected: tuple) -> None:
    """第二轮给定 usage，None 表示尚未完成；expected 为含首轮的命中和未命中输入总量。"""
    records = [
        ("model_request_started", {"model_turn": 1}),
        ("model_response", {"model_turn": 1, "usage": {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": 0}}}),
        ("model_request_started", {"model_turn": 2, "purpose": "summary"}),
    ]
    if usage is not None:
        records.append(("model_response", {"model_turn": 2, "usage": usage}))
    result = _context_view(_events(records))
    assert result.summary_calls == 1
    assert (result.prompt_cache_hit_tokens, result.prompt_cache_miss_tokens) == expected


def test_context_counters_are_not_limited_to_last_fifty_details() -> None:
    """只裁最近的原文页和操作详情，保留全部计数；失败回读不纳入成功页数。"""
    records = []
    for i in range(60):
        records.append(("context_action", {
            "kind": "deduplicate" if i < 4 else "offload", "model_turn": i + 1,
            "source_start": i + 2, "source_end": i + 3, "duplicate_of": 1 if i < 4 else None,
            "before_bytes": 3000, "after_bytes": 900, "source_sha256": "a" * 64, "reference": "ref",
        }))
        records.append(("tool_result", {"name": "read_context", "result": {
            "ok": i != 0, "data": {"reference": "ref", "offset": i, "next_offset": i + 1},
        }}))
    result = _context_view(_events(records))
    assert len(result.actions) == len(result.reads) == 50
    assert (result.action_count, result.offload_count, result.deduplicate_count, result.read_count) == (60, 56, 4, 59)
