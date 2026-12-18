"""工单回放的闭环测试，只在临时仓库运行，禁止使用外部服务。"""

import asyncio
import sys

import httpx
import pytest

from agent_harness.evaluation.examples import experiment, fixtures
from agent_harness.evaluation.exports import export
from agent_harness.evaluation.library import get, put, register, unpack, content
from agent_harness.evaluation.protocol import Arm, Protocol, Judgment, Annotation
from agent_harness.evaluation.service import Lab
from agent_harness.evaluation.study import allocate, results, submit, annotate
from agent_harness.evaluation.participant import Guard
from agent_harness.runtime.runner import AgentStopped
from agent_harness.work.tasks import WorkStore, TaskError
from tests.helpers.permissions import trusted_config
from tests.web.test_issue_api import issue_app, git, submit_run, issue_request, finished, RepairModel


def laboratory(root):
    """为 root 返回只允许读写和检索的独立评测服务。"""
    return Lab(
        WorkStore(root / "runs"), trusted_config(local=True, tools=["read_file", "search_files", "write_file"])
    )


def test_materials_and_study(tmp_path):
    """在 tmp_path 核对同源拒绝、分配稳定、复核权限、未封卷不展示答案与分歧保留。"""
    lab = laboratory(tmp_path)
    with lab.store.transaction() as db:
        items = [register(db, d, b) for d, b in list(fixtures())[:2]]
        draft, bundle = next(fixtures())
        draft.split = "test"
        with pytest.raises(TaskError):
            register(db, draft, bundle)
        study = put(
            db,
            "study",
            dict(name="审阅", cases=[r["id"] for r in items], visible={r["id"]: {} for r in items}, closed=False),
        )
        a = allocate(db, study, "A")
        assert a == allocate(db, study, "A") and "defects" not in a
        b = allocate(db, study, "B")
        assert a["arm"] != b["arm"] and a["prompt"] == b["prompt"]
        answer = Judgment(approve=False, cause="边界", findings=["条件不足"], active_ms=1, opened=1)
        submit(db, a["id"], answer)
        with pytest.raises(TaskError):
            submit(db, a["id"], answer)
        assert allocate(db, study, "A")["arm"] != a["arm"] and "rows" not in results(db, study)
        study = put(db, "study", dict(study, closed=True))
        for reviewer, value in [("C", True), ("D", False)]:
            annotate(
                db,
                a["id"],
                Annotation(correct=value, matches=[""], useful=[value], reason="复核", reviewer=reviewer),
            )
        report = results(db, study)
        assert report["rows"][0]["disputed"] and report["groups"]["A"]["reviewed"] == 0
        db.execute("UPDATE lab_content SET data=? WHERE hash=?", (b"broken", items[0]["artifacts"]["source"]))
        with pytest.raises(TaskError):
            unpack(db, items[0])


def test_ledger(tmp_path):
    """核对 tmp_path 下并发回执逆序、未知计费、保留预留与下一请求拒绝。"""
    lab = laboratory(tmp_path)
    p = Protocol(name="离线", cases=["case"], mode="agent", groups=[Arm(id="A"), Arm(id="B", workflow="plain")])
    row = dict(active=dict(strategy="A", run_id="original"), ledger=[], seconds=0, reason=None)
    guard = Guard(p, row, dict, lab.config)
    guard.authorize("root", 1, "execution")
    guard.authorize("child", 1, "execution")
    guard.settle("child", 1, {"total_tokens": 9}, "test")
    guard.settle("root", 1, None, "test")
    with pytest.raises(AgentStopped):
        guard.authorize("root", 2, "execution")
    assert [r["status"] for r in row["ledger"]] == ["unknown", "settled"]


def test_offline_agent(tmp_path):
    """通过 tmp_path 中真实运行循环和离线模型核对工单输入、工具和费用。"""
    asyncio.run(agent_round(tmp_path))


