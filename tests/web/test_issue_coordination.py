"""验证全局工作台的查询、逐项确认、并发和历史回执，测试只在临时仓库执行。"""

import asyncio
import json
from uuid import uuid4

import httpx

from agent_harness.issues import coordination
from agent_harness.providers.base import ModelResponse
from agent_harness.schemas import ModelSelection
from tests.web.test_forge import post
from tests.web.test_issue_api import issue_app, issue_request
from tests.web.test_issue_routing import register, wait_job

DESK = "/api/assistant/"  # 批处理与工单界面共用的服务。


def test_global_query_and_selection(tmp_path, monkeypatch):
    """查询 tmp_path 下的同名项目及同号工单，借助 monkeypatch 核对模型选择与只读边界。"""
    async def scenario():
        """同一编号在两个 Git 项目出现，只有显式引用才能缩窄结果。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        other = issue_app(tmp_path / "another").state.manager.web_config.projects[0]
        manager.web_config.projects.append(other.model_copy(update={"id": "other"}))
        prompts = []
        original = coordination.ask

        async def observe(host, config, *args, **kwargs):
            """核对 host 的主模型配置 config 不含独立审阅覆盖，再将 args 和 kwargs 发给离线模型并返回原结果。"""
            assert not config.role_models and config.provider == host.run_config.provider
            return await original(host, config, *args, **kwargs)

        monkeypatch.setattr(coordination, "ask", observe)

        async def select(messages, schema):
            """记录 messages 中交给模型的脱敏问题，以 schema 返回可核验筛选条件。"""
            prompts.append(messages[-1]["content"])
            assert schema["title"] == "Selection"
            data = {"scope": "待修复", "keyword": "中文"}
            return ModelResponse(message={"role": "assistant", "content": json.dumps(data)},
                                 tool_calls=[], finish_reason="stop", response_model="offline")

        manager._model_client.complete_structured = select
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            one = await register(client, "bug-123")
            await register(client, "bug-124")
            await post(client, "/api/issues", dict(project_id="other", source="bug-123",
                                                  draft=issue_request()["issue"], description="内部报告禁止外传"))
            result = await post(client, DESK + "query", dict(message="现在 #123 和 #999 怎么样了"))
            assert result["total"] == 2 and result["ambiguous"] == ["#123"] and result["missing"] == ["#999"]
            assert result["projects"] == {"form": 1, "other": 1} and not prompts
            for text in ("开始修复 #123", "修复 #124 和 #999", "不要修复 #124", "修复 #124，保留旧接口", "修复 #124 了吗"):
                assert "proposal" not in await post(client, DESK + "query", dict(message=text))
            action = await post(client, DESK + "query", dict(message="请开始修复 #123 和工单号124", project_id="form"))
            targets = action["proposal"]["confirmation"]["items"]
            assert len(targets) == 2 and {item["issue_id"] for item in targets} == {row["id"] for row in action["items"]}
            assert not manager.jobs.list() and not prompts
            replay = await post(client, DESK + "query", dict(message="开始修复 #124", keyword="", scope="待修复"))
            assert "proposal" not in replay
            chosen = await post(client, DESK + "query", dict(references=[one["id"]], message="修复所选工单"))
            assert chosen["proposal"]["plans"][0]["target"]["issue_id"] == one["id"]
            assert len({r["project"] for r in result["items"]}) == 2
            manager.run_config.role_models["review"] = ModelSelection(
                provider=manager.run_config.provider, requested_model=manager.run_config.requested_model)
            scoped = await post(client, DESK + "query", dict(references=[one["id"]], message="这些工单的进度"))
            assert scoped["total"] == 1 and scoped["items"][0]["next"] == "开始修复"
            assert (await post(client, DESK + "query", dict(message="哪些需要我处理？")))["total"] == 0
            smart = await post(client, DESK + "query", dict(message="中文相关的哪些还没修？", interpret=True))
            assert smart["total"] == 3 and smart["scope"] == "待修复" and len(prompts) == 1
            assert "内部报告" not in prompts[0] and "bug-123" not in prompts[0]
            same = await post(client, DESK + "query", dict(keyword=smart["keyword"], scope=smart["scope"]))
            assert same["items"] == smart["items"] and len(prompts) == 1
            assert not manager.jobs.list()
    asyncio.run(scenario())


def test_lost_confirmation_only_reads_receipts(tmp_path, monkeypatch):
    """在 tmp_path 使用 monkeypatch 模拟提交前后分别断线，核对回执只读取已经成功接纳的派单。"""
    async def scenario():
        """两张工单中只提交首张。模拟状态不明时刷新回执，不得为第二张工单产生作业。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            first, second = await register(client, "bug-31"), await register(client, "bug-32")
            targets = [dict(issue_id=b["id"], version=b["version"]) for b in (first, second)]
            body = (await post(client, DESK + "preview", dict(items=targets)))["confirmation"]
            deliver = coordination.PlannedDispatch.deliver

            async def disconnect(self, host):
                """只把第一项交给真实的 host，模拟传输中断，不向确认端交付正常返回值。"""
                if str(self.issue_id) == first["id"]:
                    await deliver(self, host)
                raise ConnectionError("离线模拟断开")

            monkeypatch.setattr(coordination.PlannedDispatch, "deliver", disconnect)
            assert (await client.post(DESK + "receipts", json=body)).status_code == 409
            result = await post(client, DESK + "confirm", body)
            sent, pending = result["items"]
            assert sent["issue_id"] == first["id"] and pending["uncertain"]
            for _ in range(2):
                current = await post(client, DESK + "receipts", body)
                assert current["items"][0] == sent
                assert current["items"][1]["error"] and not current["items"][1].get("job_id")
            assert len(manager.jobs.list()) == 1 and not manager.issue_book.get(second["id"])["runs"]
            await wait_job(manager, sent)
    asyncio.run(scenario())


