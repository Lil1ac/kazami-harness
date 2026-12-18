"""真实命令与离线模型回归进程核对、历史预览和会话接续。"""

import asyncio
from pathlib import Path
import sys
from uuid import uuid4

import httpx

from agent_harness.execution.processes import ProcessRunner
from tests.web.test_conversations import evidence
from tests.web.test_jobs_api import application, wait_job
from tests.web.test_planning_api import ScriptModel, call, reply


def test_cleanup_review_reopens_only_verified_session(tmp_path: Path, monkeypatch):
    """模拟退出后管道超时，验证残留时拒绝、复核后接续且不改写原记录。"""
    async def scenario():
        """在 tmp_path 启动真实队列，运行一次失败命令，复核后只发送新消息。"""
        original = ProcessRunner._watch

        async def uncertain(self, *args, **kwargs):
            """先让原观察器完整收取输出，再模拟遗留管道判定，不制造持久进程。"""
            await original(self, *args, **kwargs)
            return "descendants_unconfirmed"

        async def unknown(self, process, deadline=None):
            """为已退出的测试进程模拟 Windows 清理结果，不按旧 PID 操作。"""
            assert process.returncode == 1
            return "unknown"

        monkeypatch.setattr(ProcessRunner, "_watch", uncertain)
        monkeypatch.setattr(ProcessRunner, "_cleanup", unknown)
        model = ScriptModel([reply(call("run_command", argv=[sys.executable, "-c", "import harness_missing_dependency"])), reply()])
        app, workspace = application(tmp_path, model)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            job_id = str(uuid4())
            await client.post("/api/jobs", json={"request_id": job_id, "create": {"workspace_id": "files", "prompt": "测试"}})
            job = await wait_job(client, job_id)
            assert job["status"] == "needs_review", job
            rid = job["run_id"]
            url = "/api/runs/" + rid
            resolve = "/api/jobs/" + job_id + "/resolve"
            assert (await client.get(url + "/conversation")).json()["blocked_code"] == "continuation_cleanup"
            before = evidence(tmp_path / "runs", rid)
            command = (await client.get(url + "/runtime")).json()["commands"][0]
            raw = tmp_path / "runs" / rid / command["result"]["stderr_ref"]
            raw.rename(raw.with_suffix(".missing"))
            runtime = (await client.get(url + "/runtime")).json()
            assert runtime["commands"][0]["missing_streams"] == ["stderr"]
            assert "ModuleNotFoundError" in runtime["commands"][0]["result"]["stderr"]
            assert runtime["cleanup_job_id"] == job_id
            # 重启不会消费旧请求；单独一条已终止的待核对作业不能暂停新消息。
            restarted, _ = application(tmp_path, ScriptModel([]))
            assert not restarted.state.manager.jobs.paused
            assert restarted.state.manager.coordinator.records()
            monkeypatch.setattr("agent_harness.execution.processes.process_tree_clear", lambda pid: False)  # 模拟仍有后代。
            assert (await client.post(resolve)).status_code == 409
            assert app.state.manager.coordinator.records()
            monkeypatch.setattr("agent_harness.execution.processes.process_tree_clear", lambda pid: True)  # 复核时已退出。
            displaced = workspace.with_name("original")
            workspace.rename(displaced)
            workspace.mkdir()
            assert (await client.post(resolve)).status_code == 409
            workspace.rmdir()
            displaced.rename(workspace)
            response = await client.post(resolve)
            assert response.status_code == 200, response.text
            assert not app.state.manager.coordinator.records()
            assert (await client.get(url + "/conversation")).json()["can_continue"]
            assert (await client.get(url + "/runtime")).json()["state"]["status"] == "finished"
            assert (await client.get(url)).json()["result"]["cleanup_status"] == "complete"
            assert len(model.requests) == 1
            request = str(uuid4())
            response = await client.post("/api/jobs", json={"request_id": request, "parent_run_id": rid,
                "followup": {"request_id": request, "prompt": "继续"}})
            assert response.status_code == 202, response.text
            assert (await wait_job(client, request))["status"] == "completed"
            assert len(model.requests) == 2
            assert evidence(tmp_path / "runs", rid) == before
    asyncio.run(scenario())
