"""用真实数据库和项目配合本地 HTTP 替身，验证 TAPD 只读导入的权限和版本。"""

import asyncio
import base64
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from agent_harness.composition import resolve
from agent_harness.forge.tapd import TapdClient, parse_item
from agent_harness.work.tasks import TaskError
from tests.helpers.models import configured_run

from tests.web.test_issue_api import issue_app
from tests.web.test_issue_standard import standard_request
from tests.web.job_helpers import submit_run
from tests.web.test_projects import finished


class TapdServer:
    """按官方响应结构提供一条缺陷、一条评论和附件，拒绝写入动作及跨域凭据。"""

    def __init__(self):
        """初始化可由用例变更的外部版本、签名临时链接和请求记录。"""
        self.workspace = "10104801"  # 仅允许本项目。
        self.entry = "1010104801074085199"  # 长编号用字符串保持精度。
        self.text = "只读态异常"  # 修改后应使旧预览失效。
        self.download = "https://file.tapd.cn/preview?token=TEMPORARY_LINK"  # 仅附件下载阶段可见。
        self.calls = []  # 记录请求路径，不保存任何认证头。

    def handle(self, request: httpx.Request) -> httpx.Response:
        """核对 request 的身份和项目，再返回本地响应。除模拟文件下载外仅允许访问固定 TAPD API。"""
        assert request.method == "GET"
        self.calls.append(request.url.path)
        if request.url.host == "file.tapd.cn":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=b"inventory was not restored")
        assert request.url.host == "api.tapd.cn"
        expected = base64.b64encode(b"fixture:private-password").decode()
        assert request.headers["authorization"] == "Basic " + expected
        params = request.url.params
        assert params["workspace_id"] == "10104801"
        attachment = {"workspace_id": self.workspace, "entry_id": self.entry, "id": "456",
                      "filename": "report.log", "content_type": "text/plain", "type": "bug"}
        if request.url.path == "/workspaces/get_workspace_info":
            data = {"Workspace": {"id": self.workspace, "name": "表单", "status": "normal"}}
        elif request.url.path in ("/bugs", "/stories", "/tasks"):
            assert params["id"] == self.entry
            kind = {"/bugs": "Bug", "/stories": "Story", "/tasks": "Task"}[request.url.path]
            data = [{kind: {"id": self.entry, "workspace_id": self.workspace, "title": "取消订单", "name": "订单",
                            "description": "<p>库存 &amp; 数量</p><script>bad()</script>\npassword: PRIVATE"}}]
        elif request.url.path == "/comments":
            assert params["entry_id"] == self.entry and params["entry_type"] in ("bug|bug_remark", "stories", "tasks")
            data = [{"Comment": {"id": "88", "workspace_id": self.workspace, "entry_id": self.entry,
                                 "entry_type": params["entry_type"].split("|")[0], "description": self.text, "author": "李"}}]
        elif request.url.path == "/attachments":
            assert params["entry_id"] == self.entry
            data = [{"Attachment": attachment}]
        elif request.url.path == "/attachments/down":
            assert params["id"] == "456"
            data = {"Attachment": {**attachment, "download_url": self.download}}
        else:
            raise AssertionError(request.url.path)
        return httpx.Response(200, json={"status": 1, "data": data, "info": "success"})


