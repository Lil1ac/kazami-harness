"""将离线开发样本、真实 Git 和持久队列放在同一验证边界。"""

import asyncio
import json
import sys
from uuid import uuid4

import httpx

from agent_harness.issues.repair import classify
from agent_harness.review.study import CASES, sample
from tests.web.job_helpers import submit_run
from tests.web.test_issue_api import issue_app, issue_request
from tests.web.test_projects import finished, git


def test_failure_routing_and_equivalence():
    """相同失败受配置和共享限额约束；等价实现和普通正确实现均可通过。"""
    row = {"status": "failed", "reason": "still_failing", "criterion_id": "c", "check": "x",
           "argv": ["check"], "candidate": {"stderr": "AssertionError 12:05:06 /a/temp/file.py"}}
    first = classify([row], [], 0)
    assert first["eligible"]
    row["candidate"]["stderr"] = "AssertionError 14:01:02 /b/build/file.py"
    assert classify([row], [first], 1)["repeat"]
    assert classify([row], [first], 1, 3)["eligible"]
    assert not classify([row], [], 2)["eligible"]
    for status, reason in [("blocked", "check_definition_changed"), ("blocked", "source_changed"),
                           ("blocked", "baseline_environment_error"), ("not_reproduced", "baseline_passed")]:
        assert not classify([{**row, "status": status, "reason": reason}], [], 0)["eligible"]
    assert CASES[0][1] == CASES[4][1] == "approve"
    for i in range(6):
        a, b = sample(i, "A"), sample(i, "B")
        assert a["tests"] == b["tests"] and not a["hint"] and b["hint"]
        assert [x["diff"] for x in a["blocks"]] == [x["diff"] for x in b["blocks"]]


def test_durable_receipts_and_automatic_repair(tmp_path):
    """在 tmp_path 测试显式项目授权、截图、队列停用与宿主重启时的未知结果。"""
    asyncio.run(durable(tmp_path))


async def durable(root):
    """创建 root 项目并对同一作业反复读取，模拟第二次检查认领后进程意外退出。"""
    app = issue_app(root)
    source = root / "form"
    script = source / "check.py"
    screenshot = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    script.write_text("import base64,sys,pathlib,fields\n"
                      "if len(sys.argv)>2: pathlib.Path(sys.argv[2]).write_bytes(base64.b64decode(" + repr(screenshot) + "))\n"
                      "assert getattr(fields,sys.argv[1])\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "capture")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        settings = {"python_executable": sys.executable, "issue_auto_repair": True,
                    "issue_commands": {"编辑态": "python check.py editable {screenshot}", "只读态": "python check.py readonly"}}
        saved = await client.put("/api/projects/form/settings", json=settings)
        assert saved.status_code == 200 and saved.json()["issue_auto_repair"], saved.text
        submitted = await submit_run(client, json=issue_request())
        first = await finished(client, submitted.json()["run_id"])
        path = "/api/runs/" + first["run_id"] + "/issue"
        book = "/api/issues/" + first["issue"]["id"]
        key = str(uuid4())
        body = {"version": 0, "request_id": key}
        state = (await client.post(path + "/checks?wait=false", json=body)).json()
        assert state["checking"] and state["check_request_id"] == key
        assert (await client.post(path + "/checks?wait=false", json=body)).json()["check_request_id"] == key
        async with asyncio.timeout(75):
            while True:
                detail = (await client.get(book)).json()
                if len(detail["runs"]) == 2 and detail["runs"][1]["status"] not in {"preparing", "running", "queued"}:
                    break
                if detail["runs"][0]["review"].get("error"):
                    raise AssertionError(detail["runs"][0]["review"])
                await asyncio.sleep(.3)
        assert detail["runs"][-1]["repair"] and detail["runs"][-1]["status"] == "completed", detail["runs"][-1]
        assert [m["side"] for m in detail["materials"]] == ["baseline", "candidate"]
        assert all(m["check_request_id"] == key and m["criteria"] == ["a", "b"] for m in detail["materials"])
        raw = await client.get(book + "/materials/" + detail["materials"][0]["id"])
        assert raw.content.startswith(b"\x89PNG") and raw.headers["content-type"] == "image/png"
        manager = app.state.manager
        manager.jobs.paused = True
        identifier = str(uuid4())
        second = "/api/runs/" + detail["runs"][-1]["run_id"] + "/issue"
        response = await client.post(second + "/checks?wait=false", json={"version": 0, "request_id": identifier})
        assert response.status_code == 200 and response.json()["checking"], response.text
        # 将已接纳、尚未跑过的作业留在数据库；退出后再模拟进程被中断时最后一次持久化。
    with manager.management.store.transaction() as db:
        job = json.loads(db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()[0])
        job.update(status="running", phase="等待候选")
        job["payload"]["steps"] = [{"side": "baseline", "name": "编辑态", "at": "2026-12-11", "result": None}]
        db.execute("UPDATE jobs SET body=? WHERE id=?", (json.dumps(job), identifier))
    reopened = issue_app(root)
    async with reopened.router.lifespan_context(reopened), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=reopened), base_url="http://localhost",
    ) as client:
        current = (await client.get(second)).json()
        assert not current["checking"] and current["job_status"] == "needs_review" and len(current["steps"]) == 1
        assert len((await client.get(book)).json()["runs"]) == 2
        assert (await client.get(path)).json()["job_status"] == "completed"


def test_study_blind_submission(tmp_path):
    """在 tmp_path 核对提交前不下发答案，提交后可登记人工标注且不重复计数。"""
    asyncio.run(trial(tmp_path))


async def trial(root):
    """对 root 中的题库访问真实同源端点，核对两种阅读顺序和可导出的分母。"""
    app = issue_app(root)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        path = "/api/issue-study"
        for index in range(6):
            question = (await client.post(path)).json()
            assert "expected" not in question and "index" not in question
            assert question == (await client.post(path)).json()
            body = {"files": ["edit.py", "readonly.py"], "symbols": ["edit", "readonly"], "decision": "approve",
                    "cause": "开发评分夹具", "active_ms": 1000, "opened": 2, "questions": 0, "repairs": 0, "interventions": 0}
            url = path + "/" + question["id"]
            assert (await client.post(url, json=body)).status_code == 200
            assert (await client.post(url, json=body)).status_code == 409
            assert (await client.put(url + "/annotation", json={"cause_correct": True, "evidence_total": 2, "evidence_valid": 1})).status_code == 200
        result = (await client.get(path)).json()
        assert len(result["rows"]) == 6
        assert sum(arm["wrong_approvals"] for arm in result["groups"].values()) == 4
        assert all(arm["evidence_precision"] == .5 and arm["recall_at_3"] == 1 for arm in result["groups"].values())
