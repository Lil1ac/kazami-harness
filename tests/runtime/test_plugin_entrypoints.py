"""通过公开 CLI、Web 和评测入口核验替换模型工厂、执行循环以及实际工具回执。"""

import asyncio
from contextlib import asynccontextmanager
import json
from uuid import uuid4

import httpx

from agent_harness.cli import main
from agent_harness.composition import use_plugins
from agent_harness.config import load_config
from agent_harness.evaluation.engine import read_report
from agent_harness.runtime.agent import next_candidate
from agent_harness.runtime.contributions import runtime_plugin
from agent_harness.storage.runs import RunStore
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig, WebWorkspace
from tests.evaluation.test_evaluation import Writer, suite_file
from tests.web.test_jobs_api import wait_job


def test_same_plugin_task_through_cli_web_and_evaluation(tmp_path, capsys):
    """同一组合依次走三个入口，核对文件内容、每段模型与工具次数、提供者以及报告归因。"""
    roots = []
    calls = []
    plugin_id = "fixture.entry"

    @asynccontextmanager
    async def model(config, key, **hooks):
        """按各入口冻结的 config 打开、关闭离线写文件客户端，每个试次独享一个实例。"""
        calls.append("open")
        try:
            yield Writer()
        finally:
            calls.append("close")

    async def loop(driver):
        """由被测入口注入 driver，转交受管模型请求与工具执行，返回候选答复。"""
        calls.append("loop")
        return await next_candidate(driver)

    plugin = runtime_plugin(plugin_id, services={"agent.loop": loop, "model.factory": model})
    file = tmp_path / "harness.toml"
    file.write_text('tools=["write_file"]\n[plugins]\nprofile="minimal"\ndisable=["runtime.loop","model.chat"]\n'
                    'enable=["fixture.entry"]\n[custom_providers.custom-offline]\nname="回放"\n'
                    'base_url="http://127.0.0.1:1/v1"\nauth="none"\ndefault_model="fixture"\n', encoding="utf-8")
    case = suite_file(tmp_path / "suite")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = "将result.txt写为ok。"

    async def web():
        """提交真实作业并等待运行视图；返回该轮 Run 编号，模型通过宿主 Profile 创建。"""
        config = WebConfig(project_dir=tmp_path, frontend_dist=tmp_path / "dist", worktrees_root=tmp_path / "trees",
                           workspaces=[WebWorkspace(id="sample", label="示例", path=workspace)])
        app = create_app(config, load_config(file), tmp_path / "web")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            result = await client.post("/api/jobs", json={"request_id": str(uuid4()), "create": {
                "workspace_id": "sample", "prompt": prompt}})
            assert result.status_code == 202, result.text
            job = await wait_job(client, result.json()["id"])
            assert job["status"] == "completed"
            view = (await client.get(f"/api/runs/{job['run_id']}")).json()
            assert view["tool_sources"]["write_file"] == "tools.files"
            return job["run_id"]

    with use_plugins(plugin):
        assert main(["run", "--task", prompt, "--workspace", str(workspace), "--config", str(file),
                     "--runs-dir", str(tmp_path / "cli"), "--json"]) == 3  # 无独立验收器的正常 CLI 退出码。
        roots.append((tmp_path / "cli", json.loads(capsys.readouterr().out)["run_id"]))
        assert (workspace / "result.txt").read_text() == "ok"
        (workspace / "result.txt").write_text("bad")
        roots.append((tmp_path / "web", asyncio.run(web())))
        assert (workspace / "result.txt").read_text() == "ok"
        args = ["eval", "--suite", str(case), "--config", str(file),
                "--work-dir", str(tmp_path / "work"), "--runs-dir", str(tmp_path / "eval")]
        # 显式不兼容的分组必须在首题之前失败，不开模型、不留下半批次。
        assert main([*args, "--groups", "off", "hybrid"]) != 0
        assert "read_context" in capsys.readouterr().err and not (tmp_path / "eval").exists()
        assert main(args) == 0
        report = read_report(tmp_path / "eval", json.loads(capsys.readouterr().out)["id"])
        assert report["mode"] == "plugin_model" and report["model_source"] == plugin_id
        assert len(report["trials"]) == 2 and all(row["success"] for row in report["trials"])
        roots.extend((tmp_path / "eval", row["run_id"]) for row in report["trials"])

    assert calls == ["open", "loop", "close"] * len(roots)
    for root, identifier in roots:
        history = RunStore.read(root, identifier)
        assert history.manifest.composition["services"]["model.factory"] == plugin_id
        assert history.manifest.composition["services"]["agent.loop"] == plugin_id
        assert (history.result.model_turns, history.result.tool_calls) == (2, 1)