def test_tapd_import_is_scoped_and_idempotent(tmp_path: Path, monkeypatch) -> None:
    """在 tmp_path 建立临时项目，monkeypatch 仅向宿主提供模拟凭据，验证预览、撤权和原子落库。"""
    async def scenario():
        """走页面共用的 HTTP 协议，不连接任何外部服务。"""
        app = issue_app(tmp_path)
        server = TapdServer()
        app.state.manager.forge.transport = httpx.MockTransport(server.handle)
        monkeypatch.setenv("KAZAMI_TAPD_TEAM_USER", "fixture")
        monkeypatch.setenv("KAZAMI_TAPD_TEAM_PASSWORD", "private-password")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            project = "/api/forge/projects/form"
            config = {"workspace_id": server.workspace, "alias": "team"}
            response = await client.put(project + "/tapd", json=config)
            assert response.status_code == 200, response.text
            assert response.json()["name"] == "表单" and "private-password" not in response.text
            assert (await client.get("/api/forge")).json()["tapd"][0]["workspace_id"] == server.workspace
            item = {"source": "tapd", "url": f"https://www.tapd.cn/{server.workspace}/bugtrace/bugs/view/{server.entry}"}
            endpoint = project + "/import"
            preview = await client.post(endpoint, json=item)
            assert preview.status_code == 200, preview.text
            info = preview.json()
            assert info["title"] == "取消订单" and "库存 & 数量" in info["body"]
            assert "PRIVATE" not in preview.text and "bad()" not in preview.text
            assert info["attachments"][0]["filename"] == "report.log" and info["comments"][0]["body"] == server.text
            assert "/attachments/down" not in server.calls and not (await client.get("/api/issues")).json()["items"]
            confirm = {**item, "version": info["version"], "draft": standard_request()["issue"], "attachments": ["456"]}
            server.text = "更新评论"
            assert (await client.post(endpoint, json=confirm)).status_code == 409
            server.text = "只读态异常"
            valid = server.download
            server.download = "https://file.tapd.cn.invalid.example/steal"
            assert (await client.post(endpoint, json=confirm)).status_code == 409
            assert not (await client.get("/api/issues")).json()["items"]
            server.download = valid
            result = await client.post(endpoint, json=confirm)
            assert result.status_code == 200, result.text
            assert (await client.post(endpoint, json=item)).json() == result.json()
            book = await client.get("/api/issues/" + result.json()["issue"])
            assert not any(secret in book.text for secret in ("TEMPORARY_LINK", "private-password", "PRIVATE"))
            value = book.json()
            assert value["source"] == "tapd:10104801:bug:" + server.entry
            # 新版详情地址应精确定位同一条已导入工单，查询不需要访问 TAPD。
            prior = list(server.calls)
            query = await client.post("/api/assistant/query", json={
                "message": "查询 https://tapd.cn/tapd_fe/10104801/bug/detail/" + server.entry})
            assert query.json()["total"] == 1 and query.json()["items"][0]["id"] == value["id"]
            assert server.calls == prior
            ready = (await client.get("/api/issues", params={"stage": "待修复", "q": server.entry})).json()
            assert ready["total"] == 1 and ready["items"][0]["stage"] == "待修复"
            assert ready["items"][0]["source"] == "TAPD 缺陷 #" + server.entry
            for explicit in (item["url"], "https://www.tapd.cn/tapd_fe/10104801/bug/detail/" + server.entry,
                             "工单号 " + server.entry):
                lookup = await client.post("/api/issue-routing/preview", json={"message": "查询进度 " + explicit})
                assert lookup.json()["action"] == "status", lookup.text
                assert lookup.json()["matches"][0]["id"] == value["id"]
            conflict = await client.post("/api/issue-routing/preview", json={
                "message": "请修复 " + item["url"].replace("/10104801/", "/20000000/"), "issue_id": value["id"],
            })
            assert conflict.json()["target"] is None
            assert not value["runs"] and len(value["materials"]) == 2
            assert not any(m["share"] for m in value["materials"])
            assert server.calls.count("/preview") == 1
            assert (await client.delete(project + "/tapd")).status_code == 200
            assert (await client.post(endpoint, json=item)).status_code == 409
            assert (await client.get("/api/issues/" + value["id"])).status_code == 200
            # 解绑不能清除本地工单。之后的首次修复只能读取已核对正文，不能连带发送未授权的材料。
            prior = list(server.calls)
            body = {**standard_request(), "issue_id": value["id"], "base_ref": value["base_commit"],
                    "prompt": value["revisions"][-1]["description"]}
            started = await submit_run(client, json=body)
            assert started.status_code == 202, started.text
            run = await finished(client, started.json()["run_id"])
            assert run["issue"]["id"] == value["id"] and run["result"]["execution_status"] == "completed"
            task = app.state.manager._read_history(UUID(run["run_id"])).manifest.task
            prompt = task.user_content()
            assert "报告原文" in prompt and "库存 & 数量" in prompt
            assert not any(text in prompt for text in ("只读态异常", "inventory was not restored", "PRIVATE", "report.log"))
            assert server.calls == prior
            report = (await client.get("/api/runs/" + run["run_id"] + "/issue/report")).json()
            assert report["mode"] == "standard" and report["requires_ack"] and report["can_approve"]
    asyncio.run(scenario())