async def agent_round(root):
    """在 root 先验证公开与独立检查，再用本地模型产生真实工具调用和检查轨迹。"""
    lab = laboratory(root)

    class Model(RepairModel):
        """只返回本地固定调用，确保参考解和私有脚本未进入模型消息。"""

        async def complete(self, messages, tools):
            """为 messages 和 tools 追加离线计量，不建立网络连接。"""
            assert "private.py" not in str(messages)
            response = await super().complete(messages, tools)
            from dataclasses import replace

            return replace(response, usage={"total_tokens": 50, "prompt_tokens": 30, "completion_tokens": 20})

    lab.client = Model()
    with lab.store.transaction() as db:
        item = register(db, *next(fixtures()))
    key = item["id"]
    certs = await lab.precheck([key])
    assert certs[key]["valid"], certs
    p = Protocol(name="模型替身", mode="agent", cases=[key], groups=[Arm(id="A"), Arm(id="B", workflow="plain")])
    preview = lab.freeze(p)
    with pytest.raises(TaskError):
        lab.command(preview["id"], "start", preview["digest"])
    row = lab.command(preview["id"], "start", preview["digest"], True)

    class Interrupt:
        """模拟一次评分器中断，保留实际运行、检查与完整的账本。"""

        def __init__(self, original):
            """保存 original 解析器，后续全部回到真实实现。"""
            self.original = original  # 中断后恢复原装配。
            self.once = True  # 仅第一个候选首次评分失败。

        def get(self, name):
            """按 name 定位插件，首次取得评分器时中断。"""
            if name == "evaluation.grader" and self.once:
                self.once = False
                raise OSError("中断")
            return self.original.get(name)

    lab.plan = Interrupt(lab.plan)
    paused = await lab.run(row["id"], row["job"])
    assert paused["status"] == "paused" and paused["saved"] and len(paused["ledger"]) == 2, paused
    row = lab.command(paused["id"], "resume", paused["digest"], True)
    result = await lab.run(row["id"], row["job"])
    assert len(result["ledger"]) == 4  # 第一个候选只补评分。
    assert result["status"] == "completed", (result["reason"], result["trials"])
    assert all(t["calls"] == 2 and t["tokens"] == 100 and t["patch"] for t in result["trials"]), result[
        "trials"
    ]
    with lab.store.transaction() as db:
        detail = content(db, next(t["detail"] for t in result["trials"] if t["strategy"] == "A"))
        assert any(e.get("conditions") for e in detail["trace"]["events"])
    assert "private.py" not in export(result, "json")


def test_http_queue(tmp_path):
    """在 tmp_path 通过真实 HTTP 接口和队列核对 Git 来源、预检、暂停续跑、下载。"""
    asyncio.run(http_round(tmp_path))


