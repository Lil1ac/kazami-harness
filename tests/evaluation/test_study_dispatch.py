"""study-v5 只用内存夹具和隔离目录检查预算、交叉计量、发布与停机。"""

from collections import Counter
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[2] / "evals/study-v5"  # 驱动入口，测试不读取真实实验题目。


@pytest.fixture()
def lab(monkeypatch, tmp_path):
    """为 monkeypatch 和 tmp_path 分配隔离账本，返回宿主模块与仅含虚构编号的协议。"""
    monkeypatch.syspath_prepend(str(HERE))
    d = importlib.import_module("dispatch")
    r = d.r
    monkeypatch.setattr(r, "HOME", tmp_path)
    monkeypatch.setattr(r, "TRIALS", tmp_path / "trials")
    monkeypatch.setattr(r, "PLAN", tmp_path / "plan.json")
    monkeypatch.setattr(d, "PUBLIC", tmp_path / "public.json")
    monkeypatch.setattr(d.b, "SAFETY", tmp_path / "safety.pause")
    monkeypatch.setattr(d.b, "MANUAL", tmp_path / "manual.pause")
    dev = [f"dev{i}" for i in range(12)]
    formal = [f"blind{i}" for i in range(28)]
    cases = dict(dev=dev, formal=formal, ablation=dev[:6], stability=formal[:4])
    r.store(r.PLAN, dict(study="study-v5", max_calls=15360, max_trials=256, cases=cases, model=r.MODEL,
                         base=r.BASE, phases=r.CAPS, limits=r.LIMITS))
    return SimpleNamespace(d=d, r=r, cases=cases, rc=d.receipts)


def test_exact_schedule(lab):
    """核对 lab 的全部组别上限、顺序重放、跨批身份和正式额外试次。"""
    ids = set()
    for phase, arms in zip(lab.r.PHASES, ("M", "H0 H1", "H1 H2", "H2 H3", "Full Drop1 Drop2 Drop3",
                                         "H0 Hstar M", "H0 Hstar"), strict=True):
        selections = arms.split()
        details, slots = lab.r.design(phase, selections, lab.cases)
        assert lab.r.design(phase, selections, lab.cases) == (details, slots)
        assert len(slots) == lab.r.CAPS[phase]
        counts = Counter(x["arm"] for x in slots)
        assert len(set(counts.values())) == 1 and set(counts) == set(selections)
        if phase == "formal":
            assert all(x["repeat"] == 1 for x in slots[:84])
            assert {x["case"] for x in slots[84:]} == set(lab.cases["stability"])
        ids.update(x["run"] for x in slots)
    assert len(ids) == 256


def test_illegal_arms(lab):
    """验证 lab 无法以校准或正式阶段名义插入额外分组。"""
    for phase, arms in (("calibration", ["H0"]), ("formal", ["H0", "M"]), ("dev1", ["H2", "H1"])):
        with pytest.raises(ValueError):
            lab.r.design(phase, arms, lab.cases)


def test_ledger_and_no_replay(lab, monkeypatch):
    """注入 lab 的合成已启动槽位，monkeypatch 隔离系统资源检查，确认重复请求与缺失回执均无法绕过。"""
    monkeypatch.setattr(lab.d.b, "check_health", lambda: None)  # 测试替身无参数，不检查宿主剩余空间。
    slot = lab.r.TRIALS / "unique"
    slot.mkdir(parents=True)
    path = slot / "requests.jsonl"
    start = dict(n=1, started=True, model=lab.r.MODEL, size=1024)
    log = [start, dict(n=1, retry=1), dict(n=1, status=200, peer="a" * 64)]
    path.write_text("".join(json.dumps(x) + "\n" for x in log), encoding="utf8")
    assert lab.d.count_sent(slot) == 1
    assert lab.rc.network(slot)["reconnects"] == 1
    with pytest.raises(ValueError, match="已进入推理"):
        lab.d.run_worker(dict(slots=[dict(run="unique")]), 0, b"")
    with path.open("a", encoding="utf8") as out:
        out.write(json.dumps(start) + "\n")
    with pytest.raises(ValueError, match="账本异常"):
        lab.rc.network(slot)