def test_tapd_native_credentials_rotate_only_after_verification(tmp_path: Path) -> None:
    """在 tmp_path 通过桌面桥替身核对密钥生命周期、失败重绑与精确撤销，不调用用户密钥库。"""
    class CredentialBridge:
        """提供与桌面私有通道一致的写入、读取和删除动作，只在测试内存中保留模拟凭据。"""

        def __init__(self):
            """创建本用例专属的空密文槽位表。"""
            self.values = {}  # 键为随机别名，值为仅桌面端可见的序列化凭据。

        async def request(self, action, data):
            """按 action 读写 data 指定的凭据槽，读取返回原值，删除和覆盖返回 None。"""
            key = data["key"]
            assert key.startswith("t") and len(key) <= 32
            if action == "forge.credential.read":
                return self.values[key]
            assert action == "forge.credential.write"
            if data["secret"]:
                self.values[key] = data["secret"]
            else:
                self.values.pop(key)

    async def scenario():
        """在本地应用上先绑定账号密码，再尝试失败和成功的令牌替换，最终撤销。"""
        server, bridge = TapdServer(), CredentialBridge()

        def handle(request: httpx.Request) -> httpx.Response:
            """按 request 的模拟令牌决定认证结果，读取工单的基本认证走通用夹具。"""
            header = request.headers["authorization"]
            if header == "Bearer unusable":
                return httpx.Response(401)
            if header == "Bearer replacement":
                assert request.url.path == "/workspaces/get_workspace_info"
                return httpx.Response(200, json={"status": 1, "data": {"Workspace": {"id": server.workspace}}})
            return server.handle(request)

        app = issue_app(tmp_path)
        app.state.manager.forge.native = bridge
        app.state.manager.forge.transport = httpx.MockTransport(handle)
        path = "/api/forge/projects/form/tapd"
        config = {"workspace_id": server.workspace, "alias": "team"}
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            saved = await client.put(path, json={**config, "username": "fixture", "password": "private-password"})
            assert saved.status_code == 200 and "private-password" not in saved.text
            old = dict(bridge.values)
            assert len(old) == 1
            failed = await client.put(path, json={**config, "token": "unusable"})
            assert failed.status_code == 409 and "unusable" not in failed.text and bridge.values == old
            preview = await client.post("/api/forge/projects/form/import", json={"source": "tapd", "url": server.entry})
            assert preview.status_code == 200 and "private-password" not in preview.text
            changed = await client.put(path, json={**config, "token": "replacement"})
            assert changed.status_code == 200 and "replacement" not in changed.text
            assert len(bridge.values) == 1 and not bridge.values.keys() & old.keys()
            public = (await client.get("/api/forge")).text
            assert not any(secret in public for secret in ("replacement", "private-password", *bridge.values, *old))
            assert (await client.delete(path)).status_code == 200
            assert not bridge.values
    asyncio.run(scenario())


def test_tapd_sources_are_host_only() -> None:
    """验证 TAPD 和 GitHub 插件可分别在 Web 与桌面停用，普通运行和评测均不获得外部来源。"""
    for host in ("web", "desktop"):
        for disabled, enabled in (("github", "tapd"), ("tapd", "github")):
            config = configured_run(plugins={"disable": ["forge." + disabled]})
            plan = resolve(config, host)
            assert plan.has_service("issue.source." + enabled)
            assert not plan.has_service("issue.source." + disabled)
            for local in ("run", "evaluation"):
                plain = resolve(config, local)
                assert not any(plain.has_service("issue.source." + source) for source in ("github", "tapd"))


@pytest.mark.parametrize("kind,path", [("story", "prong/stories/view"), ("task", "prong/tasks/view")])
def test_tapd_business_types(kind: str, path: str) -> None:
    """核对 kind 指定的需求或任务接口和详情 path，必须拒绝被移到另一空间的响应。"""
    async def scenario():
        """对同一离线接口先读取合法页面，再模拟服务器返回跨项目数据。"""
        server = TapdServer()
        api = TapdClient(server.workspace, ["fixture", "private-password"], httpx.MockTransport(server.handle))
        url = "https://www.tapd.cn/" + server.workspace + "/" + path + "/" + server.entry
        assert parse_item(server.workspace, url, "bug") == (kind, server.entry)
        info, _ = await api.fetch(kind, server.entry)
        assert info["title"] == "订单" and info["item_type"] == kind
        server.workspace = "909090"
        with pytest.raises(TaskError, match="工单归属"):
            await api.fetch(kind, server.entry)
    asyncio.run(scenario())


def test_tapd_oauth_and_redirect_rejection() -> None:
    """令牌只发往 API，重定向拒绝且错误内容不含远端响应和密钥。"""
    def reply(request: httpx.Request) -> httpx.Response:
        """核对 request 中的 Bearer 凭据后，返回不可跟随的模拟跳转。"""
        assert request.url.host == "api.tapd.cn" and request.headers["authorization"] == "Bearer fixture-test-only"
        return httpx.Response(302, headers={"Location": "https://invalid.example/secret"})

    api = TapdClient("1234", ["fixture-test-only"], httpx.MockTransport(reply))
    with pytest.raises(TaskError) as caught:
        asyncio.run(api.verify())
    assert caught.value.code == "tapd_access" and "secret" not in str(caught.value)
    assert "fixture-test-only" not in str(caught.value)
