"""GitHub 与 TAPD 接单的离线端到端验收。使用真实 SQLite、Git 工作树和 Python 断言，不访问远端。"""

import asyncio
from contextlib import asynccontextmanager
import json
import sys
from uuid import UUID

import httpx
import pytest

from agent_harness.forge import events, orders
from agent_harness.forge.intake import recover
from agent_harness.forge.store import put, rows
from agent_harness.providers.base import ModelResponse
from agent_harness.review import analysis
from tests.web.test_forge import bind, post, setup, wait
from tests.web.test_issue_api import RepairModel, issue_app
from tests.web.test_tapd import TapdServer

PROJECT = "/api/forge/projects/form"  # 根目录由各用例单独构建。
POLICY = dict(mode="start", turns=9, tools=7, seconds=125, repairs=1, checks=["编辑态"],
              delivery=dict(paths=["fields.py"], tests=False))  # 只有登记过的编辑态可执行。


class IntakeModel(RepairModel):
    """用固定结构化回复模拟对话模型，修复阶段沿用真实工具调用。"""

    def __init__(self, question=False, check="编辑态"):
        """question 为真时首次追问，check 为预期匹配的项目检查名称，默认为编辑态。"""
        self.check = check  # 离线生成的期望行为前缀，须与项目登记名称完全一致。
        self.question = question  # 为真时只有收到补充才可继续。
        self.reports = []  # 不包含工具、系统消息或令牌。

    async def complete_structured(self, messages, schema):
        """按 schema 解析 messages 的末条报告，返回预设的澄清问题或可绑定的验收条件。"""
        assert schema["title"] == "Interpretation"
        self.reports.append(messages[-1]["content"])
        data = (dict(questions=["哪个页面？"]) if self.question and "用户补充" not in self.reports[-1]
                else dict(actual="编辑乱码", expected="正确显示", criteria=[self.check + "：正确显示"]))
        return ModelResponse(message={"role": "assistant", "content": json.dumps(data)},
                             tool_calls=[], finish_reason="stop", response_model="offline")


class Assigned(TapdServer):
    """模拟 TAPD 模糊匹配的多人、同名与已关闭缺陷。"""

    def handle(self, request):
        """列表和详情按 request 分开响应，详情仍使用同一空间和缺陷编号。"""
        if request.url.path != "/bugs":
            return super().handle(request)
        assert request.method == "GET"
        item = dict(workspace_id=self.workspace, id=self.entry, current_owner="小李; 小王;", title="表单乱码",
                    description=self.text, status="new", modified="2026-12-01")
        items = [item]
        if "id" not in request.url.params:
            assert request.url.params["current_owner"] == "小李"
            items.extend([dict(item, id="102", status="closed"), dict(item, id="103", current_owner="小李二")])
        else:
            assert request.url.params["id"] == self.entry
        return httpx.Response(200, json={"status": 1, "data": [{"Bug": row} for row in items]})


async def activate(client, path, body):
    """用 client 保存 path 的暂停规则 body，预览不会产生新工单，返回新授权版本。"""
    saved = await post(client, path, body)
    assert not saved["enabled"]
    token = dict(version=saved["version"])
    shown = await post(client, path + "/preview", token)
    assert shown["matches"]
    if "tapd" in path:
        assert shown["matches"] == [TapdServer().entry]
    return await post(client, path + "/enable", token)


async def settle(manager, model):
    """等待 manager 已接纳的首修与验收终态，验证 model 没有重复分析，返回关联工单。"""
    for _ in range(600):
        await orders.drain(manager.forge)
        with manager.forge.store.transaction() as db:
            state = rows(db, "intake_orders")
        if state and state[0]["stage"] in {"done", "blocked"}:
            break
        await asyncio.sleep(.05)
    assert len(state) == 1 and state[0]["stage"] == "done", state
    order = state[0]
    job = manager.jobs.get(order["job"])
    assert job["kind"] == "issue_validation" and job["validation_status"] == "passed", job
    review = manager.issues.read(UUID(order["run"]))
    assert review["checks"][0]["status"] == "passed" and not review["decision"], review
    book = manager.issue_book.get(order["issue"])
    assert len(book["runs"]) == 1
    payload = manager.jobs.get(book["runs"][0]["job"])["payload"]["create"]
    limits = payload["config"]["limits"]
    assert limits["max_model_turns"] == 9 and limits["max_tool_calls"] == 7 and limits["run_timeout_seconds"] == 125
    assert payload["issue"]["repair_limit"] == 1 and payload["issue"]["delivery"] == POLICY["delivery"]
    assert len(model.reports) == 1
    return book


