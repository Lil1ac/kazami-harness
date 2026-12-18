"""通过队列、HTTP 和历史视图验证最小组合及真实文件工具的插件来源。"""

import asyncio

import httpx

from tests.helpers.models import configured_run
from tests.permissions.test_permissions import setup_app
from tests.web.job_helpers import submit_run
from tests.web.test_planning_api import call, finished, reply


def test_minimal_host_routes_and_run_snapshot(tmp_path, monkeypatch):
    """以 tmp_path 作真实目录，固定模型调用读取工具；验证实际工具、插件路由与两种快照。"""
    config = configured_run(tools=["read_file"], plugins={"profile": "minimal"})
    app, _, workspace = setup_app(tmp_path, monkeypatch, [
        reply(call("read_file", path="note.txt")), reply(text="已读取"),
    ], config=config)
    (workspace / "note.txt").write_text("插件运行证据", encoding="utf-8")

    async def scenario():
        """运行已建立的 app 并等待离线模型结束，返回 None；历史读取不会执行工具。"""
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                options = (await client.get("/api/options")).json()
                assert options["composition"]["profile"] == "minimal"
                assert "host.web" in {row["id"] for row in options["composition"]["plugins"]}
                assert any(row["id"] == "read_file" and row["plugin"] == "tools.files" for row in options["tool_catalog"])
                assert options["skills"] == options["mcp_tools"] == []
                assert (await client.get("/api/skills")).status_code == 404
                view = await finished(client, await submit_run(client, json={"workspace_id": "files", "prompt": "读取笔记"}))
                assert view["result"]["execution_status"] == "completed", view["result"]
                assert view["tool_sources"]["read_file"] == "tools.files"
                assert "run_command" not in view["tool_sources"]
                assert "host.web" not in {row["id"] for row in view["composition"]["plugins"]}
                events = (await client.get(f"/api/runs/{view['run_id']}/events")).json()["items"]
                assert any(item["type"] == "tool_result" and "插件运行证据" in str(item["payload"]) for item in events)

    asyncio.run(scenario())
