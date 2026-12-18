"""跨会话工单路由的真实 HTTP、SQLite 与离线模型验收。"""

import asyncio
from uuid import uuid4

import httpx

from tests.web.test_issue_api import issue_app, issue_request


async def wait_job(manager, receipt):
    """等待 manager 为 receipt 落盘终态，允许作业接纳和运行目录创建之间存在时间差。"""
    async with asyncio.timeout(60):
        while True:
            job = manager.jobs.get(receipt["job_id"])
            if job["status"] not in {"queued", "preparing", "running"}:
                assert job["status"] == "completed", (job["status"], job["error"])
                return
            await asyncio.sleep(0.05)


async def register(client, source):
    """用 client 为表单项目建立来源为 source 的工单，返回含基线与修订的完整响应。"""
    request = issue_request()
    created = await client.post("/api/issues", json={
        "project_id": "form", "source": source, "draft": request["issue"], "description": request["prompt"],
    })
    assert created.status_code == 200, created.text
    return created.json()


def test_route_preview_is_read_only(tmp_path):
    """在 tmp_path 中核对编号、歧义和建单预览不会生成执行任务。"""
    asyncio.run(preview_scenarios(tmp_path))


async def preview_scenarios(root):
    """在 root 的真实临时 Git 仓库中预览多种消息，所有查询均应只读取队列。"""
    app = issue_app(root)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        one = await register(client, "bug-17")
        # 只有一张可见工单也不是指代证据，必须显式选中后才能接纳。
        unresolved = (await client.post("/api/issue-routing/preview", json={"message": "继续修复上一个"})).json()
        assert unresolved["action"] == "clarify" and unresolved["target"] is None
        two = await register(client, "bug-170")

        async def preview(message, **kwargs):
            """向路由入口提交 message 和可选限定 kwargs，返回可见工单及建议动作。"""
            response = await client.post("/api/issue-routing/preview", json={"message": message, **kwargs})
            assert response.status_code == 200, response.text
            return response.json()

        query = await preview("bug-17 进度怎么样了？")
        assert query["action"] == "status"
        assert [x["id"] for x in query["matches"]] == [one["id"]]
        assert (await preview("#17 状态"))["action"] == "status"
        assert (await preview("请核对 #17 的只读状态"))["action"] == "work"
        assert (await preview("查看 #17 和 #170 的进度"))["action"] == "clarify"
        assert (await preview("继续补查", issue_id=one["id"]))["target"]["issue_id"] == one["id"]
        assert (await preview("继续 #170", issue_id=one["id"]))["target"] is None
        assert (await preview("继续 " + one["id"]))["target"]["issue_id"] == one["id"]
        assert (await preview("继续 " + str(uuid4())))["matches"] == []
        ambiguous = await preview("刚才那个也要处理只读页面")
        assert ambiguous["action"] == "clarify"
        assert {x["id"] for x in ambiguous["matches"]} == {one["id"], two["id"]}
        assert (await preview("修复 #170"))["target"]["issue_id"] == two["id"]
        assert (await preview("修复 #789"))["action"] == "clarify"
        assert (await preview("新建工单：新增表格导出报错"))["action"] == "new"
        assert app.state.manager.jobs.list() == []


def test_route_delivery_is_bound_to_preview(tmp_path):
    """用 tmp_path 测试同一工单跨轮投递、重复确认和旧预览被拒。"""
    asyncio.run(deliver_scenarios(tmp_path))


