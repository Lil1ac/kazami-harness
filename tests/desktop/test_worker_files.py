"""核对 Electron 连接远程节点时的私有登录态、附件白名单、完整性和本机保存。"""

import asyncio
import secrets
from pathlib import Path
from uuid import uuid4

import httpx

from agent_harness.desktop.host import DesktopHost
from agent_harness.desktop.storage import PreferenceStore
from agent_harness.web.config import WebConfig
from agent_harness.web.gateway import Target, create_gateway


def test_gateway_desktop_attachments(tmp_path, monkeypatch):
    """用 tmp_path 记录本机操作，monkeypatch 隔离节点凭据；拒绝转发原生路径和不完整的附件。"""
    class Native:
        """只记录受控下载，不访问真实的用户下载目录。"""

        async def request(self, method, params):
            """验证 method 和 params 仅包含已核对的副本、固定目标，返回测试文件名和路径。"""
            assert method == "file.download"
            source = Path(params["source"])
            assert source.parent.parent == tmp_path
            assert source.name == identifier + ".patch" and source.read_bytes() == b"diff"
            assert params["directory"] == str(host.store.value.downloads_directory)
            downloaded.append(source)
            return {"filename": source.name, "path": str(tmp_path / source.name)}

    identifier = str(uuid4())
    downloaded, visits = [], []
    host = DesktopHost(PreferenceStore(tmp_path), Native(), secrets.token_urlsafe(32))
    monkeypatch.setenv("KAZAMI_WORKER_TOKEN", secrets.token_urlsafe(40))
    target = Target.load("https://node.invalid", "ci")
    url = f"/api/runs/{identifier}/patch"

    def handle(request):
        """模拟节点受权请求 request。首次返回有效补丁，第二次实际数据不足，第三次返回错误地址。"""
        assert request.url.host == "node.invalid" and request.url.path == url
        assert request.headers["authorization"] == "Bearer " + target.token and "cookie" not in request.headers
        visits.append(url)
        if len(visits) > 2:
            return httpx.Response(302, headers={"location": "https://blocked.invalid"})
        return httpx.Response(200, content=b"diff", headers={
            "content-length": "4" if len(visits) == 1 else "9",
            "content-disposition": 'attachment; filename="../../ignored.exe"',
        })

    async def scenario():
        """走真实网关协议，拒绝无会话、任意目标和本机文件定位，失败后没有临时副本。"""
        config = WebConfig(project_dir=tmp_path, worktrees_root=tmp_path / "trees", frontend_dist=tmp_path / "site")
        app = create_gateway(config, target, desktop=host, transport=httpx.MockTransport(handle))
        path = "/api/desktop/download"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            assert (await client.post(path, json=dict(url=url))).status_code == 403
            client.cookies.set("harness_desktop", host.token)
            for invalid in ("file:///source", "//other.invalid/" + url, "https://bad.invalid" + url,
                            url + "?preview=1", "/api/jobs", url.replace("patch", "artifacts")):
                assert (await client.post(path, json=dict(url=invalid))).status_code == 422
            assert not visits
            success = await client.post(path, json=dict(url=url))
            assert success.status_code == 200, success.text
            assert success.json()["filename"] == identifier + ".patch"
            assert (await client.post(path, json=dict(url=url))).status_code == 422
            assert (await client.post(path, json=dict(url=url))).status_code == 422
            assert (await client.post("/api/desktop/reveal", json=dict(url=url))).status_code == 403
            assert (await client.post("/api/desktop/external", json=dict(url="file:///local"))).status_code == 400
        assert len(visits) == 3 and len(downloaded) == 1
        assert not downloaded[0].exists() and not list(tmp_path.iterdir())
    asyncio.run(scenario())
