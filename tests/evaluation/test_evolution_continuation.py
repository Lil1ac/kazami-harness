"""只用临时账本验证多次签发的 A 组基线能原样接续，不接触真实模型、题面或原始目录。"""

import asyncio
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def resumed(tmp_path, monkeypatch):
    """在 tmp_path 仿造先停两题、再完成十题的基线，monkeypatch 隔离证书与独立评分。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("run", "journal", "continuation", "offline", "study", "prepare", "service_meter", "roster", "analysis")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delenv("CHATECNU_API_KEY", raising=False)
    try:
        modules = {name: importlib.import_module(name) for name in names}
        run, c, journal = (modules[k] for k in ("run", "continuation", "journal"))
        sim = modules["offline"]
        plan, cfg = sim.fixture(), run.prepare.config()
        caps = run.limits(1000, 100000, 600)
        old, root = tmp_path / "source", tmp_path / "ac"
        old.mkdir()
        root.mkdir()
        before, middle, after = ("1" * 64, "2" * 64, "3" * 64)
        monkeypatch.setattr(c, "SOURCE", old)
        monkeypatch.setattr(c, "SELECTION", run.fingerprint(plan))
        monkeypatch.setattr(run, "ROOT", root)

        def progress(*args):
            """忽略合成进度 args，防止写入公开目录。"""

        def opened(path, code, execute):
            """按 path、code 和合成执行器 execute 打开账本，不提供模型提议。"""
            return journal.Journal(path, plan, code, cfg, caps, execute, None, progress)

        first = opened(old, before, sim.synthetic)
        for key in plan["dev"][:2]:
            asyncio.run(first.trial("baseline", "A", 0, key, "A", None))
        first.state.update(protocol=middle, inherited=[before, before])
        journal.persist(first.index, first.state)
        asyncio.run(modules["study"].run_study(opened(old, middle, sim.synthetic), baseline_only=True))
        # 冻结的来源索引保留当时的两题接续凭证，新研究只消费其只读证据。
        state = journal.checked(first.index)
        state["inherited"] = dict(protocol=before, count=2)
        journal.persist(first.index, state)
        certs = {k: k for k in plan["dev"]}
        c.r.put(old / "approved-baseline.json", dict(caps=vars(caps), certificates=certs,
                                                     protocol=middle, stage="baseline"))
        c.r.put(old / "continuation.json", dict(source=before))
        monkeypatch.setattr(c, "SEALED", {k: c.r.digest(old / k) for k in c.SEALED})

        def verify(selection, key, origin, entry, cert):
            """核对 selection 下题号 key 的 origin、entry 和合成 cert，杜绝错用全新运行号。"""
            assert selection == plan and key == cert == entry["slot"]["case_id"]
            assert entry["identity"] == run.fingerprint([origin, "baseline", "A", 0, key, "A", None])

        def bound(key):
            """返回 key 的虚构证书与镜像标识，不启动 Docker。"""
            return dict(image=key, certificate=key)

        monkeypatch.setattr(c, "verify_trial", verify)
        monkeypatch.setattr(run.prepare, "decision", bound)
        monkeypatch.setattr(run.prepare, "image_id", str)
        yield SimpleNamespace(**modules, plan=plan, code=after, root=root, old=old, opened=opened,
                              caps=caps, built=c.build(plan, after))
    finally:
        for name in names:
            sys.modules.pop(name, None)


def test_import_keeps_prior_usage_and_never_issues_a_call(resumed):
    """验证 resumed 的基线在空目录也禁止重采，导入后重放不要求模型且无新授权。"""
    s = resumed
    with pytest.raises(ValueError, match="禁止重新采样"):
        s.run.permission(s.plan, s.code, "baseline", s.caps)
    s.continuation.install(s.root, s.built)
    with pytest.raises(ValueError, match="禁止覆盖"):
        s.continuation.install(s.root, s.built)
    book = s.opened(s.root, s.code, None)
    assert book.sources == ["1" * 64] * 2 + ["2" * 64] * 10
    asyncio.run(s.study.run_study(book, baseline_only=True))
    assert book.cursor == book.done() == 12
    assert s.journal.usage(s.root, book.state) == s.built[-1]["usage"]
    assert s.run.permission(s.plan, s.code, "full", s.caps)["continuation"]
    assert not list(s.root.glob("approved-*.json")) and not (s.root / "winners.json").exists()
    assert all(s.run.r.digest(s.old / k) == v for k, v in s.continuation.SEALED.items())


@pytest.mark.parametrize("part", ["source", "origin", "result", "evidence"])
def test_changed_evidence_stops_before_approval(resumed, part):
    """即使篡改后重算本地摘要，resumed 仍须凭原始封存拒绝 part 对应的变更。"""
    s = resumed
    s.continuation.install(s.root, s.built)
    if part == "source":
        (s.old / "approved-baseline.json").write_text("{}", encoding="utf-8")
    elif part == "evidence":
        s.run.r.put(s.root / "baseline.json", dict(s.built[2], evidence="0" * 64), update=True)
    else:
        path = s.root / "journal.json"
        state = s.journal.checked(path)
        if part == "origin":
            state["inherited"][1] = s.code
        else:
            entry = s.root / "entries/0002.json"
            changed = dict(s.journal.checked(entry), seconds=0)
            s.journal.persist(entry, changed)
            state["hashes"][2] = s.run.fingerprint(changed)
        s.journal.persist(path, state)
    with pytest.raises(ValueError):
        s.run.permission(s.plan, s.code, "full", s.caps)
    assert not (s.root / "approved-full.json").exists()
