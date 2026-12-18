"""新研究只使用虚构题和模型回执。核对授权、试次恢复、预算、匿名输入与配对统计。"""

import asyncio
from collections import Counter
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def suite(tmp_path, monkeypatch):
    """把审批、账本和模拟公告全部放在 tmp_path，通过 monkeypatch 临时导入独立协议脚本。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("run", "offline", "study", "journal", "worker", "roster", "prepare", "analysis",
             "service_meter", "continuation")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    modules = {name: importlib.import_module(name) for name in names}
    run, offline = modules["run"], modules["offline"]
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "OUTPUT", tmp_path / "public")
    monkeypatch.setattr(run.publication, "PUBLIC", tmp_path / "public.json")
    monkeypatch.delenv("CHATECNU_API_KEY", raising=False)
    plan = offline.fixture()
    code = run.fingerprint(plan)
    cfg = run.prepare.config()
    caps = run.limits(1000, 100000, 300)
    updates = []

    def progress(*args):
        """只记录回调参数 args，确认进度不携带中间成绩。"""
        updates.append(args)

    def opened(**kwargs):
        """返回共享持久目录的驱动，可通过 kwargs 替换用量上限和合成适配器。"""
        params = dict(root=tmp_path, plan=plan, protocol=code, config=cfg, caps=caps,
                      execute=offline.synthetic, complete=offline.proposal, publish=progress)
        return run.Journal(**{**params, **kwargs})

    yield SimpleNamespace(**modules, plan=plan, code=code, cfg=cfg, caps=caps, opened=opened, updates=updates)
    for name in names:
        sys.modules.pop(name, None)


def test_complete_and_replay(suite):
    """验证同一预算、输入匿名、C 的两代保留及第三代去重、冻结后的留出顺序和幂等重放。"""
    s = suite
    seen = []

    async def collect(messages):
        """保存实际 messages，返回合成提议。"""
        seen.append(messages)
        return await s.offline.proposal(messages)

    first = s.opened()
    asyncio.run(s.study.run_study(first, baseline_only=True))
    assert first.done() == 12 and not (first.root / "winners.json").exists()
    j = s.opened(complete=collect)
    result = asyncio.run(s.study.run_study(j, baseline_only=False))
    assert len(seen) == 3 and j.done() == 108 and len(j.entries) == len(s.updates) == 111
    assert all(len(args) == 3 and args[2] is None for args in s.updates)
    assert "demo-" not in str(seen) and not any(e["slot"]["run_id"] in str(seen) for e in j.entries)
    assert all("pattern" in messages[1]["content"] for messages in seen)
    assert [e["arm"] for e in j.entries if e["phase"] == "generate"] == ["C"] * 3
    dev = [e for e in j.entries if e["phase"] == "dev"]
    assert {e["arm"] for e in dev} == {"C"}
    assert Counter(e["slot"]["strategy"] for e in dev) == {"baseline": 24, "candidate": 24}
    frozen = json.loads((j.root / "winners.json").read_bytes())
    assert set(frozen["branches"]) == {"C"} and frozen["branches"]["C"]["best"] == 2
    assert frozen["signatures"] == {"A": None, "C": result["groups"][1]["policy"]}
    final = j.entries[-48:]
    assert all(e["phase"] == "test" and e["record"] is None for e in final)
    assert [e["slot"]["case_id"] for e in final] == [key for key in s.plan["test"] for _ in range(2)]
    assert [e["arm"] for e in final] == list("ACCA") * 12
    assert [g["id"] for g in result["groups"]] == ["A", "C"]
    assert [g["delivered"] for g in result["groups"]] == [6, 12]
    assert [g["development_calls"] for g in result["groups"]] == [24, 99]
    assert [row["name"] for row in result["contrasts"]] == ["C-A"]
    assert result["contrasts"][0]["delta"] == 25 and result["contrasts"][0]["wins"] == 6
    assert all(set(case) == {"id", "A", "C"} for case in result["cases"])
    assert all(g["cost"] is None for g in result["groups"])
    assert asyncio.run(s.study.run_study(s.opened(), baseline_only=False)) == result
    assert len(s.updates) == 111
    with pytest.raises(ValueError, match="回流"):
        s.study.history(final)
    with pytest.raises(ValueError, match="缺失"):
        s.analysis.summarize(j.entries[:-1], j.plan["test"], {}, [], [])
    with pytest.raises(ValueError, match="实验组"):
        altered = [dict(j.entries[0], arm="B"), *j.entries[1:]]
        s.analysis.summarize(altered, j.plan["test"], frozen["signatures"], [], [])


@pytest.mark.parametrize("side, first_count", [("baseline", 9), ("candidate", 10)])
def test_protected_round_replay(suite, monkeypatch, side, first_count):
    """用 side 指定第五题违规方。first_count 包含违规执行，整代作废但全额入账，后两代才能定版。"""
    s = suite
    actual = []
    prompts = []

    def verified(entry):
        """核验合成 entry 只属于预期的开发题，不把合成证据交给正式验证入口。"""
        assert entry["slot"]["case_id"] == s.plan["dev"][4] and entry["slot"]["strategy"] == side
        assert entry["patch_sha256"] == "evidence" and len(entry["ledger"]) == 2

    async def execute(**kwargs):
        """按 kwargs 发起合成执行，仅首代第五题的指定一侧产生保护路径回执。"""
        result = await s.offline.synthetic(**kwargs)
        slot = kwargs["slot"]
        actual.append(slot)
        if len(prompts) == 1 and slot["case_id"] == s.plan["dev"][4] and slot["strategy"] == side:
            return dict(record=None, disqualified="protected_check", patch_sha256="evidence", guidance_applied=False)
        return result

    async def propose(messages):
        """检查 messages 不包含违规题标识、成绩和补丁内容，代次和触发回放仍按原口径。"""
        prompts.append(json.loads(messages[-1]["content"]))
        return await s.offline.proposal(messages)

    monkeypatch.setattr(s.worker, "verify_disqualification", verified)
    j = s.opened(execute=execute, complete=propose)
    result = asyncio.run(s.study.run_study(j, baseline_only=False))
    assert [p["generation"] for p in prompts] == [1, 2, 3] and "development_rules" not in prompts[0]
    assert "只能新建" in prompts[1]["development_rules"]["reproduction"]
    assert "整代淘汰" in prompts[1]["feedback"][0]["reason"] and prompts[1]["feedback"][0]["results"] is None
    assert prompts[0]["source"] == prompts[1]["source"] and prompts[1]["parent"] is None
    assert "demo-dev-" not in str(prompts) and "evidence" not in str(prompts)
    assert len(actual) == 12 + first_count + 24 + 48 and len(result["cases"]) == 24
    assert result["groups"][1]["development_calls"] == (first_count + 24) * 2 + 3
    assert s.journal.disqualified_rounds(j.entries) == [dict(number=1, arm=side, trials=first_count, microcredits=0)]
    row = j.entries[12 + first_count]
    with pytest.raises(ValueError, match="淘汰"):
        s.analysis.paired([row], "baseline", "candidate")
    with pytest.raises(ValueError, match="淘汰"):
        s.study.history([row])
    decision = json.loads((j.root / "development-1.json").read_bytes())
    assert decision["stale"] == decision["best"] == 0 and "feedback" not in decision
    frozen = json.loads((j.root / "winners.json").read_bytes())["branches"]["C"]
    assert frozen["best"] == 2 and frozen["rounds"][0]["status"] == "discarded"
    # 重放不得在第一代提前停止的位置重新发单，也不能扣除先前的实际开销。
    again = s.opened(execute=execute, complete=propose)
    assert asyncio.run(s.study.run_study(again, baseline_only=False)) == result
    assert len(prompts) == 3 and len(actual) == j.done()


def test_invalid_round_boundary(suite):
    """只允许隔离明确的开发保护事件，拒绝基线、留出，或同时带有正常成绩的伪造回执。"""
    entry = dict(phase="dev", arm="C", disqualified="protected_check", record=None, slot=dict(strategy="candidate"))
    for phase in ("baseline", "test"):
        with pytest.raises(ValueError, match="开发试次"):
            suite.journal.verify_rejection(dict(entry, phase=phase), phase)
    for bad in (dict(entry, trial={}), dict(entry, record={}), dict(entry, disqualified="invalid")):
        with pytest.raises(ValueError, match="开发试次"):
            suite.journal.verify_rejection(bad, "dev")


def test_full_three_generation_limit(suite):
    """用 suite 的合成响应给第三代新指纹，确保三代均试验时最多 132 次任务和 3 次提议。"""
    async def distinct(messages):
        """按 messages 的代数构造互不重复的候选，保留可触发条件与回执。"""
        response = await suite.offline.proposal(messages)
        candidate = json.loads(response.message["content"])
        candidate["strategy"]["steps"][0]["text"] += str(json.loads(messages[1]["content"])["generation"])
        response.message["content"] = json.dumps(candidate, ensure_ascii=False)
        return response

    journal = suite.opened(complete=distinct)
    asyncio.run(suite.study.run_study(journal, baseline_only=False))
    assert journal.done() == 132
    assert Counter(e["phase"] for e in journal.entries) == {"baseline": 12, "generate": 3, "dev": 72, "test": 48}


def test_removed_arm_never_consumes_budget(suite):
    """用 suite 的合成驱动验证已删除的实验组既不能提议也不能参加开发，不产生预留或费用。"""
    journal = suite.opened()
    with pytest.raises(ValueError, match="实验组"):
        asyncio.run(journal.propose("B", 1, {}))
    with pytest.raises(ValueError, match="实验组"):
        asyncio.run(journal.trial("dev", "B", 1, journal.plan["dev"][0], "baseline", None))
    assert not journal.entries and not journal.index.exists() and not suite.updates


def test_isolated_export(suite, tmp_path):
    """合成演练只导出到 tmp_path 内的隔离子目录，不产生正式公告。"""
    folder = tmp_path / "demo"
    report = asyncio.run(suite.offline.simulate(folder))
    assert report["simulated"] and report["max_trials"] == 132 and report["done"] == 108
    assert not suite.run.publication.PUBLIC.exists()
    assert all((folder / ("report." + fmt)).stat().st_size for fmt in ("json", "md", "csv"))


def test_missing_evidence(suite):
    """全部为通过样本时不可继续消耗提议和终测额度。"""
    async def success(**params):
        """按 params 创建合成记录并统一改成有效成功样本。"""
        row = await suite.offline.synthetic(**params)
        row["record"]["reason"] = ""
        row["trial"].update(truth=True, delivery=True)
        return row

    j = suite.opened(execute=success)
    with pytest.raises(ValueError, match="共性失败"):
        asyncio.run(suite.study.run_study(j, baseline_only=False))
    assert j.done() == 12


def test_no_selection_blocks_holdout(suite):
    """三代格式均失败时每代仅纠错一次，不消耗未提升计数，也不允许同策略留出对照。"""
    async def invalid(messages):
        """对 messages 返回合法回执和不属于许可格式的提议。"""
        response = await suite.offline.proposal(messages)
        response.message["content"] = "{}"
        return response

    j = suite.opened(complete=invalid)
    result = asyncio.run(suite.study.run_study(j, baseline_only=False))
    assert result is None and j.done() == 12 and len(j.entries) == 15
    frozen = json.loads((j.root / "winners.json").read_bytes())
    assert frozen["branches"]["C"]["stale"] == 0 and frozen["signatures"]["C"] is None
    for entry in j.entries[12:]:
        assert entry["phase"] == "generate" and [r["turn"] for r in entry["ledger"]] == [1, 2]
        assert [d["code"] for d in entry["diagnostics"]] == ["invalid_schema"] * 2
    with pytest.raises(ValueError, match="定版"):
        asyncio.run(j.trial("test", "A", 0, suite.plan["test"][0], "A", None))
    assert asyncio.run(suite.study.run_study(suite.opened(), baseline_only=False)) is None


def test_correction_billed_once_and_replay(suite):
    """首次响应含未知键时，纠错只接收匿名字段路径。重放使用已落盘的两次独立回执。"""
    seen = []

    async def repair(messages):
        """根据 messages 的纠错标记返回满足契约的响应，首次故意返回不允许的字段。"""
        seen.append(json.loads(messages[-1]["content"]))
        response = await suite.offline.proposal(messages)
        if len(seen) == 1:
            response.message["content"] = '{"private-name":"secret-output"}'
        return response

    j = suite.opened(complete=repair)
    result = asyncio.run(suite.study.run_study(j, baseline_only=False))
    assert len(seen) == 4 and "correction" not in seen[0] and seen[1]["correction"]["code"] == "invalid_schema"
    assert "private-name" not in str(seen) and "secret-output" not in str(seen)
    assert [d["code"] for d in j.entries[12]["diagnostics"]] == ["invalid_schema", "ok"]
    assert result["groups"][1]["development_calls"] == 100
    assert asyncio.run(suite.study.run_study(suite.opened(complete=repair), baseline_only=False)) == result
    assert len(seen) == 4


def test_prior_is_charged_exactly_once(suite):
    """保留前次提议费用，首题补评只有与已结算记录完全相同时才能去重。"""
    first = dict(phase="test", slot={"run_id": "A"}, seconds=8, ledger=[dict(charge=456)])
    prior = dict(phase="generate", slot={"run_id": "C"}, ledger=[dict(charge=12)])
    state = dict(carry=[prior, first])
    recovered = dict(first, recovery_sha256="digest")
    assert suite.journal.billable(state, []) == [prior, first]
    assert suite.journal.billable(state, [recovered]) == [recovered, prior]
    with pytest.raises(ValueError, match="补评账单"):
        suite.journal.billable(state, [dict(recovered, seconds=1)])
    with pytest.raises(ValueError, match="补评账单"):
        suite.journal.billable(state, [first])


def test_resume_with_old_first_trial(suite, monkeypatch):
    """模拟首次 A 中断，核对补评不执行模型、保留旧身份和费用、移除敏感性题号不影响主分母。"""
    s = suite
    original = s.opened()
    asyncio.run(s.study.run_study(original, baseline_only=True))
    old = original.entries[0]
    first = dict(slot=dict(old["slot"], case_id=s.plan["test"][0], run_id="old-first"),
                 ledger=[dict(row, slot="old-first", run_id="old-first") for row in old["ledger"]],
                 identity="old-id", phase="test", arm="A", seconds=2)
    prior = [dict(slot=dict(run_id=f"old-{i}"), phase="generate", arm="C", ledger=[old["ledger"][0]], seconds=1)
             for i in (1, 2)]
    charges = prior + [first]
    original.state["carry"] = charges
    s.journal.persist(original.index, original.state)
    from structured_origin import APPROVAL

    s.study.seal(original.root, "continuation", dict(origin=dict(approval=APPROVAL), carry=s.run.fingerprint(charges)))
    calls = []

    async def recovery(code):
        """核对 code 冻结后复用合成首题，交付记为失败。"""
        assert code == s.code and (original.root / "winners.json").is_file()
        calls.append(code)
        return dict(record=None, trial={**old["trial"], **first["slot"], "delivery": False}, recovery_sha256="demo")

    def verify(entry):
        """只接受按原身份恢复的 entry，合成记录没有真实服务名。"""
        assert entry["identity"] == "old-id" and entry["slot"] == first["slot"]

    async def execute(**kwargs):
        """检查新执行 kwargs 不包含旧 A，且开发前已纳入全部历史费用。"""
        slot = kwargs["slot"]
        assert (slot["case_id"], slot["strategy"]) != (s.plan["test"][0], "A")
        assert kwargs["budget"].batch["prior"]["calls"] >= 29
        return await s.offline.synthetic(**kwargs)

    monkeypatch.setitem(sys.modules, "recover_trial", SimpleNamespace(recover=recovery, verify=verify))
    j = s.opened(execute=execute)
    assert s.journal.usage(j.root, j.state)["calls"] == 28
    result = asyncio.run(s.study.run_study(j, baseline_only=False))
    assert result["recovered_first_a"] and len(result["cases"]) == 24
    assert result["groups"][1]["development_calls"] == 101 and s.journal.usage(j.root, j.state)["calls"] == 221
    assert asyncio.run(s.study.run_study(s.opened(), baseline_only=False)) == result
    assert calls == [s.code]


def test_pause_and_total_limit(suite, tmp_path):
    """人工暂停与两阶段累计阈值均在下一项之前停止，精确重放上一项不会新建回执。"""
    j = suite.opened()
    first = j.plan["dev"][0]
    asyncio.run(j.trial("baseline", "A", 0, first, "A", None))
    (tmp_path / "pause").touch()
    with pytest.raises(suite.journal.Paused):
        asyncio.run(suite.study.run_study(suite.opened(), baseline_only=True))
    (tmp_path / "pause").rename(tmp_path / "ack")
    for limits in [(2, 1000, 100), (100, 32, 100)]:
        with pytest.raises(ValueError, match="累计研究预算"):
            asyncio.run(suite.study.run_study(suite.opened(caps=suite.run.limits(*limits)), baseline_only=True))
    assert len(suite.updates) == 1
    with pytest.raises(ValueError, match="分区"):
        asyncio.run(j.trial("test", "A", 0, j.plan["test"][0], "A", None))
    with pytest.raises(ValueError, match="历史试次"):
        asyncio.run(suite.opened().trial("baseline", "A", 0, j.plan["dev"][1], "A", None))
    j.path(0).write_text('{"digest":"bad","value":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        suite.opened()


@pytest.mark.parametrize("kind", ["missing", "wrong", "invalid"])
def test_uncertain_receipt_blocks_retry(suite, kind):
    """缺失用量、错误归属或无效评分均须保留首个试次，kind 指明异常方式。"""
    async def broken(**params):
        """模拟 params 试次出现回执与评分异常，不再继续执行。"""
        if kind == "missing":
            guard = params["budget"]
            guard.authorize(params["slot"]["run_id"], 1, "execution")
            guard.settle(params["slot"]["run_id"], 1, None, "offline")
            raise RuntimeError("missing")
        data = await suite.offline.synthetic(**params)
        data["trial"].update({"tokens": 99} if kind == "wrong" else {"valid": False})
        return data

    j = suite.opened(execute=broken)
    with pytest.raises((RuntimeError, ValueError)):
        asyncio.run(suite.study.run_study(j, baseline_only=True))
    assert suite.journal.checked(j.index)["active"]["batch"]["ledger"]
    with pytest.raises(ValueError, match="禁止重发"):
        suite.opened()


def test_phase_approval(suite, monkeypatch):
    """模拟双向证书审批，锁定计费单位、基线、题集和阶段总额；错误确认在读取密钥前停止。"""
    s = suite
    run = s.run
    with pytest.raises(ValueError, match="基线"):
        run.permission(s.plan, s.code, "full", s.caps)

    def receipt(key):
        """返回与开发或留出题 key 一一对应的合成证书摘要。"""
        return dict(certificate=run.fingerprint(key), image=key)

    monkeypatch.setattr(run.prepare, "decision", receipt)
    monkeypatch.setattr(run.prepare, "image_id", str)
    first = run.permission(s.plan, s.code, "baseline", s.caps)
    assert len(first["certificates"]) == 12
    with pytest.raises(ValueError, match="确认摘要"):
        asyncio.run(run.execute(s.plan, s.cfg, first, s.caps, "wrong", False))
    s.study.seal(run.ROOT, "approved-baseline", first)
    with pytest.raises(ValueError, match="已冻结"):
        run.permission(s.plan, s.code, "baseline", run.limits(1010, 100000, 300))
    asyncio.run(s.study.run_study(s.opened(), baseline_only=True))
    with pytest.raises(ValueError, match="基线已封存"):
        run.permission(s.plan, s.code, "baseline", s.caps)
    with pytest.raises(ValueError, match="计费口径"):
        run.permission(s.plan, s.code, "full", run.limits(1100, 100000, 300, 200))
    full = run.permission(s.plan, s.code, "full", s.caps)
    assert len(full["certificates"]) == 36 and run.fingerprint(first) != run.fingerprint(full)


def test_no_incomplete_totals(suite):
    """拒绝空样本、未决账本和混合计费；按同题不一致数验证精确双侧检验。"""
    with pytest.raises(ValueError):
        suite.analysis.contrast([])
    pairs = [dict(C=True, A=False)] * 6
    assert suite.analysis.contrast(pairs)["p"] == 0.03125
    with pytest.raises(ValueError):
        suite.analysis.costs([dict(status="reserved")])
    with pytest.raises(ValueError):
        suite.analysis.costs([dict(status="settled", unit=k) for k in ("microcredits", None)])


def test_empty_attempt_rebuild_only_same_input(suite):
    """本机首次预留前失败可重试完全一致的槽位；更换任务不得沿用空账本。"""
    async def no_image(**params):
        """收到 params 后、任何请求预留前发现本地镜像错误。"""
        raise ValueError("镜像缺失")

    j = suite.opened(execute=no_image)
    with pytest.raises(ValueError, match="缺失"):
        asyncio.run(suite.study.run_study(j, baseline_only=True))
    with pytest.raises(ValueError, match="核对"):
        asyncio.run(suite.opened().trial("baseline", "A", 0, j.plan["dev"][1], "A", None))
    fresh = suite.opened()
    asyncio.run(suite.study.run_study(fresh, baseline_only=True))
    assert fresh.done() == 12
    usage = suite.journal.usage(fresh.root, fresh.state)
    assert usage["calls"] == 24 and usage["tokens"] == 384 and not usage["unresolved"]


def test_model_mismatch_stops_first_pair(suite):
    """一题的候选和父策略响应模型不同，第一对完成后就中断，不运行其余开发题。"""
    async def changed(**params):
        """给 params 指定的候选试次返回与基线不同的模型回执。"""
        data = await suite.offline.synthetic(**params)
        if params["slot"]["strategy"] == "candidate":
            for row in params["budget"].records:
                row["model"] = "different"
        return data

    j = suite.opened(execute=changed)
    with pytest.raises(ValueError, match="模型回执不同"):
        asyncio.run(suite.study.run_study(j, baseline_only=False))
    assert j.done() == 14 and not (j.root / "winners.json").exists()


def test_closed_loop_driver(suite, monkeypatch):
    """通过真实的两阶段控制入口跑合成适配器，验证两次审批、脱敏公告及导出。"""
    from agent_harness.providers import factory
    from contextlib import asynccontextmanager

    s, run = suite, suite.run

    def bound(key):
        """以 key 绑定本机镜像和证书替身。"""
        return dict(image=key, certificate=run.fingerprint(key))

    async def stub(slot, strategy, budget, config, secret, certificate):
        """核对 slot 的 config、secret 和 certificate，再用 strategy、budget 执行合成试次。"""
        assert secret == "offline" and certificate == run.fingerprint(slot["case_id"]) and config is s.cfg
        return await s.offline.synthetic(slot=slot, strategy=strategy, budget=budget)

    async def response(messages, tools):
        """断言没有向模型开放 tools，再按 messages 构造离线回复。"""
        assert not tools
        return await s.offline.proposal(messages)

    @asynccontextmanager
    async def provider(config, secret):
        """替代模型连接，检查 config 与 secret 是临时驱动的合成配置。"""
        assert config is s.cfg and secret == "offline"
        yield SimpleNamespace(complete=response)

    monkeypatch.setattr(run.prepare, "capacity", _capacity)
    monkeypatch.setattr(run.prepare, "decision", bound)
    monkeypatch.setattr(run.prepare, "image_id", str)
    monkeypatch.setattr(s.worker, "run", stub)
    monkeypatch.setattr(factory, "create_model_client", provider)
    monkeypatch.setenv("CHATECNU_API_KEY", "offline")
    for stage in ("baseline", "full"):
        proof = run.permission(s.plan, s.code, stage, s.caps)
        asyncio.run(run.execute(s.plan, s.cfg, proof, s.caps, run.fingerprint(proof), False))
        report = run.publication.read_public()
        if stage == "baseline":
            assert report["status"] == "paused" and report["done"] == 12 and not report["cases"]
        else:
            assert report["status"] == "completed" and report["done"] == 108
            assert json.loads((run.OUTPUT / "report.json").read_bytes()) == report
            assert not any(word in str(report) for word in ("run_id", "baseline.json", "demo-dev-"))


def _capacity():
    """替代脚本的磁盘余量检查，临时测试不运行容器。"""
