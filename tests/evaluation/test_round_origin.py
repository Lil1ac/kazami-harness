"""用虚构首代账本验证已付费开发试次的接续边界，不读取本机研究材料。"""

from copy import deepcopy
import importlib
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import record


def _entry(protocol, phase, key, name, value, count=1):
    """由旧 protocol、phase、key、角色 name 和输入 value 构造带 count 笔合成回执的试次。"""
    identity = fingerprint([protocol, phase, "C", 1, key, name, value])
    run = str(uuid5(NAMESPACE_URL, identity))
    slot = dict(case_id=key, run_id=run, strategy=name, repeat=0)
    ledger = [dict(run_id=run, slot=run, turn=i + 1, arm=name, status="settled", unit="microcredits",
                   tokens=3, charge=5, error=None, model="qwen4",
                   purpose="evolution" if phase == "generate" else "execution") for i in range(count)]
    return dict(phase=phase, arm="C", slot=slot, identity=identity, seconds=1, ledger=ledger)


@pytest.fixture
def source(tmp_path, monkeypatch):
    """在 tmp_path 冻结一份虚构清单，monkeypatch 仅替代证书、题面与单题评分原件。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("round_origin", "journal", "analysis", "roster", "prepare", "study", "service_meter", "worker")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        m = importlib.import_module("round_origin")
        journal = importlib.import_module("journal")
        home = tmp_path / ".runtime"
        old, archive = home / "old", tmp_path / "archive"
        monkeypatch.setattr(m.r, "ROOT", tmp_path)
        monkeypatch.setattr(m.r, "HOME", home)
        monkeypatch.setattr(m, "OLD", old)
        monkeypatch.setattr(m, "ARCHIVE", archive)
        plan = dict(dev=[f"dev-{i}" for i in range(12)])
        code = fingerprint([plan, m.prepare.config().freeze_models().model_dump(mode="json"), {}])
        monkeypatch.setattr(m, "PROTOCOL", code)
        initial = []
        for key in plan["dev"]:
            item = _entry("earlier", "baseline", key, "A", None)
            run = item["slot"]["run_id"]
            step = dict(event="model_request_started", purpose="execution", run=run, seq=1, remaining_tools=29)
            initial.append(dict(item, record=record(run, "独立检查失败", [step], family=key)))
        state = dict(protocol="new", inherited=["earlier"] * 12, hashes=list(map(fingerprint, initial)),
                     active=None, carry=[_entry("earlier", "generate", "", "generator", None)])
        certs = {k: fingerprint(k) for k in plan["dev"]}
        proof = dict(protocol="new", caps=dict(max_cost_credits=1), origin=dict(certificates=certs))
        continuation = m.r.put(old / "continuation.json", dict(proof, protocol=code))
        baseline = m.r.put(old / "baseline.json", dict(protocol=code))
        approval = dict(stage="full", protocol=code, baseline=baseline, approved=continuation,
                        continuation=continuation, caps=proof["caps"], certificates=certs)
        m.r.put(old / "approved-full.json", approval)
        monkeypatch.setattr(m, "APPROVAL", fingerprint(approval))

        records = m.history(initial)
        evolution = m.evolution_state()
        analysis = m.profile(records)
        facts = m.inputs(evolution, records, analysis)
        gen = _entry(code, "generate", "", "generator", facts, 2)
        candidate = dict(trigger=dict(event="start"), steps=[dict(action="hint", text="缩小搜索范围")])
        gen.update(proposal=dict(strategy=candidate), diagnostics=[dict(code="invalid_schema"), dict(code="ok")])
        evolution["draft"] = dict(proposal=gen["proposal"], diagnostics=gen["diagnostics"], analysis=analysis)
        m.screen(evolution, records)
        screened = evolution["rounds"][0]
        m.r.put(old / "screen-1.json", dict(protocol=code, diagnostics=gen["diagnostics"], reason=None,
                                            digest=screened["digest"], replay=screened["replay"], admitted=True))
        saved = [*initial, gen]

        def outcome(report, slot, strategy, bound, suite, split, records):
            """验证报告 report 属于 slot，核对策略、证书、虚构题面、阶段和请求，再返回评分或拒绝凭据。"""
            assert report["id"] == slot["run_id"] and split == "dev" and suite == slot["case_id"]
            assert bool(strategy) == (slot["strategy"] == "candidate") and bound["certificate"] == certs[suite]
            assert records[0]["run_id"] == report["id"]
            return report["outcome"]

        def decision(key):
            """返回临时题号 key 对应的虚构证书。"""
            return dict(certificate=certs[key])

        def material(plan, key):
            """确认 key 属于 plan 的开发分区，以题号代替真实题面。"""
            assert key in plan["dev"]
            return key

        monkeypatch.setattr(m.prepare, "decision", decision)
        monkeypatch.setattr(m.prepare, "material", material)
        monkeypatch.setattr(m.prepare, "report_folder", (home / "reports").joinpath)
        monkeypatch.setattr(m.worker, "outcome", outcome)
        for i, arm in enumerate(["baseline", "candidate", "candidate", "baseline"] * 2 + ["baseline", "candidate"]):
            key = plan["dev"][i // 2]
            entry = _entry(code, "dev", key, arm, candidate if arm == "candidate" else None, 29 if i == 9 else 1)
            run = entry["slot"]["run_id"]
            folder = home / "executions" / run
            m.r.put(folder / "progress.json", dict(slot=entry["slot"], report=run, state="completed",
                                                   active=False, stop=None, certificate=certs[key]))
            if i < 9:
                data = dict(trial=dict(valid=True), record=dict(run=run))
                saved.append(dict(entry, **data))
                m.r.put(folder / "result.json", data)
            else:
                data = dict(disqualified="protected_check", record=None)
            m.r.put(home / "reports" / run / "report.json", dict(id=run, experiment=dict(split="dev"), outcome=data))
        for i, item in enumerate(saved):
            journal.persist(old / "entries" / f"{i:04}.json", item)
        batch = dict(active=entry["slot"], ledger=entry["ledger"], reason=None, seconds=1,
                     prior=dict(calls=24, charge=120, tokens=72, seconds=23))
        active = dict(phase="dev", identity=entry["identity"], batch=batch)
        previous = dict(state, protocol=code, hashes=list(map(fingerprint, saved)), active=active)
        journal.persist(old / "journal.json", previous)
        total = dict(calls=53, tokens=159, microcredits=265, seconds=24, reserved=0, unresolved=0)
        monkeypatch.setattr(m, "TOTAL", total)
        shutil.copytree(home, archive / ".runtime")
        hashes = {p.relative_to(tmp_path).as_posix(): m.r.digest(p) for p in home.rglob("*") if p.is_file()}
        monkeypatch.setattr(m, "MANIFEST", m.r.put(archive / "manifest.json", hashes))
        yield SimpleNamespace(module=m, plan=plan, entries=initial, state=state, proof=proof, previous=previous)
    finally:
        for name in names:
            sys.modules.pop(name, None)


def test_disqualified_prefix_retains_all_receipts(source):
    """接续 source 后的拒绝记录没有评分，旧账原样保留，追加新代不会改变签发证明。"""
    s = source
    s.module.extend(s.plan, s.entries, s.state, s.proof)
    assert len(s.entries) == len(s.state["inherited"]) == 23 and s.state["active"] is None
    assert s.state["hashes"] == list(map(fingerprint, s.entries)) == s.proof["hashes"]
    assert s.state["inherited"][12:] == [s.module.PROTOCOL] * 11
    assert s.entries[-1]["ledger"] == s.previous["active"]["batch"]["ledger"]
    assert s.entries[-1]["disqualified"] == "protected_check" and "trial" not in s.entries[-1]
    assert s.proof["usage"] == s.module.TOTAL and s.state["carry"] == s.previous["carry"]
    s.state["hashes"].append("next")
    s.state["inherited"].append("next")
    assert len(s.proof["hashes"]) == len(s.proof["origins"]) == 23


@pytest.mark.parametrize("part", ["copy", "live", "identity", "receipt", "prior", "carry"])
def test_reject_tampering_without_partial_import(source, part, monkeypatch):
    """篡改 source 中的 part，核验失败不得部分推进新索引或生成重复账单。"""
    s, m = source, source.module
    if part in {"copy", "live"}:
        path = m.OLD / "screen-1.json"
        if part == "copy":
            path = m.ARCHIVE / path.relative_to(m.r.ROOT)
        path.write_text("{}", encoding="utf-8")
    else:
        def snapshot(plan, proof):
            """为 plan 和 proof 注入已解码但内部矛盾的原始索引，以独立测试第二层校验。"""
            assert plan == s.plan and proof == s.proof
            return s.previous

        monkeypatch.setattr(m, "_snapshot", snapshot)
        batch = s.previous["active"]["batch"]
        if part == "identity":
            batch["active"]["strategy"] = "baseline"
        elif part == "receipt":
            batch["ledger"][-1]["turn"] = 1
        elif part == "prior":
            batch["prior"]["charge"] -= 1
        else:
            s.previous["carry"] = []
    before = deepcopy((s.entries, s.state, s.proof))
    with pytest.raises(ValueError):
        m.extend(s.plan, s.entries, s.state, s.proof)
    assert before == (s.entries, s.state, s.proof)
