"""自进化实测的离线验收。只在临时目录使用脚本化仓库与 HTTP 回执，禁止连接真实模型及 Docker。"""

import asyncio
from copy import deepcopy
import importlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from agent_harness.evaluation import engine
from agent_harness.evaluation.budget import validate_billing_config
from agent_harness.evaluation.participant import Guard
from agent_harness.guidance import Strategy


@pytest.fixture
def workload(tmp_path: Path, monkeypatch):
    """在 tmp_path 重定向全部材料与输出，用 monkeypatch 隔离研究脚本的同名导入，返回 worker 模块。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("worker", "prepare", "roster", "analysis")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    worker = importlib.import_module("worker")
    r = worker.r
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "HOME", tmp_path / "study")
    monkeypatch.setattr(r, "RUNS", r.HOME / "r")
    monkeypatch.setattr(r, "ORDER", tmp_path / "selection.json")
    monkeypatch.setattr(r, "SWE", Path(sys.executable))
    yield worker
    for name in names:
        sys.modules.pop(name, None)


def sample(index: int) -> dict:
    """按 index 构造不同来源的合成 Django 题，返回包含私有测试与参考解的单题材料。"""
    key = "django__django-" + str(10000 + index * 10)
    return dict(instance_id=key, repo="django/django", version="3.2", difficulty="<15 min fix",
                base_commit=f"{index:040x}", problem_statement=f"修复公开缺陷 {index}",
                patch=f"+参考答案{index}", test_patch="diff --git a/tests/hidden.py b/tests/hidden.py\n",
                FAIL_TO_PASS=json.dumps([f"hidden-{index}"]), PASS_TO_PASS='["existing"]')


def register(r):
    """以脚本模块 r 的真实格式冻结 12+24 个合成实例，返回私有清单核验结果。"""
    rows = {row["instance_id"]: row for row in map(sample, range(36))}
    keys = list(rows)
    catalog = {key: r.freeze(rows, "offline", "dev" if i < 12 else "test", key) for i, key in enumerate(keys)}
    plan = dict(project=r.PROJECT, seed=r.SEED, dev=keys[:12], test=keys[12:], catalog=catalog)
    r.put(r.HOME / "registration.json", dict(sha=r.put(r.ORDER, plan)))
    return r.registry()


def test_selected_families_do_not_overlap(workload):
    """用 workload 验证基线、题面、参考增删行、目标用例和邻近编号均不能跨区复用。"""
    r = workload.r
    source = sample(0)
    blocked = {source["instance_id"]}
    rows = {source["instance_id"]: source}
    for i, field in enumerate(("base_commit", "problem_statement", "patch", "FAIL_TO_PASS"), start=1):
        row = sample(i)
        row[field] = source[field]
        rows[row["instance_id"]] = row
    rows["django__django-10001"] = sample(5)
    allowed = {row["instance_id"]: row for row in map(sample, range(6, 30))}
    rows.update(allowed)
    assert set(r.select(rows, set(rows), blocked, "test")) == set(allowed)
    with pytest.raises(ValueError, match="独立题量不足"):
        r.select(rows, set(rows) - {next(iter(allowed))}, blocked, "test")


def test_old_reservations_require_every_registered_case(workload, monkeypatch):
    """通过 workload 及 monkeypatch 模拟旧题索引，证明 48 道主试、额外 24 道预留及开发题均隔离。"""
    r = workload.r
    old = r.ROOT / "legacy.json"
    keys = [sample(index)["instance_id"] for index in range(75)]
    levels = ["short"] * 14 + ["medium"] * 21 + ["long"] * 13 + ["short"] * 27
    catalog = {key: dict(repo=r.PROJECT, split="test", tier=tier) for key, tier in zip(keys, levels)}
    monkeypatch.setattr(r, "OLD_INDEX", old)
    monkeypatch.setattr(r, "OLD_SHA", r.put(old, dict(catalog=catalog)))
    checks = r.ROOT / ".runtime/rsi-v1/checks-frozen"
    for key in keys[:48] + ["django__django-999"]:
        r.put(checks / (key + ".json"), dict(case=key, status="passed"))
    protected, pool = r.reserved()
    assert protected == set(keys[:72]) | {"django__django-999"}
    assert pool == set(keys[72:])
    r.put(checks / (keys[0] + ".json"), dict(case=keys[-1], status="passed"), update=True)
    with pytest.raises(ValueError, match="原登记"):
        r.reserved()


def test_material_and_selection_are_sealed(workload):
    """修改 workload 的题面或公开清单后会拒绝使用，且公开材料不含参考解或题面。"""
    r = workload.r
    plan = register(r)
    assert "参考答案" not in str(plan) and "修复公开缺陷" not in str(plan)
    key = plan["dev"][0]
    r.put(workload.prep.material(plan, key), {}, update=True)
    with pytest.raises(ValueError, match="材料摘要"):
        workload.prep.material(plan, key)
    r.put(r.ORDER, dict(plan, test=plan["dev"]), update=True)
    with pytest.raises(ValueError, match="指纹"):
        r.registry()


def test_inventory_never_pulls_silently(workload, monkeypatch):
    """在 workload 的假 Docker 边界记录调用，验证本地缺镜像不拉取、显式下载只限指定数量。"""
    prep = workload.prep
    plan = register(workload.r)
    images = set()

    def docker(argv, **kwargs):
        """记录 argv 中拉取操作，kwargs 为模拟超时等参数，返回可解析的本地镜像结果。"""
        if argv[:2] == ["docker", "pull"]:
            images.add(argv[-1])
            return subprocess.CompletedProcess(argv, 0)
        assert argv[:3] == ["docker", "image", "inspect"]
        if argv[-1] in images:
            return subprocess.CompletedProcess(argv, 0, stdout=b"sha256:" + b"1" * 64)
        return subprocess.CompletedProcess(argv, 1, stderr=b"No such image")

    async def passed(plan, key, image):
        """为 plan 的 key、image 返回占位预检凭据，不启动容器。"""
        assert key in plan["dev"]
        return dict(image=image)

    monkeypatch.setattr(prep.subprocess, "run", docker)
    monkeypatch.setattr(prep, "preflight", passed)
    # 不碰真实磁盘容量，直接返回合成 key 对应的已知镜像编号。
    monkeypatch.setattr(prep, "capacity", lambda: None)
    monkeypatch.setattr(prep, "decision", lambda key: dict(image=prep.image_id(key)))
    assert prep.prepare("all", False, 36)["missing"] == plan["dev"] + plan["test"]
    assert not images
    assert prep.prepare("dev", True, 1)["passed"] == plan["dev"][:1]
    assert prep.prepare("dev", True, 1)["passed"] == plan["dev"][:2]
    assert images == {prep.tag(key) for key in plan["dev"][:2]}


class OfflineRepository:
    """复用正式引擎、证书、执行器和评分解析，只替换 Docker 与官方容器的 I/O。"""

    public_self_test = False  # 该研究使用普通仓库检查。
    image = "sha256:" + "e" * 64  # 无法用于寻址生产镜像的模拟摘要。

    def __init__(self, record, directory, config, python):
        """接受 record 与证据 directory，config、python 保持正式接口但不启动外部进程。"""
        self.record = record  # 宿主用于模拟官方评分的材料。
        self.directory = directory  # 每份报告独享的归档目录。
        self.sessions = set()  # 模拟工作区生命周期，核对未关闭会话。

    async def prepare(self, expected=None, *, local_images_only=False):
        """核对 expected 预检环境及 local_images_only，返回稳定的模拟环境。"""
        assert local_images_only
        self.directory.mkdir(parents=True)
        (self.directory / "source.tar").write_bytes(b"archive")
        env = dict(image="swebench/sweb.eval.x86_64." + self.record["instance_id"].replace("__", "_1776_") + ":latest",
                   image_id=self.image, grader="swebench==4.1.0", network="none")
        assert not expected or expected == env
        return env

    async def grade(self, patch, evidence):
        """把空 patch 模拟为原题、非空模拟为通过，写入 evidence 中用于原件核验的测试明细。"""
        evidence.mkdir(parents=True)
        target = json.loads(self.record["FAIL_TO_PASS"])
        cases = dict(FAIL_TO_PASS=dict(success=target if patch else [], failure=[] if patch else target),
                     PASS_TO_PASS=dict(success=["existing"], failure=[]))
        official = dict(resolved=bool(patch), tests_status=cases)
        (evidence / "candidate.patch").write_text(patch, encoding="utf-8", newline="\n")
        (evidence / "test_output.txt").write_text("offline", encoding="utf-8")
        (evidence / "official.json").write_text(json.dumps(official), encoding="utf-8")
        return dict(status="passed" if patch else "failed", official=official)

    async def workspace(self, path):
        """仅在临时 path 创建新的空仓库副本。"""
        path.mkdir(parents=True)

    async def start_session(self, path):
        """为 path 登记独立会话。"""
        self.sessions.add(path)

    async def verify_workspace(self, path):
        """核对 path 已实际分配且不复用旧内容。"""
        assert path in self.sessions and not list(path.iterdir())

    async def close_session(self, path):
        """结束 path 会话，重复清理将触发异常。"""
        self.sessions.remove(path)

    async def patch(self, path, output):
        """把模拟的 path 补丁写到 output 并返回相同内容，验证送评字节绑定。"""
        assert path in self.sessions
        text = ("diff --git a/core.py b/core.py\nnew file mode 100644\n--- /dev/null\n"
                "+++ b/core.py\n@@ -0,0 +1 @@\n+implementation\n")
        output.write_text(text, encoding="utf-8", newline="\n")
        return text


@pytest.mark.parametrize("split,arm,interrupt", [("dev", "candidate", False), ("test", "A", False), ("dev", "A", True)])
def test_engine_binds_guard_and_withholds_holdout(workload, monkeypatch, split, arm, interrupt):
    """按 split、arm 互换开发与留出题，用 monkeypatch 模拟 workload 外部边界，interrupt 为真时中断首轮。"""
    r, prep = workload.r, workload.prep
    plan = register(r)
    key = plan[split][0]
    # 临时目录跳过主机容量检查，对给定 case 返回同一份离线镜像标识。
    monkeypatch.setattr(prep, "capacity", lambda: None)
    monkeypatch.setattr(prep, "image_id", lambda case: OfflineRepository.image)
    monkeypatch.setattr(engine, "RepositoryEnvironment", OfflineRepository)
    task = engine.run_task
    sent = []

    async def respond(request):
        """记录 request 并返回固定模型回执，验证所有发送都被账本预留且无私有答案。"""
        assert guard.records[-1]["status"] == "reserved"
        payload = json.loads(request.content)
        assert "参考答案" not in str(payload) and "hidden-" not in str(payload)
        sent.append(payload)
        if interrupt:
            raise asyncio.CancelledError
        message = dict(role="assistant", content="已完成")
        model = "qwen4-35b-a3b" if len(sent) == 1 else "qwen4"
        frame = dict(model=model, choices=[dict(index=0, delta=message, finish_reason="stop")],
                     usage=dict(prompt_tokens=20, completion_tokens=3, total_tokens=23,
                                prompt_tokens_details=dict(cached_tokens=4)))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

    async def offline(*args, **kwargs):
        """保留真实模型网关与落盘逻辑，给 args、kwargs 绑定完全离线的 HTTP 传输层。"""
        kwargs["transport"] = httpx.MockTransport(respond)
        return await task(*args, **kwargs)

    monkeypatch.setattr(engine, "run_task", offline)
    verified = prep.check(key)
    assert not sent and verified["certificate"] == prep.decision(key)["certificate"]
    slot = dict(run_id=str(uuid4()), strategy=arm, repeat=0, case_id=key)
    caps = SimpleNamespace(max_seconds=300, max_model_calls=3, max_known_tokens=2000,
                           max_cost_credits=1000 if split == "dev" else None, max_cost_cents=None)
    cfg = prep.config()
    tariff = validate_billing_config(cfg, credits=True) if caps.max_cost_credits else None
    # 本次仅核验内存账本，保存回调不额外写入用户的真实研究目录。
    guard = Guard(caps, dict(active=slot, ledger=[], seconds=0, reason=None), lambda: None, cfg, tariffs={arm: tariff})
    strategy = Strategy(trigger={"event": "start"}, steps=[{"action": "hint", "text": "先确认修改范围"}])
    args = dict(slot=slot, strategy=strategy if arm == "candidate" else None, config=cfg, secret="offline-only", budget=guard)
    with pytest.raises(ValueError, match="预检证书"):
        asyncio.run(workload.run(certificate="0" * 64, **args))
    assert not sent
    if interrupt:
        with pytest.raises(ValueError, match="unknown_usage"):
            asyncio.run(workload.run(certificate=verified["certificate"], **args))
        progress = r.read(r.HOME / "executions" / slot["run_id"] / "progress.json")
        assert progress["stop"] == "unknown_usage" and guard.records[0]["status"] == "unknown"
        with pytest.raises(ValueError, match="禁止重发"):
            asyncio.run(workload.run(certificate=verified["certificate"], **args))
        assert len(sent) == 1
        return
    result = asyncio.run(workload.run(certificate=verified["certificate"], **args))
    trial = result["trial"]
    assert trial["service"] == "ecnu-plus" and trial["model"] == "qwen4"
    assert trial["response_models"] == {"qwen4": 1, "qwen4-35b-a3b": 1}
    # 模拟解题模型只给口头答复，真实运行时会再提醒一次，最终未交付；官方补丁检查独立通过。
    assert trial["truth"] and trial["regression"] and not trial["delivery"] and not trial["verified"]
    assert trial["stop"] == "entry_unverified" and trial["calls"] == len(sent) == 2 and trial["tokens"] == 46
    assert trial["guidance_applied"] == (split == "dev")
    if split == "dev":
        assert result["record"]["family"] == key and result["record"]["signals"]["tokens"] == 46
        assert result["record"]["reason"] == "补丁正确但未交付"
        assert result["record"]["signals"]["verification"] == "unverified"
        assert "先确认修改范围" in str(sent) and trial["cost"] > 0
    else:
        assert result["record"] is None and trial["cost"] is None
    folder = prep.report_folder(result["report"])
    assert not (folder / "environments" / key / "source.tar").exists()
    assert r.digest(folder / "report.json") == result["report_sha256"]
    with pytest.raises(ValueError, match="禁止重发"):
        asyncio.run(workload.run(certificate=verified["certificate"], **args))
    assert len(sent) == 2
    if split == "dev":
        # 额外运行同题的纯短名对照，验证服务口径只存在于比较器副本，且重放原件不重复请求。
        analysis = importlib.import_module("analysis")
        replayed = workload.outcome(r.read(folder / "report.json"), slot, strategy, verified,
                                    prep.material(plan, key), split, guard.records)
        assert replayed == result and len(sent) == 2
        candidate = dict(result, phase="dev", slot=slot, ledger=guard.records)
        slot = dict(slot, run_id=str(uuid4()), strategy="baseline")
        # 同一离线账本接口，仅在内存保存回执。
        guard = Guard(caps, dict(active=slot, ledger=[], seconds=0, reason=None), lambda: None,
                      cfg, tariffs={"baseline": tariff})
        base = asyncio.run(workload.run(slot=slot, strategy=None, config=cfg, secret="offline-only",
                                        budget=guard, certificate=verified["certificate"]))
        assert base["trial"]["response_models"] == {"qwen4": 2}
        entries = [dict(base, phase="dev", slot=slot, ledger=guard.records), candidate]
        saved = deepcopy(entries)
        assert len(analysis.paired(entries, "baseline", "candidate")["pairs"]) == 1
        assert entries == saved
        for target, field, replacement in [
            (candidate, "report_sha256", "0" * 64),
            (candidate["trial"], "service", "wrong"),
            (candidate["trial"], "response_models", {"qwen4": 2}),
            (candidate["ledger"][0], "model", "other"),
            (candidate["ledger"][0], "arm", "baseline"),
        ]:
            with monkeypatch.context() as changed:
                changed.setitem(target, field, replacement)
                with pytest.raises(ValueError):
                    analysis.paired(entries, "baseline", "candidate")


def test_accounting_and_checks_fail_closed(workload):
    """验证 workload 拒绝未知费用、计量漂移与修改已有测试，同时允许新增独立复现脚本。"""
    row = dict(run_id="id", strategy="A", model_calls=1, http_attempts=1, usage_complete=True,
               known_tokens=42, response_model="qwen4")
    item = dict(slot="id", run_id="id", turn=1, purpose="execution", arm="A", status="settled", model="qwen4", tokens=42,
                unit="microcredits", charge=15)
    assert workload.receipts(row, [item])["cost"] == 15
    for diff in (dict(status="unknown"), dict(tokens=41), dict(charge=None), dict(arm="B"),
                 dict(slot="other"), dict(run_id="other"), dict(model="qwen4-35b-a3b"), dict(purpose="summary"),
                 dict(error="model_interrupted"), dict(purpose="evolution"), dict(turn=2)):
        with pytest.raises(ValueError):
            workload.receipts(row, [dict(item, **diff)])
    header = "diff --git a/tests/hidden.py b/tests/hidden.py\n"
    assert workload.changed_check(header + "index 99..ff\n", "")
    assert workload.changed_check(header + "new file mode 100644\n", header)
    assert not workload.changed_check(header + "new file mode 100644\n", "")


def test_last_execution_and_summary_are_distinct(workload):
    """核对 workload 最终模型只认末次执行回执，摘要照常计费，其他模型即使前后一致也必须拒绝。"""
    row = dict(run_id="id", strategy="A", model_calls=3, http_attempts=3, usage_complete=True,
               known_tokens=12, response_model="qwen4", execution_calls=2)
    item = dict(slot="id", run_id="id", turn=1, purpose="execution", arm="A", status="settled",
                model="qwen4-35b-a3b", tokens=4, unit="microcredits", charge=7)
    ledger = [item, dict(item, turn=2, model="qwen4"), dict(item, turn=3, purpose="summary")]
    original = deepcopy(ledger)
    costs = workload.receipts(row, ledger)
    assert costs["model"] == "qwen4" and costs["response_models"] == {"qwen4": 1, "qwen4-35b-a3b": 2}
    assert costs["cost"] == 21 and costs["tokens"] == 12 and ledger == original
    with pytest.raises(ValueError):
        workload.receipts(dict(row, response_model="qwen4-35b-a3b"), ledger)
    with pytest.raises(ValueError):
        workload.receipts(row, [*ledger[:2], dict(ledger[2], turn=2)])
    for model in ("qwen4-35b", "QWEN4", "qwen4 ", "qwen3.8-flash", "ecnu-plus", "", None):
        with pytest.raises(ValueError):
            workload.receipts(row, [*ledger[:2], dict(ledger[2], model=model)])
        with pytest.raises(ValueError):
            workload.receipts(dict(row, response_model=model), [dict(rec, model=model) for rec in ledger])


def test_offline_pairing_never_aliases_service(workload):
    """即使合成回执名恰好在允许名单中，缺少 workload 正式报告时仍使用通用的严格同名检查。"""
    analysis = importlib.import_module("analysis")
    entries = []
    for arm, model in (("A", "qwen4"), ("C", "qwen4-35b-a3b")):
        slot = dict(case_id="demo-blind-1", run_id=str(uuid4()), strategy=arm, repeat=0)
        trial = dict(slot, valid=True, truth=False, delivery=False, regression=True, guidance_applied=False,
                     calls=1, tokens=1, cost=None, changed_check=False)
        rec = dict(slot=slot["run_id"], run_id=slot["run_id"], arm=arm, purpose="execution", turn=1,
                   status="settled", model=model, tokens=1, unit=None)
        entries.append(dict(phase="test", trial=trial, slot=slot, ledger=[rec]))
    with pytest.raises(ValueError, match="模型回执不同"):
        analysis.paired(entries, "A", "C")
    entries[1]["ledger"][0]["model"] = "qwen4"
    assert len(analysis.paired(entries, "A", "C")["pairs"]) == 1
    with pytest.raises(ValueError, match="仅允许"):
        analysis.paired(entries, "A", "B")
    for entry in entries:
        entry["trial"].update(service="ecnu-plus", response_models={"qwen4": 1})
    with pytest.raises(ValueError, match="真实服务"):
        analysis.paired(entries, "A", "C")