async def github_client(root, monkeypatch):
    """在 root 构造可返回第 129 张单的 GitHub 适配器，monkeypatch 校验无外部访问，返回应用及模拟对象。"""
    app, remote = await setup(root, monkeypatch)
    model = IntakeModel()
    app.state.manager._model_client = model

    def handle(request):
        """为 request 的增量发现项补齐详情与评论，其他路径交给原离线适配器。"""
        if request.url.path.endswith("/issues/129"):
            return httpx.Response(200, json=dict(id=251, number=129, title="后台表单中文显示异常", body=remote.comment,
                                                  state="open", comments=0, updated_at="2026-12-10T01:00:00Z",
                                                  labels=[{"name": "bug"}]))
        if request.url.path.endswith("/issues/129/comments"):
            return httpx.Response(200, json=[])
        return remote.handle(request)

    app.state.manager.forge.transport = httpx.MockTransport(handle)
    return app, remote, model


@pytest.mark.parametrize("before_send", [True, False])
def test_human_takeover_during_intake(tmp_path, monkeypatch, before_send):
    """在 tmp_path 用 monkeypatch 模拟等待模型槽位或等待响应（before_send），接手后不发送或采纳旧请求。"""
    async def scenario():
        """通过真实接手接口撤销旧请求，再同步同一来源并核对 SQLite 和模型调用。"""
        app, _, model = await github_client(tmp_path, monkeypatch)
        manager = app.state.manager
        started, release = asyncio.Event(), asyncio.Event()
        analyze = model.complete_structured

        async def delayed(messages, schema):
            """收到 messages 和 schema 后阻塞到人工接手，随后返回原模型的结构化响应。"""
            started.set()
            await release.wait()
            return await analyze(messages, schema)

        @asynccontextmanager
        async def held(kind):
            """模拟 kind 对应的模型槽位不足。接手后再允许进入临界区，验证仍会检查授权。"""
            assert kind == "models"
            started.set()
            await release.wait()
            yield

        if before_send:
            monkeypatch.setattr(analysis, "capacity", held)
        else:
            monkeypatch.setattr(model, "complete_structured", delayed)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await bind(client)
            await activate(client, PROJECT + "/rules", dict(label="bug", intake=POLICY))
            job = await post(client, PROJECT + "/sync")
            try:
                await asyncio.wait_for(started.wait(), 40)
                pending = (await client.get("/api/forge")).raise_for_status().json()["pending"]
                assert len(pending) == 1 and pending[0]["stage"] == "analyzing", pending
                path = "/api/forge/pending/" + pending[0]["id"]
                body = dict(version=pending[0]["version"], action="take")
                taken = await post(client, path, body)
                assert taken["stage"] == "manual"
                assert (await client.post(path, json=body)).status_code == 409
            finally:
                release.set()
            assert (await wait(manager, job))["status"] == "completed"
            assert (await wait(manager, await post(client, PROJECT + "/sync")))["status"] == "completed"
            with manager.forge.store.transaction() as db:
                # 账号绑定辅助函数已人工导入 128 号，129 号不能被旧分析结果创建。
                assert db.execute("SELECT COUNT(*) FROM issues").fetchone()[0] == 1
                assert not rows(db, "intake_orders")
            pending = (await client.get("/api/forge")).raise_for_status().json()["pending"]
            assert len(model.reports) == int(not before_send) and len(pending) == 1
            assert pending[0]["version"] == taken["version"] and pending[0]["stage"] == "manual"

    asyncio.run(scenario())


def test_old_sync_and_delivery_cannot_borrow_new_rule(tmp_path, monkeypatch):
    """在 tmp_path 暂停调度再启用新授权，借助 monkeypatch 证明旧同步和未执行投递都不会借用新的许可。"""
    async def scenario():
        """以无授权的同步和待投递记录为起点，确认新规则不会触发额外的远端请求。"""
        app, remote, model = await github_client(tmp_path, monkeypatch)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            _, _, binding = await bind(client)
            manager.jobs.paused = True
            old = await post(client, PROJECT + "/sync")
            assert old["status"] == "queued"
            with manager.forge.store.transaction() as db:
                put(db, "external_events", "old", dict(binding=binding["version"], project="form", rule=None,
                                                        kind="issues", status="pending"))
            rule = await activate(client, PROJECT + "/rules", dict(label="bug", intake=POLICY))
            await events.dispatch(manager.forge, {})
            with manager.forge.store.transaction() as db:
                assert rows(db, "external_events")[0]["status"] == "superseded"
            # 用户取消的同步不因下一次事件扫描而复活。
            new = await post(client, PROJECT + "/sync")
            assert old["id"] != new["id"]
            with manager.forge.store.transaction() as db:
                put(db, "external_events", "new", dict(binding=binding["version"], project="form",
                    rule=rule["version"], kind="issues", status="queued", job=new["id"]))
            assert (await manager.jobs.cancel(new["id"]))["status"] == "cancelled"
            prior = list(remote.calls)
            manager.jobs.resume()
            result = await wait(manager, old)
            assert result["status"] == "failed" and result["error_code"] == "intake_changed", result
            await events.dispatch(manager.forge, {})
            with manager.forge.store.transaction() as db:
                states = {r["id"]: r["status"] for r in rows(db, "external_events")}
            assert states == {"old": "superseded", "new": "cancelled"}
            assert len(manager.jobs.list()) == 2 and remote.calls == prior and not model.reports
    asyncio.run(scenario())