def test_batch_confirmation_and_partial_failure(tmp_path):
    """在 tmp_path 验证预览后部分关闭、并发重复确认、改写请求、回看历史和工作树隔离。"""
    async def scenario():
        """其中一张已关闭，另外两张同时派发仍只生成两个作业。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            books = [await register(client, "bug-" + str(i)) for i in (21, 22, 23)]
            inputs = [dict(issue_id=b["id"], version=b["version"]) for b in books]
            assert (await client.post(DESK + "preview", json=dict(items=inputs * 2))).status_code == 409
            answer = await post(client, DESK + "query", dict(message="开始修复 #21、#22、#23"))
            preview = answer["proposal"]
            assert not manager.jobs.list() and len(preview["plans"]) == 3
            assert all(s["target"]["channel"] == "start" for s in preview["plans"])
            await post(client, "/api/issues/" + books[0]["id"] + "/state",
                       dict(version=books[0]["version"], state="closed", reason="无需处理"))
            body = preview["confirmation"]
            # 查询按最后更新时间降序排列，先按投递顺序核对已关闭项的位置。
            closed_index = next(i for i, item in enumerate(body["items"]) if item["issue_id"] == books[0]["id"])
            one, two = await asyncio.gather(*(post(client, DESK + "confirm", body) for _ in range(2)))
            assert one == two and "error" in one["items"][closed_index], (one, two)
            assert len(manager.jobs.list()) == 2, one
            runs = [row for row in one["items"] if "error" not in row]
            assert runs[0]["session_id"] != runs[1]["session_id"]
            receipts = await post(client, DESK + "receipts", body)
            assert [row for row in receipts["items"] if "error" not in row] == runs
            assert receipts["items"][closed_index]["error"]
            assert len(manager.jobs.list()) == 2
            await asyncio.gather(*(wait_job(manager, r) for r in runs))
            assert await post(client, DESK + "confirm", body) == one
            assert len((await client.get(DESK + "history")).json()) == 2
            altered = dict(body, stamps=list(reversed(body["stamps"])))
            assert (await client.post(DESK + "confirm", json=altered)).status_code == 409
            assert (await client.post(DESK + "receipts", json=altered)).status_code == 409
            status = await post(client, DESK + "query", dict(message="待我审阅"))
            assert status["total"] == 2 and all(s["next"] == "审阅改动" for s in status["items"])
            next_item = status["items"][0]
            target = dict(issue_id=next_item["id"], version=next_item["version"])
            blocked = await post(client, DESK + "preview", dict(items=[target]))
            assert blocked["blocked"] and not blocked["confirmation"]
            further = await post(client, DESK + "preview", dict(items=[dict(target, message="核对只读页面")]))
            assert further["plans"][0]["target"]["channel"] == "followup"
            manager.run_config.permission_policy.write = "deny"
            failed = await post(client, DESK + "confirm", further["confirmation"])
            assert failed["items"][0]["error"] and len(manager.jobs.list()) == 2
            assert (await client.post(DESK + "confirm", json=dict(further["confirmation"], request_id=str(uuid4()),
                                                               stamps=[]))).status_code == 422
    asyncio.run(scenario())