def test_blind_publication(lab):
    """在 lab 部分正式试次结束时仅发布进度，拒绝提前解封及意外泄露入参。"""
    detail, slots = lab.r.design("formal", ["H0", "Hstar", "M"], lab.cases)
    spec = dict(formal=dict(details=detail, slots=slots, digests={"H0": lab.r.BASE, "Hstar": "b" * 64}))
    item = slots[0]
    public = dict(item, calls=1, hidden="never-export")
    lab.r.store(lab.r.TRIALS / item["run"] / "result.json", dict(run=item["run"], net=dict(calls=1), public=public))
    assert lab.d.publish(spec, "running", "formal") == (1, 1)
    output = lab.r.read(lab.d.PUBLIC)
    assert output["trials"] == [] and output["batches"][0]["finished"] == 1
    assert "never-export" not in str(output)
    with pytest.raises(ValueError, match="盲测"):
        lab.d.publish(spec, "complete", unseal=True)


def test_read_overlap(lab):
    """lab 的两页并集、局部交叠和改版后回读不能双计。"""
    lines = []
    for sha, start, count in (("A", 0, 100), ("A", 100, 100), ("A", 80, 60), ("A", 90, 150), ("B", 30, 20)):
        data = dict(offset=start, bytes_read=count, path="file", sha256=sha)
        lines.append(dict(type="tool_result", payload=dict(name="read_file", result=dict(ok=True, data=data))))
    assert lab.rc.read_coverage(lines) == dict(read_bytes=430, duplicate_bytes=170)


def test_unsettled_usage(lab):
    """使用 lab 的一条已知用量和一条断流，确认只有已知总量，不能伪造峰值和缓存。"""
    rows = [dict(total_tokens=30, prompt_tokens=20, completion_tokens=10), None]
    result = lab.rc.metering(rows, dict(usage_complete=False, known_tokens=30), dict(calls=2, statuses=[200, 200]))
    assert result == dict(complete=False, tokens=30, cached=None, uncached=None, peak=None)
    with pytest.raises(ValueError, match="完整用量"):
        lab.rc.metering(rows, dict(usage_complete=True, known_tokens=30), dict(calls=2, statuses=[200, 200]))


def test_mini_format_interrupt(lab):
    """由 lab 的原生格式中断和正常动作复核全部响应，拒绝把普通用户输入当成计费请求。"""
    reply = dict(model="fixture", usage=dict(total_tokens=1409))
    success = dict(model="fixture", usage=dict(total_tokens=700))
    messages = [dict(role="user"), dict(role="user", extra=dict(response=reply, interrupt_type="FormatError")),
                dict(role="assistant", extra=dict(response=success)), dict(role="tool")]
    assert lab.rc.native_responses(messages) == [reply, success]
    with pytest.raises(ValueError, match="未知"):
        lab.rc.native_responses([dict(role="user", extra=dict(response=success))])


def test_reproduction_attempts(lab):
    """用 lab 识别实际接受的复现，排除被额度拒绝的调用和不同类别的候选复验。"""
    lines = []
    for i, (action, status, code) in enumerate([("reproduce", "error", "reproduction_error"),
            ("reproduce", "failed", None), ("reproduce", None, "skipped_limit"), ("deliver", "failed", None)]):
        fn = dict(name="run_command", arguments=json.dumps(dict(argv=["harness-" + action])))
        msg = dict(tool_calls=[dict(id=i, function=fn)])
        lines.append(dict(type="assistant_message", payload=dict(message=msg)))
        result = dict(ok=code is None, error=dict(code=code), data=dict(baseline=dict(status=status)))
        lines.append(dict(type="tool_result", seq=i + 1, payload=dict(call_id=i, result=result)))
    assert lab.rc.reproductions(lines) == dict(valid_reproductions=1, invalid_reproductions=1, first_reproduction_seq=2)