async def deliver_scenarios(root):
    """以 root 离线仓库提交两轮，验证运行记录均回到原工单且查询不消耗模型。"""
    app = issue_app(root)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        book = await register(client, "bug-17")
        path = "/api/issue-routing/"
        message = {"message": "修复 #17 的中文展示"}
        preview = (await client.post(path + "preview", json=message)).json()
        assert preview["target"]["channel"] == "start"
        post = {**message, "target": preview["target"], "request_id": str(uuid4())}
        first, concurrent = await asyncio.gather(*(client.post(path + "dispatch", json=post) for _ in range(2)))
        assert first.status_code == concurrent.status_code == 202, (first.text, concurrent.text)
        assert first.json() == concurrent.json() and len(app.state.manager.jobs.list()) == 1
        receipt = first.json()
        await wait_job(app.state.manager, receipt)
        assert (await client.post(path + "dispatch", json=post)).json() == receipt
        assert (await client.post(path + "dispatch", json={**post, "message": "另一个需求"})).status_code == 409
        assert (await client.post(path + "dispatch", json={**post, "request_id": str(uuid4())})).status_code == 409
        session = "/api/conversations/" + receipt["session_id"]
        for action in ("archive", "unarchive"):
            version = (await client.get(session)).json()["revision"]
            changed = await client.patch(session, json=dict(request_id=str(uuid4()), expected_revision=version,
                                                            action=action))
            assert changed.status_code == 200, changed.text
            if action == "archive":
                frozen = (await client.post(path + "preview", json=message)).json()
                assert frozen["action"] == "status" and frozen["target"] is None
        await register(client, "bug-18")
        second = {"message": "再核对只读状态", "session_id": receipt["session_id"]}
        plan = (await client.post(path + "preview", json=second)).json()
        assert plan["target"]["channel"] == "followup"
        assert plan["target"]["issue_id"] == book["id"]
        delivery = {**second, "target": plan["target"], "request_id": str(uuid4())}
        result = await client.post(path + "dispatch", json=delivery)
        assert result.status_code == 202, result.text
        await wait_job(app.state.manager, result.json())
        assert result.json()["session_id"] == receipt["session_id"]
        assert len(app.state.manager.jobs.list()) == 2
        assert (await client.post(path + "dispatch", json=delivery)).json() == result.json()
        assert len((await client.get("/api/issues/" + book["id"])).json()["runs"]) == 2


def test_live_routing_does_not_open_another_workspace(tmp_path):
    """以 tmp_path 为工作区，延迟模型返回，确认运行中补充只投递一次。"""
    asyncio.run(steering_scenarios(tmp_path))


async def steering_scenarios(root):
    """在 root 的原工单运行时检查真实收件箱，等待 Runner 消费后再核对重复投递。"""
    app = issue_app(root)
    manager = app.state.manager
    entered, resume = asyncio.Event(), asyncio.Event()
    complete = manager._model_client.complete

    async def delayed(messages, tools):
        """在原离线模型读取 messages 和 tools 前设置屏障，返回同样的模型响应。"""
        entered.set()
        await asyncio.wait_for(resume.wait(), 40)
        return await complete(messages, tools)

    manager._model_client.complete = delayed
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        await register(client, "bug-29")
        path = "/api/issue-routing/"
        first = {"message": "修复 #29"}
        preview = (await client.post(path + "preview", json=first)).json()
        launched = (await client.post(path + "dispatch", json={
            **first, "request_id": str(uuid4()), "target": preview["target"],
        })).json()
        try:
            await asyncio.wait_for(entered.wait(), 40)
            extra = {"message": "请额外检查只读字段 #29"}
            plan = (await client.post(path + "preview", json=extra)).json()
            assert plan["target"]["channel"] == "steer", plan
            body = {**extra, "request_id": str(uuid4()), "target": plan["target"]}
            one, two = await asyncio.gather(*(client.post(path + "dispatch", json=body) for _ in range(2)))
            assert one.status_code == 202 and one.json() == two.json(), (one.text, two.text)
            assert one.json()["job_id"] is None
            runtime = (await client.get("/api/runs/" + launched["run_id"] + "/runtime")).json()
            assert [m["prompt"] for m in runtime["state"]["messages"]] == [extra["message"]]
            assert len(manager.jobs.list()) == 1
        finally:
            resume.set()
        await wait_job(manager, launched)
        assert (await client.post(path + "dispatch", json=body)).json() == one.json()
