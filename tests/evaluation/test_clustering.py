"""用匿名工具回执验证失败聚类。全部用例仅处理内存记录，不访问外部模型。"""

from copy import deepcopy
import json

from agent_harness.evaluation.evolution.clustering import analyze, describe, select_samples


def _request(remaining: int | None = 40) -> dict:
    """生成可干预的执行请求，remaining 是工具剩余次数，None 表示无回执。"""
    return dict(event="model_request_started", purpose="execution", remaining_tools=remaining)


def _row(run: str, sequence: str = "wrr", *, family=None, reason="独立检查失败", **signals) -> dict:
    """生成运行 run，sequence 用 w/r/f 表示写入、读取、定位失败，附加开发信号 signals。

    family 缺省时每次来自不同题；reason 为空时标记为成功对照。
    """
    events = [_request()]
    for index, action in enumerate(sequence, 1):
        name = {"w": "write_file", "r": "read_file", "f": "search_files"}[action]
        events.extend([dict(event="tool_result", name=name, ok=action != "f"), _request(40 - index)])
    return dict(run=run, reason=reason, family=family or "题族-" + run, signals=signals, events=events)


def test_behavior_sequence_partitions_matching_outcomes():
    """相同结果、写入次数和工具数的不同先后顺序分开，相同模式的不同独立题能聚到一起。"""
    records = [_row("a"), _row("b"), _row("c", "rrw"), _row("d", "rrw"),
               _row("e", reason="补丁正确但未交付"), _row("f", reason=""), _row("g", "ff"), _row("h", "ff")]
    original = deepcopy(records)
    result = analyze(records)
    assert (result["runs"], result["failed"], result["unassigned"]) == (8, 7, 1)
    assert [group["members"] for group in result["clusters"]] == [["a", "b"], ["c", "d"], ["g", "h"]]
    assert "写入后连续定位" in result["clusters"][0]["label"]
    assert "连续定位失败" in result["clusters"][-1]["label"]
    assert all(group["families"] == group["count"] == 2 for group in result["clusters"])
    assert result == analyze(records[::-1]) == json.loads(json.dumps(result))
    assert records == original


def test_complete_link_rejects_chain():
    """三种轨迹相邻距离合格，两端距离超出阈值，不能通过中间样本将首尾链式合并。"""
    # A、B 只差停止原因（0.15），B、C 差三项验证事实（0.1875），A、C 合计 0.3375。
    a = [_row(run) for run in ("a1", "a2")]
    b = [_row(run, stop="max_tool_calls") for run in ("b1", "b2")]
    c = [_row(run, stop="max_tool_calls", regression=False, verification="passed",
              wrote_after_verification=True) for run in ("c1", "c2")]
    assert len(analyze(a + b)["clusters"]) == len(analyze(b + c)["clusters"]) == 1
    result = analyze(a + b + c)
    assert result["threshold"] == 0.30 and result["method"] == "complete-link-v1"
    assert [group["members"] for group in result["clusters"]] == [["a1", "a2", "b1", "b2"], ["c1", "c2"]]
    assert "验证后再次写入" in result["clusters"][1]["label"]


def test_family_weighted_representative_and_priority():
    """同一题族大量重复不能移动中心或提高优先级，真实退化题数优先于失败频次。"""
    repeated = [_row(f"a-{i}", family="A", tokens=100, loss=True, triggered=True) for i in range(20)]
    others = [_row("b", tokens=200), _row("c", tokens=300)]
    regressions = [_row("d", "ff", loss=True), _row("e", "ff", loss=True)]
    records = repeated + others + regressions
    result = analyze(records)
    first, second = result["clusters"]
    assert first["id"] == result["target"] and first["loss_families"] == 2
    assert second["families"] == 3 and second["loss_families"] == 1
    assert second["count"] == 22 and second["losses"] == second["triggered"] == 20
    assert second["representative"] == analyze(repeated[:1] + others)["clusters"][0]["representative"] == "b"


def test_small_sample_and_empty_trace_fallback():
    """同一工单反复返修不会产生跨题簇，少量失败按原样返回，证据缺失不计为相似。"""
    repeated = [_row("b", family="同一工单"), _row("a", family="同一工单")]
    no_trace = [dict(_row("x"), events=[]), dict(_row("y"), events=[dict(event="model_response")])]
    records = repeated + no_trace + [_row("ok", reason="")]
    result = analyze(records)
    assert not result["clusters"] and result["target"] is None and result["unassigned"] == 4
    assert select_samples(records, result) == records
    assert analyze([])["failed"] == 0 and select_samples([], analyze([])) == []


def test_samples_balance_coverage_and_regression():
    """限额内保留目标簇代表、另一簇、单例及成功对照。退化优先，同题重复不能占满名额。"""
    repeats = [_row(f"a{i}", family="A") for i in range(14)]
    passed = [_row(f"ok{i}", family="重复" if i < 5 else str(i), reason="") for i in range(9)]
    records = repeats + [_row("b"), _row("c", "ff"), _row("d", "ff", loss=True),
                         _row("lone", reason="历史 CI 失败")] + passed
    result = analyze(records)
    samples = select_samples(records, result)
    assert len(samples) == 14 and len({r["run"] for r in samples}) == 14
    assert samples[0]["run"] == "d"
    assert {"lone", "a0", "b", "c", "d"} == {r["run"] for r in samples[:5]}
    assert all(r["reason"] for r in samples[:10]) and not any(r["reason"] for r in samples[10:])
    assert len({r["family"] for r in samples[10:]}) == 4
    assert samples == select_samples(records[::-1], result)
    assert all(any(r is original for original in records) for r in samples)


def test_projection_uses_only_observable_facts():
    """压缩和交接不触发，返修隔离前一段写入。公开摘要及簇标签不出现任意原文或编号。"""
    secret = "敏感原文"
    records = []
    for key in ("1", "2"):
        row = _row(secret + key, "w", reason=secret, stop=secret, verification=secret)
        row["events"][-1]["purpose"] = "summary"
        row["events"].extend([
            dict(_request(), intervenable=False),
            dict(event="tool_result", name=secret, ok=None, path=secret),
            dict(event="tool_result", run=key, name="read_file", ok=True),
            dict(_request(None), run=key),
        ])
        records.append(row)
    result = analyze(records)
    stats = describe(records[0])
    assert stats["first_request_after_write"] is None and stats["last_remaining_tools"] is None
    assert stats["max_reads_after_write"] == 0 and stats["requests"] == stats["tools"] == 2
    assert secret not in str(stats) and secret not in result["clusters"][0]["label"]


def test_full_batch_stays_reproducible():
    """让 500 条不同特征进入同一分区，核对任务上限处代表和归组均无遗漏。"""
    records = [_row(f"run-{i}", tokens=100 + i, family=f"task-{i % 50}") for i in range(500)]
    result = analyze(records)
    cluster, = result["clusters"]
    assert cluster["count"] == len(set(cluster["members"])) == 500
    assert cluster["representative"] in cluster["members"] and cluster["families"] == 50
    assert result["unassigned"] == 0
