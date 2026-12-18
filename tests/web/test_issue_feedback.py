"""用真实临时 Git、离线修复和模拟签发记录验证工单反馈。禁止启动评测批次、预检或策略生成。"""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import evidence, examples, profile
from agent_harness.evaluation.evolution.feedback import diagnose_candidate
from agent_harness.evaluation.evolution.models import Source
from agent_harness.evaluation.evolution.state import active_stamp, project_fingerprint
from agent_harness.evaluation.library import put, rows
from agent_harness.guidance import Strategy, digest
from agent_harness.work.tasks import TaskError
from tests.web.job_helpers import submit_run
from tests.web.test_issue_api import issue_app, issue_request
from tests.web.test_projects import finished


@asynccontextmanager
async def connected(app):
    """只在传入 app 的本地 ASGI 生命周期中返回测试客户端，退出时等待后台清理。"""
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        yield client


async def candidate(client, label):
    """通过 client 提交标签为 label 的独立修复，返回工单号和真实完成的运行号，不发起评测。"""
    body = issue_request()
    body["issue"]["actual"] = label
    created = await submit_run(client, json=body)
    assert created.status_code == 202, created.text
    view = await finished(client, created.json()["run_id"])
    return view["issue"]["id"], view["run_id"]


def test_joined_feedback_redaction_and_scope(tmp_path):
    """在 tmp_path 用真实失败和人工退回核对联合复盘、内容隔离、留出排除与过期来源。"""
    async def scenario():
        """不接纳任何进化试验，只检查复盘和工单操作。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        async with connected(app) as client:
            first, one = await candidate(client, "私有字段名甲")
            second, two = await candidate(client, "私有字段名乙")
            check = await client.post(f"/api/runs/{one}/issue/checks", json={"version": 0, "request_id": str(uuid4())})
            assert check.status_code == 200 and check.json()["checks"][-1]["status"] == "failed"
            path = f"/api/runs/{two}/issue/decision"
            body = dict(version=0, category="需求变更", decision="return", note="不外发的意见正文")
            assert (await client.post(path, json=dict(body, decision="defer"))).status_code == 409
            assert (await client.post(path, json=body)).status_code == 200
            get_scope = "/api/lab/evolutions/sources/issue/" + first + "?related="
            assert (await client.get(get_scope + second)).status_code == 409
            assert (await client.get(get_scope + first)).status_code == 409
            body.update(category="交付越界", version=1)
            response = await client.post(path, json=body)
            assert response.status_code == 200 and response.json()["category"] == "交付越界", response.text
            scope = await client.get(get_scope + second)
            assert scope.status_code == 200, scope.text
            values = scope.json()
            assert values["failed"] == 2 and {one, two} == set(values["analysis"]["origins"])
            assert values["sources"] == [
                dict(issue_id=first, failed=1, signals=["行为检查失败"]),
                dict(issue_id=second, failed=1, signals=["人工退回·交付越界"]),
            ]
            assert "不外发" not in scope.text and "私有字段名" not in scope.text
            source = Source.model_validate({"issue_id": first, "related": [second], "proof": values["proof"]})
            _, records, known = evidence(manager, source)
            payload = json.dumps(examples(records, profile(records)), ensure_ascii=False)
            assert all(value not in payload for value in (first, second, one, two, "不外发", "私有字段名", "fields.py"))
            assert set(known["issues"]) == {first, second}
            assert (await client.post(path, json=dict(body, version=2, category="验收遗漏"))).status_code == 200
            with pytest.raises(TaskError, match="工单证据已变化"):
                evidence(manager, source)
            with manager.lab.store.transaction() as db:
                assert not rows(db, "batch") and not rows(db, "evolution")
                put(db, "case", dict(project="form", draft={"issue": second}, split="test", archived=True))
            assert (await client.get(get_scope + second)).status_code == 409
            assert second not in [i["id"] for i in (await client.get("/api/lab/evolutions")).json()["issues"]]
    asyncio.run(scenario())


def test_signal_boundaries():
    """用最小进程事实验证工程信号与环境异常、未知停止及先前已失败的回归分开。"""
    clean = dict(status="passed", reason="ok", elapsed_ms=1, code_before="abc", code_after="abc", cleanup_status="complete")
    terminal = dict(execution_status="completed", validation_status="failed", issue_baseline=clean,
                    verification=dict(clean, status="failed", exit_code=1, stderr="AssertionError"))
    started = SimpleNamespace(type="model_request_started",
                              payload={"purpose": "execution", "model_turn": 1, "guidance_applied": True})
    finished = SimpleNamespace(type="run_finished", payload={"result": terminal})
    attempt = SimpleNamespace(type="model_http_attempt", payload={"model_turn": 1, "attempt": 1})
    unrelated = SimpleNamespace(type="model_response", payload={"model_turn": 2, "purpose": "summary"})
    pending = diagnose_candidate([started, unrelated, finished], {}, [])
    assert pending["kind"] == "excluded" and pending["calls"] == pending["triggered"] == 0
    events = [started, attempt, attempt, SimpleNamespace(type="model_response",
              payload={"model_turn": 1, "purpose": "execution"}), finished]
    actual = diagnose_candidate(events, {}, [])
    assert actual["calls"] == actual["triggered"] == 1
    terminal["verification"]["stderr"] = "No tests found, exiting with code 1"
    assert diagnose_candidate(events, {}, [])["kind"] == "excluded"
    terminal["verification"]["stderr"] = "AssertionError"
    assert diagnose_candidate(events, {}, [])["tags"] == ["项目回归失败"]
    terminal["verification"]["stderr"] = "ModuleNotFoundError: pillow"
    assert diagnose_candidate(events, {}, [])["kind"] == "excluded"
    terminal["verification"]["stderr"] = "AssertionError"
    terminal["issue_baseline"] = dict(clean, status="failed")
    assert diagnose_candidate(events, {}, [])["kind"] == "excluded"
    ci = [dict(state="failure", reason="网络故障")]
    assert diagnose_candidate(events, {}, ci)["kind"] == "excluded"
    ci[0]["reason"] = "类型错误"
    assert diagnose_candidate(events, {}, ci)["tags"] == ["历史 CI 失败"]
    assert diagnose_candidate(events[:-1], {}, ci)["kind"] == "excluded"


def seed_release(manager):
    """为 manager 注入仅限临时数据库的已签发快照，返回版本身份，不请求生成、评分或实际发布。"""
    strategy = Strategy.model_validate({"trigger": {"event": "start"}, "steps": [{"action": "hint", "text": "留意边界"}]})
    project = manager.issue_book.preset("form")
    plan = dict(target="repair", workspace=project_fingerprint(project.path), project="form", epoch=0,
                config={"source": {"batch_id": str(uuid4()), "issue_id": None, "related": []}})
    with manager.lab.store.transaction() as db:
        item = put(db, "evolution", dict(status="active", plan=plan, digest=fingerprint(plan), best=1, version=2,
            active_digest=digest(strategy), final=None, ledger=[], seconds=0, history=[], stage="done",
            rounds=[dict(status="kept", digest=digest(strategy), proposal=dict(strategy=strategy.model_dump(mode="json")))]))
        put(db, "project_strategy", dict(id="form", stack=[item["id"]], epoch=1))
        assert active_stamp(db, "form", project.path)["evolution"] == item["id"]
    return item


def test_impact_and_revert_without_experiment(tmp_path):
    """在 tmp_path 核对模拟签发后真实离线请求的触发与回退，回滚不改变此前运行。"""
    async def scenario():
        """调用正式工单和撤销接口，核对过期决定不重放，下一张工单不再使用演示策略。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        async with connected(app) as client:
            item = seed_release(manager)
            path = "/api/lab/evolutions/" + item["id"]
            issue, run = await candidate(client, "生效前已固定的版本")
            observed = await client.get(path + "/impact")
            assert observed.status_code == 200, observed.text
            row, = observed.json()["items"]
            assert row["run"] == run and row["issue"] == issue and row["epoch"] == 1
            assert row["feedback"]["triggered"] == 1 and row["feedback"]["calls"] >= 1
            body = dict(version=2, digest=item["digest"], action="rollback", note="回归核对")
            result = await client.post(path, json=body)
            assert result.status_code == 200 and result.json()["current_epoch"] == 2, result.text
            assert (await client.post(path, json=body)).status_code == 409
            next_issue, next_run = await candidate(client, "回滚后")
            assert next_issue != issue and next_run != run
            assert (await client.get(path + "/impact")).json() == observed.json()
            with manager.lab.store.transaction() as db:
                assert not rows(db, "batch")
                assert active_stamp(db, "form", tmp_path / "form") is None
    asyncio.run(scenario())