def test_github_automatic_start_and_checks(tmp_path, monkeypatch):
    """在 tmp_path 通过 monkeypatch 连接离线账号，重复同步只产生一次首修和一次差分验收。"""
    async def scenario():
        """走真实 HTTP、队列和 Git 链路，校验禁止无标签、未登记的检查和自动发布。"""
        app, remote, model = await github_client(tmp_path, monkeypatch)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await bind(client)
            for body in (dict(intake=POLICY), dict(label="bug", intake=dict(POLICY, checks=["陌生指令"]))):
                assert (await client.post(PROJECT + "/rules", json=body)).status_code == 409
            await activate(client, PROJECT + "/rules", dict(label="bug", intake=POLICY))
            for _ in range(2):
                result = await wait(manager, await post(client, PROJECT + "/sync"))
                assert result["status"] == "completed", result
            options = (await client.get("/api/forge")).json()
            assert not options["pending"], options["pending"]
            book = await settle(manager, model)
            assert book["source_url"].endswith("/129") and not remote.pr
            # 待办独立于当前分页，必须使用原项目和业务单号，而非内部来源摘要。
            notices = (await client.get("/api/forge")).json()["notices"]
            targets = {(item["project"], item["source"]) for item in notices if item["issue"] == book["id"]}
            assert targets == {("form", "GitHub #129")}
            assert all(method == "GET" for method, _ in remote.calls)
            assert "editable = False" in (tmp_path / "form" / "fields.py").read_text(encoding="utf8")
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["pause", "source", "policy", "cancel"])
def test_change_blocks_unattended_start(tmp_path, monkeypatch, change):
    """把 tmp_path 的首次派发延后，用 monkeypatch 模拟 change 指定的撤权、内容更新、权限收紧或排队取消。"""
    async def scenario():
        """在事务落库后模拟调度中断，再用真实 drain 验证重入与执行前复核。"""
        app, remote, model = await github_client(tmp_path, monkeypatch)
        manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await bind(client)
            rule = await activate(client, PROJECT + "/rules", dict(label="bug", intake=POLICY))
            async with manager.forge.drain_lock:
                result = await wait(manager, await post(client, PROJECT + "/sync"))
                assert result["status"] == "completed", result
                if change == "pause":
                    await post(client, PROJECT + "/rules/pause", dict(version=rule["version"]))
                elif change == "policy":
                    manager.run_config.permission_policy.write = "deny"
                elif change == "cancel":
                    enqueue = manager.jobs.enqueue

                    async def hold(*args, **kwargs):
                        """把原始 args 与 kwargs 交给真实队列，接纳前暂停调度以便稳定取消。"""
                        manager.jobs.paused = True
                        return await enqueue(*args, **kwargs)

                    monkeypatch.setattr(manager.jobs, "enqueue", hold)
                else:
                    remote.comment = "用户改变了预期"
                recover(manager.forge)
            await asyncio.gather(orders.drain(manager.forge), orders.drain(manager.forge))
            with manager.forge.store.transaction() as db:
                order = rows(db, "intake_orders")[0]
            if change == "cancel":
                assert order["stage"] == "queued"
                assert (await manager.jobs.cancel(order["job"]))["status"] == "cancelled"
                manager.jobs.resume()
                await orders.drain(manager.forge)
                with manager.forge.store.transaction() as db:
                    assert rows(db, "intake_orders")[0]["stage"] == "done"
                assert not (manager.runs_root / order["run"] / "run.json").exists()
                assert len(model.reports) == 1
                return
            if change == "source":
                job = await wait(manager, dict(id=order["job"]))
                assert job["status"] == "failed" and job["error_code"] == "intake_changed", job
                assert not (manager.runs_root / order["run"] / "run.json").exists()
            else:
                assert order["stage"] == "blocked" and not order.get("run")
            detail = (await client.get("/api/issues/" + order["issue"])).json()
            assert detail["summary"]["group"] == "被阻塞" and detail["summary"]["intake"]["reason"]
            assert len(model.reports) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("regression, allowed", [("编辑态", 1), ("编辑态", 0), ("只读态", 1)])