async def http_round(root):
    """在登记的 root 仓库中生成可复现缺陷，从 HTTP 建题、排队并核对结算。"""
    app = issue_app(root)
    repo = root / "form"
    (repo / "check_old.py").write_text("import fields\nassert hasattr(fields, 'editable')\n")
    (repo / "private.py").write_text("import fields\nassert fields.editable and fields.readonly\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "checks")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        settings = {
            "python_executable": sys.executable,
            "test_command": "python check_old.py",
            "issue_commands": {
                "编辑态": "python check.py editable",
                "只读态": "python check.py readonly",
                "独立": "python private.py",
            },
        }
        saved = await client.put("/api/projects/form/settings", json=settings)
        assert saved.status_code == 200, saved.text
        created = await submit_run(client, json=issue_request())
        first = await finished(client, created.json()["run_id"])
        issue = first["issue"]["id"]
        result = await client.get("/api/lab/issues/" + issue)
        assert result.status_code == 200 and result.json()["runs"][0]["trace"]["events"], result.text
        (repo / "fields.py").write_text("editable = True\nreadonly = True\n")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qam", "reference")
        import subprocess

        ref = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        draft = dict(
            title="显示",
            project="form",
            family="form-both",
            issue=issue,
            run=first["run_id"],
            hidden="独立",
            reference=ref,
        )
        res = await client.post("/api/lab/cases", json=draft)
        assert res.status_code == 200, res.text
        key = res.json()["id"]
        response = await client.post("/api/lab/preflight", json=dict(cases=[key], approved=True))
        assert response.json()[key]["valid"], response.text
        res = await client.get("/api/lab")
        assert res.json()["cases"][0]["id"] == key and "private.py" not in res.text
        p = experiment("validation", [res.json()["cases"][0]], "dev")
        response = await client.post("/api/lab/experiments", json=p.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        batch = response.json()
        url = "/api/lab/experiments/" + batch["id"]
        for command in ("start", "pause", "resume"):
            result = await client.post(url, json=dict(action=command, digest=batch["digest"], confirmed=True))
            assert result.status_code == 200, result.text
            if command == "start":
                continue
            for _ in range(600):
                batch = (await client.get(url)).json()
                if batch["status"] not in {"running", "queued"}:
                    break
                await asyncio.sleep(0.1)
            assert batch["status"] == ("paused" if command == "pause" else "completed"), batch
        assert len(batch["trials"]) == 2 and batch["summary"]["groups"][0]["missed"] == 1, batch["trials"]
        assert batch["summary"]["groups"][1]["correct"] == 1
        for fmt in ("csv", "md", "json"):
            data = await client.get(url + "/download/" + fmt)
            assert data.status_code == 200 and "private.py" not in data.text


def test_positions_and_diagnostics():
    """检查同名引用、定义位置、重复采样分母和未发单的输入检查。"""
    from types import SimpleNamespace
    from agent_harness.evaluation.diagnostics import trace
    from agent_harness.evaluation.metrics import localization, summarize

    data = localization(
        [dict(path="consumer.py", line_number=1), dict(path="lib.py", line_number=1)],
        dict(symbols=["value"], targets=["lib.py:1"]),
        {"consumer.py": "from lib import value", "lib.py": "def value(): pass"},
    )
    assert data["line_iou"] == 0.5 and data["symbol_recall"] == 1 and data["symbol_precision"] == 1
    assert not data["hit1"] and data["recall"] == 1
    protocol = Protocol(
        name="失配", mode="search", cases=["case"], groups=[Arm(id="a"), Arm(id="b", search="python")], repeats=2
    )
    trials = [
        dict(case_id="case", strategy=group, repeat=i, valid=True, ms=1, cost=0, recall=1)
        for i, group in [(0, "a"), (1, "a"), (0, "b")]
    ]
    pair = summarize(protocol, trials)["pairs"][0]
    assert pair["valid"] == 0 and pair["ci"] is None and pair["delta"] is None

    def event(seq, kind, **values):
        """构造按 seq 递增的 kind 事件，values 仅含诊断需要的字段。"""
        return SimpleNamespace(seq=seq, type=kind, payload=values, elapsed_ms=seq)

    events = [
        event(1, "context_checked", conditions=[dict(id="A", exact=True)]),
        event(2, "model_request_started", input_check_seq=1),
        event(3, "context_checked", conditions=[dict(id="B", exact=True)]),
        event(4, "context_checked", conditions=[dict(id="A", exact=False), dict(id="B", exact=False)]),
        event(5, "model_request_started", input_check_seq=4),
    ]
    assert trace(events)["events"][-1]["missing"] == ["A"]


def test_crash_reconcile(tmp_path):
    """在 tmp_path 验证消费权校验、未结算保护、已归档版本和脱敏导出。"""
    lab = laboratory(tmp_path)
    with lab.store.transaction() as db:
        item = register(db, *next(fixtures()))
        draft, bundle = next(fixtures())
        draft.revision = item["revision"]
        draft.title = "新修订"
        changed = register(db, draft, bundle, previous=item)
        assert changed["version"] == 2 and get(db, "case", item["id"])["archived"]
        assert changed["artifacts"]["source"] == item["artifacts"]["source"]
        batch = put(
            db,
            "batch",
            dict(
                status="running",
                evolution_id=None,  # 普通批次由评测页直接控制。
                active={"run_id": "test"},
                protocol={"mode": "agent"},
                ledger=[dict(status="reserved")],
                saved=None,
                control=None,
                job="job",
                digest="hash",
            ),
        )
        lab.reconcile(db, dict(id="job", lab_id=batch["id"], status="failed"))
        assert get(db, "batch", batch["id"])["status"] == "blocked"
    with pytest.raises(TaskError):
        lab.command(batch["id"], "resume", "hash", True)
    result = lab.command(batch["id"], "cancel", "hash")
    assert result["status"] == "cancelled" and result["ledger"] == [dict(status="reserved")]
