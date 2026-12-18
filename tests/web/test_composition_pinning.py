"""在真实队列和会话入口核对插件组合的冻结、审批冲突及历史展示。"""

import asyncio
from uuid import uuid4

import httpx

from agent_harness.schemas import PluginSelection
from tests.web.test_jobs_api import application, wait_job
from tests.web.test_planning_api import ScriptModel, reply, call


def test_profile_change_while_queued_rejects_before_run(tmp_path):
    """阻塞首项后改变宿主的已选业务组；第二项在创建工作记录或调用模型前失败。"""
    async def scenario():
        """用真实 HTTP 接纳、取消及队列资源协调器核对持久结果。"""
        model = ScriptModel([], gated=True)
        app, _ = application(tmp_path, model)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            create = {"workspace_id": "files", "prompt": "核对插件组合"}
            first = (await client.post("/api/jobs", json={"request_id": str(uuid4()), "create": create})).json()
            await asyncio.wait_for(model.entered.wait(), 5)
            second = (await client.post("/api/jobs", json={"request_id": str(uuid4()), "create": create})).json()
            assert second["status"] == "queued"
            manager.run_config.plugins = PluginSelection(disable=["memory"])
            await client.post(f"/api/jobs/{first['id']}/cancel")
            result = await wait_job(client, second["id"])
            assert result["error_code"] == "composition_changed" and "memory" in result["error"]
            assert not (manager.runs_root / second["run_id"]).exists()
            assert len(model.requests) == 1

    asyncio.run(scenario())


def test_pending_action_cannot_be_approved_under_another_composition(tmp_path):
    """修改一项插件后批准旧写入；宿主应拒绝且不产生文件、不会发出第二次模型请求。"""
    async def scenario():
        """触发严格审批，核对旧运行详情始终展示最初的组合。"""
        model = ScriptModel([reply(call("write_file", path="blocked.txt", content="不应写入"))])
        app, workspace = application(tmp_path, model)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            create = {"workspace_id": "files", "prompt": "写入文件", "config": {"permission_mode": "strict"}}
            job = (await client.post("/api/jobs", json={"request_id": str(uuid4()), "create": create})).json()
            await wait_job(client, job["id"])
            view = (await client.get(f"/api/runs/{job['run_id']}")).json()
            action = view["result"]["permissions"]["pending"]
            manager.run_config.plugins = PluginSelection(disable=["memory"])
            identifier = str(uuid4())
            followup = {"request_id": identifier, "prompt": "批准", "action_decision": {
                "action": "approve", "action_id": action["id"], "fingerprint": action["fingerprint"]}}
            response = await client.post("/api/jobs", json={"request_id": identifier, "parent_run_id": job["run_id"], "followup": followup})
            assert response.json()["error"]["code"] == "composition_changed", response.text
            assert not (workspace / "blocked.txt").exists() and len(model.requests) == 1
            archived = manager._read_history(job["run_id"]).manifest.composition
            assert "runtime.memory" in {row["id"] for row in archived["plugins"]}
            # 组合冲突只禁止重演已提议的动作，用户仍可在新组合拒绝旧请求。
            followup["request_id"] = str(uuid4())
            followup["action_decision"]["action"] = "reject"
            declined = await client.post("/api/jobs", json={"request_id": followup["request_id"], "parent_run_id": job["run_id"], "followup": followup})
            assert declined.status_code == 202, declined.text
            settled = await wait_job(client, declined.json()["id"])
            assert settled["execution_status"] == "cancelled" and len(model.requests) == 1
            assert not (workspace / "blocked.txt").exists()

    asyncio.run(scenario())