def test_auto_repair_budget(tmp_path, monkeypatch, regression, allowed):
    """用 tmp_path、monkeypatch 隔离仓库与账号。regression 指首次项目回归项，allowed 为自动返修总次数。"""
    async def scenario():
        """仅首修遗漏只读态。区分项目回归先消耗额度、差分返修、禁用自动返修三条路径。"""
        app, remote, _ = await github_client(tmp_path, monkeypatch)
        manager = app.state.manager
        model = IntakeModel(check="只读态")
        manager._model_client = model
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await bind(client)
            commands = {"编辑态": "python check.py editable", "只读态": "python check.py readonly"}
            await post(client, "/api/projects/form/settings", {"python_executable": sys.executable,
                "test_command": commands[regression], "issue_auto_repair": True,
                "issue_commands": commands}, "PUT")
            policy = dict(POLICY, repairs=allowed, checks=["只读态"])
            await activate(client, PROJECT + "/rules", dict(label="bug", intake=policy))
            assert (await wait(manager, await post(client, PROJECT + "/sync")))["status"] == "completed"
            for _ in range(1200):
                await orders.drain(manager.forge)
                with manager.forge.store.transaction() as db:
                    state = rows(db, "intake_orders")
                if state and state[0]["stage"] in {"done", "blocked"}:
                    break
                await asyncio.sleep(.05)
            assert len(state) == 1 and state[0]["stage"] == "done", state
            order = state[0]
            book = manager.issue_book.get(order["issue"])
            expected_fix = bool(allowed and regression == "编辑态")
            assert len(book["runs"]) == 1 + int(expected_fix), state
            assert manager.issue_book.spent(book) == allowed
            review = manager.issues.read(UUID(order["run"]))
            assert not review["decision"] and not review["repair"]["eligible"], review
            assert review["repair"]["remaining"] == 0
            assert (review["checks"][0]["status"] == "passed") == expected_fix
            last = manager.get_run(UUID(order["run"]))
            assert last.config.limits.max_model_turns == 9 and last.config.limits.max_tool_calls == 7
            assert last.config.limits.run_timeout_seconds == 125 and "run_command" not in last.config.tools
            assert len(model.reports) == 1 and not remote.pr
    asyncio.run(scenario())


def test_tapd_questions_and_resume(tmp_path, monkeypatch):
    """通过 tmp_path 和 monkeypatch 注入只读 TAPD，验证补答、幂等、精确处理人和独立于 GitHub 的权限。"""
    async def scenario():
        """模拟两轮问答，补充只发给本地模型，不自动下载或把答案写回平台。"""
        app, server, model = issue_app(tmp_path), Assigned(), IntakeModel(True)
        manager = app.state.manager
        manager.forge.transport = httpx.MockTransport(server.handle)
        manager._model_client = model
        monkeypatch.setenv("KAZAMI_TAPD_TEAM_USER", "fixture")
        monkeypatch.setenv("KAZAMI_TAPD_TEAM_PASSWORD", "private-password")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await post(client, PROJECT + "/tapd", dict(workspace_id=server.workspace, alias="team"), "PUT")
            route = PROJECT + "/tapd-rules"
            rule = await activate(client, route, dict(owner="小李", statuses=["new"], intake=dict(mode="analyze")))
            for _ in range(2):
                result = await wait(manager, await post(client, route + "/sync", dict(version=rule["version"])))
                assert result["status"] == "completed", result
            pending = (await client.get("/api/forge")).json()["pending"]
            assert len(pending) == 1 and pending[0]["questions"] == ["哪个页面？"], pending
            assert len(model.reports) == 1
            path = "/api/forge/pending/" + pending[0]["id"]
            answer = dict(version=pending[0]["version"], text="编辑页")
            await post(client, path, answer)
            assert (await client.post(path, json=answer)).status_code == 409
            for _ in range(100):
                if not (await client.get("/api/forge")).json()["pending"]:
                    break
                await asyncio.sleep(.1)
            assert len(model.reports) == 2 and "编辑页" in model.reports[-1]
            with manager.forge.store.transaction() as db:
                books = [json.loads(r[0]) for r in db.execute("SELECT body FROM issues")]
                assert not rows(db, "intake_orders")
            assert len(books) == 1 and not books[0]["runs"] and "编辑页" in books[0]["revisions"][0]["description"]
            assert books[0]["source"].endswith(server.entry) and len(books[0]["materials"]) == 1
            assert "private-password" not in (await client.get("/api/forge")).text
    asyncio.run(scenario())
