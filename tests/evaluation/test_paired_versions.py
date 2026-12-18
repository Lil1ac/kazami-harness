"""无需凭据和 Docker 即可验证四题配对顺序、重连边界与传输计量。"""

import asyncio
from collections import Counter
import json
from pathlib import Path
import runpy

import httpx
import pytest

from agent_harness.evaluation.versions import PUBLIC
from agent_harness.runtime.runner import run_task
from agent_harness.storage.runs import RunStore
from tests.helpers.streaming import model_stream_response
from tests.runtime.test_runner import manifest, response, SECRET


def test_paired_cleanup_requires_report_and_run():
    """校验执行摘要与独立评分的真实字段，任一层清理未确认时均不得继续派发。"""
    check = runpy.run_path(str(PUBLIC / "paired.py"))["check_cleanup"]
    clean = {"cleanup_status": "complete"}
    check({"trials": [{"grade": {"status": "failed"}}]}, clean)
    for report, summary in (
        ({}, {}), ({}, {"cleanup_status": "unknown"}), ({"stop_reason": "cleanup_unconfirmed"}, clean),
        ({"trials": [{"grade": {"reason": "cleanup_unconfirmed"}}]}, clean),
    ):
        with pytest.raises(RuntimeError, match="清理"):
            check(report, summary)


def test_paired_plan_exact_slots():
    """每版本只运行原四题各三次，题内交替顺序，两组合计先行次数相同。"""
    driver = runpy.run_path(str(PUBLIC / "paired.py"))
    slots = driver["schedule"]()
    plan = driver["read"](PUBLIC / "protocol.json")
    dev = {r["instance_id"] for r in plan["cases"] if r["split"] == "dev"}
    assert len(slots) == len({r["run"] for r in slots}) == 24
    assert {(r["case"], r["arm"], r["repeat"]) for r in slots} == {
        (key, arm, repeat) for key in dev for arm in "CD" for repeat in (1, 2, 3)}
    assert Counter(s["arm"] for s in slots[::2]) == {"C": 6, "D": 6}
    assert slots == driver["schedule"]()


@pytest.mark.parametrize("fault,connects,complete", [(httpx.ConnectError, 3, True), (httpx.ReadTimeout, 1, False)])
def test_reconnect_ledger(tmp_path: Path, fault, connects: int, complete: bool):
    """用 fault 模拟发出前后故障，在 tmp_path 验证连接次数 connects 和用量完整性 complete。"""
    count = 0
    value = manifest(tmp_path, max_http_attempts_per_turn=1)
    runs = tmp_path / "runs"

    def send(request):
        """前两次触发可控的故障，若重连成功则为 request 返回一份有效的流式回执。"""
        nonlocal count
        count += 1
        if count < 3:
            raise fault(SECRET, request=request)
        return model_stream_response(200, json=response(content="已完成"))

    result = asyncio.run(run_task(value, runs, SECRET, transport=httpx.MockTransport(send))).result
    events = RunStore.read(runs, str(value.run_id)).events
    retries = [e.payload for e in events if e.type == "model_connect_retry"]
    assert count == connects and result.connect_retries == len(retries) == connects - 1
    assert result.http_attempts == result.model_turns == 1
    assert result.usage_complete == complete
    assert SECRET not in json.dumps(retries)
    assert (result.execution_status == "completed") == complete


@pytest.mark.parametrize("mutation", ["duplicate", "formal", "secret", "invented_pass", "wrong_archive",
                                     "fake_responses", "unknown_name"])
def test_only_verified_development_receipts_are_published(tmp_path, mutation):
    """将 mutation 指定的错配加入临时回执 tmp_path，拒绝泄露未声明字段、污染正式题和虚假成绩。"""
    from agent_harness.evaluation.versions import read_report

    for name in ("protocol.json", "development.json"):
        (tmp_path / name).write_bytes((PUBLIC / name).read_bytes())
    before = read_report(tmp_path)
    data = before["development"]
    rows = data["trials"]
    if mutation == "duplicate":
        rows[-1] = rows[0]
    elif mutation == "formal":
        rows[0]["case"] = next(c["instance_id"] for c in before["cases"] if c["split"] == "test")
    elif mutation == "secret":
        rows[0]["prompt"] = "private"
    elif mutation == "invented_pass":
        rows[0].update(resolved=False, delivered=True)
    elif mutation == "fake_responses":
        rows[0]["responses"] = {"first": rows[0]["calls"], "extra": 1}
    elif mutation == "unknown_name":
        rows[0]["responses"] = {"=CSV_FORMULA()": 1}
    else:
        data["base"] = "a" * 64
    (tmp_path / "development.json").write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError):
        read_report(tmp_path)


def test_development_pairing_excludes_invalid_and_stays_by_case(monkeypatch):
    """通过 monkeypatch 临时加载发布脚本，验证按题聚类、零基线和不完整模型回执。"""
    monkeypatch.syspath_prepend(str(PUBLIC))
    report = runpy.run_path(str(PUBLIC / "paired_results.py"))
    rows = []
    for slot, item in enumerate(report["p"].schedule()):
        d_arm = item["arm"] == "D"
        # 构造只在 D 上通过、但第 3 轮无法正常结束的样本，确保通过与交付分开计算。
        delivered = d_arm and item["repeat"] < 3
        rows.append(dict(item, slot=slot, valid=True, complete=True, model="same", responses={"same": 2}, tokens=20,
                         reads=2, rereads=0, returns=0, tools=8, seconds=5, peak=80 if d_arm else 100,
                         calls=2, http_ok=2, reconnects=0, input_tokens=18, output_tokens=2,
                         cached=13, uncached=5, offloads=0, deduplicated=0, summaries=0, closeout_calls=1, timeouts=0,
                         verified=delivered, resolved=d_arm, delivered=delivered,
                         status="completed" if delivered else "limit_exceeded",
                         stop="final_answer" if delivered else "max_tool_calls"))
    result = report["comparisons"](rows)
    assert result["resolved"]["ci95_pp"] == [100, 100] and len(result["matched"]) == 12
    assert result["delivered"]["wins"] == 8 and result["delivered"]["ties"] == 4
    assert [entry[1] for entry in report["goals"](result).values()] == [True, True, False, None, True, True]
    rows[0]["valid"] = False
    rows[2]["model"] = "other"
    rows[4]["responses"] = {"other": 1, "same": 1}
    partial = report["comparisons"](rows)
    assert len(partial["alias"]["slots"]) == 11 and len(partial["uniform"]["slots"]) == 9
    assert len(partial["matched"]) == 10 and partial["resolved"]["ci95_pp"] is None
    assert next(iter(report["goals"](partial).values())) == ("12/12", True)
    unfinished = report["comparisons"](rows[:-1])
    assert all(entry[1] is None for entry in report["goals"](unfinished).values())
    with pytest.raises(ValueError, match="重复"):
        report["comparisons"](rows + rows[:1])

