"""用临时题单核验漏标补位次序、上限、原件不可变和签发边界，不读取私有实测目录。"""

import importlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def batch(tmp_path, monkeypatch):
    """通过 monkeypatch 把所有材料、证据及签发路径指向 tmp_path，返回原清单及合成候补。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("roster", "reserves", "run", "study", "continuation", "journal", "analysis", "prepare",
             "invalid_evidence", "replacements", "service_meter")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        r = importlib.import_module("roster")
        monkeypatch.setattr(r, "ROOT", tmp_path)
        monkeypatch.setattr(r, "HOME", tmp_path / "private")
        monkeypatch.setattr(r, "ORDER", tmp_path / "output" / "selection.json")
        run = importlib.import_module("run")
        c = importlib.import_module("continuation")
        rep = importlib.import_module("replacements")
        r.put(tmp_path / "evals/versions/protocol.json", dict(revision="fixture"))
        keys = [f"django__django-{10000+i}" for i in range(36)]
        keys[15] = rep.FIRST_BAD
        plan = dict(dev=keys[:12], test=keys[12:], seed=r.SEED, project=r.PROJECT,
                    catalog={k: dict(split="dev" if i < 12 else "test", tier="medium") for i, k in enumerate(keys)})
        r.put(r.HOME / "registration.json", dict(sha=r.put(r.ORDER, plan)))
        monkeypatch.setattr(c, "SELECTION", run.fingerprint(plan))
        prior = r.HOME / "study-ac/journal.json"
        monkeypatch.setattr(rep, "INITIAL_INDEX", r.put(prior, dict(fixture=True)))
        pool = [f"django__django-{20000+i}" for i in range(5)]
        rows = {k: dict(version="1", difficulty="15 min - 1 hour", problem_statement=k) for k in pool}

        def reserves(original):
            """核对 original 是原版，返回不依赖任何实测成绩的固定候补队列。"""
            assert original == plan
            return rows, dict(medium=pool)

        def verify(selection, key, report_id):
            """仅为当前 selection 中 key 对应的预设 report_id 返回合成漏标凭据。"""
            r.require(key in selection["test"] and report_id == "invalid-" + key, "证据不符")
            return dict(report_sha256=rep.FIRST_REPORT, report_id=report_id)

        def add(key):
            """将给定 key 及其预设凭据提交给实际补位入口，返回公开变化。"""
            return rep.register(key, "invalid-" + key)

        monkeypatch.setattr(rep.reserves, "pool", reserves)
        monkeypatch.setattr(rep.invalid_evidence, "verify", verify)
        yield SimpleNamespace(r=r, run=run, rep=rep, plan=plan, pool=pool, rows=rows, add=add)
    finally:
        for name in names:
            sys.modules.pop(name, None)


def test_slot_and_cap(batch):
    """核对 batch 连续补位也只能取同档下一题，保持开发证据、留出分母、顺序和四道总上限。"""
    b = batch
    previous = b.rep.FIRST_BAD
    for number, new in enumerate(b.pool[:4], 1):
        change = b.add(previous)
        current = b.r.registry()
        assert change["added"] == new and change["position"] == 4 and change["removed"] == previous
        assert current["test"] == b.plan["test"][:3] + [new] + b.plan["test"][4:]
        assert current["dev"] == b.plan["dev"] and len(current["catalog"]) == 36
        assert len(current["replacements"]) == number and b.r.original() == b.plan
        previous = new
    with pytest.raises(ValueError, match="超限"):
        b.add(previous)
    with pytest.raises(ValueError, match="禁止重新采样"):
        b.run.permission(current, "new", "baseline", b.run.limits(100, 100, 100))


@pytest.mark.parametrize("reason", ["tier", "empty", "dev", "other", "evidence", "passed", "signed", "sealed"])
def test_no_fallback_on_wrong_inputs(batch, reason):
    """令 batch 在 reason 对应条件下拒绝越界补位，不能写入凭证或替代题。"""
    b = batch
    key = b.rep.FIRST_BAD
    if reason == "tier":
        b.rows[b.pool[0]]["difficulty"] = "<15 min fix"
    elif reason == "empty":
        b.pool.clear()
    elif reason == "dev":
        key = b.plan["dev"][0]
    elif reason == "other":
        key = b.plan["test"][2]
    elif reason == "passed":
        b.r.put(b.r.HOME / "checks" / (key + ".json"), dict(status="passed"))
    elif reason == "signed":
        b.r.put(b.run.ROOT / "approved-full.json", {})
    elif reason == "sealed":
        b.r.put(b.run.OUTPUT / "selection-ac.json", {})
    with pytest.raises(ValueError):
        if reason == "evidence":
            b.rep.register(key, "network-error")
        else:
            b.add(key)
    assert b.r.registry() == b.plan and not (b.r.HOME / "cases").exists()


@pytest.mark.parametrize("kind", ["ticket", "record", "suite", "number"])
def test_replay_requires_original_candidates(batch, kind):
    """篡改 batch 的 kind 指定材料后，下一次回放必须失败。"""
    b = batch
    change = b.add(b.rep.FIRST_BAD)
    first = b.r.HOME / "replacements/01.json"
    if kind == "ticket":
        data = b.r.read(first)
        data["change"]["added"] = b.pool[2]
        b.r.put(first, data, update=True)
    elif kind == "number":
        b.r.put(first.with_name("03.json"), b.r.read(first))
    else:
        b.r.put(b.r.HOME / "cases" / change["added"] / (kind + ".json"), {}, update=True)
    with pytest.raises(ValueError):
        b.r.registry()
