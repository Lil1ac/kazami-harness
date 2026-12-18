"""通过同源 HTTP 验证工单版本、真实 Git 对照、退回续轮和采纳门槛。"""

import asyncio
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx

from agent_harness.projects import ProjectPreset
from agent_harness.providers.base import ModelResponse, ToolCall
from agent_harness.schemas import PluginSelection
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig
from agent_harness.work.tasks import TaskError
from tests.helpers.permissions import trusted_config
from tests.web.job_helpers import submit_followup, submit_run
from tests.web.test_integrations_api import action, integration_finished
from tests.web.test_projects import finished, git


class RepairModel:
    """离线修复两个显示状态，只有收到真实退回意见才修复只读字段。"""

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """根据 messages 最新用户输入发起一次真实文件写入，随后返回完成；tools 为宿主提供的工具说明。"""
        last = max(index for index, message in enumerate(messages) if message["role"] == "user")
        if any(message["role"] == "tool" for message in messages[last + 1:]):
            return ModelResponse(message={"role": "assistant", "content": "已修改显示逻辑，请核对两个状态。"},
                                 tool_calls=[], finish_reason="stop", response_model="offline-issue")
        corrected = "上一版退回意见" in messages[last]["content"]
        args = json.dumps({"path": "fields.py", "overwrite": True, "content": f"editable = True\nreadonly = {corrected}\n"})
        call = ToolCall(uuid4().hex, "write_file", args)
        return ModelResponse(
            message={"role": "assistant", "content": None, "tool_calls": [
                {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": args}},
            ]}, tool_calls=[call], finish_reason="tool_calls", response_model="offline-issue",
        )


def issue_app(root: Path):
    """创建或重开 root 中的隔离 Git 夹具，返回桌面与浏览器共用的真实应用；只替换模型。"""
    source = root / "form"
    if not source.exists():
        source.mkdir(parents=True)
        (source / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (source / "fields.py").write_text("editable = False\nreadonly = False\n", encoding="utf-8")
        (source / "check.py").write_text(
            "import sys, fields\nvalue = getattr(fields, sys.argv[1])\nprint(sys.argv[1], value)\nassert value\n",
            encoding="utf-8",
        )
        git(source, "init", "-q")
        git(source, "add", ".")
        git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "base")
    project = ProjectPreset(id="form", path=source, label="表单显示", python_executable=sys.executable,
                            issue_argv={"编辑态": ["python", "check.py", "editable"], "只读态": ["python", "check.py", "readonly"]})
    config = WebConfig(project_dir=root, frontend_dist=Path(__file__).resolve().parents[2] / "frontend/dist",
                       worktrees_root=root / "trees", projects=[project])
    app = create_app(config, trusted_config(local=True, tools=["read_file", "write_file", "search_files"]),
                     root / "runs", model_client=RepairModel())
    return app


def issue_request() -> dict:
    """生成独立的两条件请求，供每个用例自行修订而不污染其他测试。"""
    return {
        "prompt": "修复后台中文显示", "project_id": "form", "execution_mode": "isolated",
        "issue": {"verification_mode": "strict", "actual": "中文转义", "expected": "直接展示中文", "steps": "打开后台",
                  "criteria": [{"id": "a", "text": "编辑状态正常", "checks": ["编辑态"]},
                               {"id": "b", "text": "两种状态显示一致", "checks": ["编辑态", "只读态"]}]},
    }


def test_issue_return_repair_approval_and_integration(tmp_path: Path):
    """在 tmp_path 运行独立事件循环，验证两版工单及实际采纳。"""
    asyncio.run(_repair_and_integrate(tmp_path))


async def _repair_and_integrate(tmp_path: Path):
    """在 tmp_path 中从部分修复退回至第二版，验证旧轮只读、批准与实际写回分离，以及重启后证据。"""
    app = issue_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        settings = {"python_executable": sys.executable, "search_provider": "python",
                    "test_command": "python check.py editable",
                    "issue_commands": {"编辑态": "python check.py editable", "只读态": "python check.py readonly"}}
        saved = await client.put("/api/projects/form/settings", json=settings)
        assert saved.status_code == 200, saved.text
        assert saved.json()["issue_commands"] == settings["issue_commands"]
        body = issue_request()
        body["issue"].update(affected_version="表单 1.2", constraints="保持原有字段名称")
        created = await submit_run(client, json=body)
        assert created.status_code == 202, created.text
        first = await finished(client, created.json()["run_id"])
        assert first["composition"]["services"]["workspace.search"] == "search.python"
        assert first["issue"]["revision"] == 1 and first["result"]["verification"]["status"] == "passed"
        assert first["issue"]["affected_version"] == "表单 1.2" and first["issue"]["constraints"] == "保持原有字段名称"
        summary = (await client.get("/api/conversations")).json()["items"][0]
        assert summary["latest"]["issue"] is True and summary["title"] == "中文转义"
        path = "/api/runs/" + first["run_id"]
        request = {"version": 0, "request_id": str(uuid4())}
        evidence = await client.post(path + "/issue/checks", json=request)
        assert evidence.status_code == 200, evidence.text
        state = evidence.json()
        assert [(row["criterion_id"], row["check"], row["status"]) for row in state["checks"]] == [
            ("a", "编辑态", "passed"), ("b", "编辑态", "passed"), ("b", "只读态", "failed"),
        ]
        assert (await client.post(path + "/issue/checks", json=request)).json() == state
        approve = {"decision": "approve", "version": state["version"]}
        assert (await client.post(path + "/issue/decision", json=approve)).status_code == 409
        target = {"request_id": str(uuid4()), "target_id": "form"}
        assert (await client.post(path + "/integrations", json=target)).status_code == 409
        returned = await client.post(path + "/issue/decision", json={
            "decision": "return", "version": state["version"], "note": "补齐只读状态",
        })
        assert returned.status_code == 200, returned.text
        # 旧请求重发仍取当时的验收响应，不能覆盖较新的人工决定。
        assert (await client.post(path + "/issue/checks", json=request)).json() == state
        assert (await client.get(path + "/issue")).json()["decision"] == "return"
        assert (await client.post(path + "/issue/decision", json=approve)).status_code == 409
        body["issue"]["steps"] = "分别打开只读和编辑状态"
        followup = await submit_followup(client, path, json={
            "request_id": str(uuid4()), "prompt": "按意见再修一次", "issue": body["issue"],
        })
        assert followup.status_code == 202, followup.text
        second = await finished(client, followup.json()["run_id"])
        assert second["issue"]["id"] == first["issue"]["id"] and second["issue"]["revision"] == 2
        assert second["composition"]["services"]["workspace.search"] == "search.python"
        stale = {"version": returned.json()["version"], "request_id": str(uuid4())}
        assert (await client.post(path + "/issue/checks", json=stale)).status_code == 409
        path = "/api/runs/" + second["run_id"]
        assert (await client.get(path + "/issue")).json()["checks"] == []
        evidence = await client.post(path + "/issue/checks", json={"version": 0, "request_id": str(uuid4())})
        assert evidence.status_code == 200, evidence.text
        state = evidence.json()
        assert [row["status"] for row in state["checks"]] == ["passed", "passed", "passed"], state
        assert second["result"]["verification"]["code_after"] == state["candidate_digest"]
        assert second["result"]["verification"]["code_before"] == state["candidate_digest"]
        changed = await client.put("/api/projects/form/settings", json={**settings, "test_command": "python check.py readonly"})
        assert changed.status_code == 200
        invalid = await client.post(path + "/issue/decision", json={"version": state["version"], "decision": "approve"})
        assert invalid.status_code == 409 and invalid.json()["error"]["code"] == "issue_settings_changed"
        assert (await client.put("/api/projects/form/settings", json=settings)).status_code == 200
        approval = await client.post(path + "/issue/decision", json={"version": state["version"], "decision": "approve"})
        assert approval.status_code == 200, approval.text
        source = tmp_path / "form" / "fields.py"
        assert "readonly = False" in source.read_text()
        response = await client.post(path + "/integrations", json=target)
        assert response.status_code == 202, response.text
        value = await integration_finished(client, target["request_id"])
        for operation in ("check_candidate", "apply", "check_target"):
            result = await action(client, value, operation)
            assert result.status_code == 202, result.text
            value = await integration_finished(client, value["id"])
        assert value["status"] == "applied" and "readonly = True" in source.read_text()
    reopened = issue_app(tmp_path)
    async with reopened.router.lifespan_context(reopened), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=reopened), base_url="http://localhost",
    ) as client:
        history = (await client.get(path + "/issue")).json()
        assert history["decision"] == "approve" and history["patch_sha256"] == state["patch_sha256"]


def test_issue_input_permissions_and_failed_check_retry(tmp_path: Path, monkeypatch):
    """在 tmp_path 运行真实服务，用 monkeypatch 控制失败点并核对重试。"""
    asyncio.run(_failed_check_retry(tmp_path, monkeypatch))


async def _failed_check_retry(tmp_path: Path, monkeypatch):
    """用 tmp_path 的真实接口验证输入约束、项目权限及同号重试，monkeypatch 模拟准备失败。"""
    app = issue_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        body = issue_request()
        assert (await submit_run(client, json={**body, "execution_mode": "local"})).status_code == 422
        body["issue"]["criteria"][0]["checks"] = ["未登记"]
        assert (await submit_run(client, json=body)).status_code == 409
        body["issue"]["criteria"][0]["id"] = "b"
        assert (await submit_run(client, json=body)).status_code == 422
        response = await submit_run(client, json=issue_request())
        assert response.status_code == 202, response.text
        view = await finished(client, response.json()["run_id"])
        path = "/api/runs/" + view["run_id"] + "/issue"
        manager = app.state.manager
        manager.run_config.plugins = PluginSelection(disable=["search.python"])
        conflict = await client.put("/api/projects/form/settings", json={"search_provider": "python"})
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "project_search_unavailable"
        assert manager.catalog.project_presets()[0].search_provider is None
        manager.run_config.plugins = PluginSelection()
        request = {"version": 0, "request_id": str(uuid4())}
        manager.run_config.permission_policy.verification = "deny"
        assert (await client.post(path + "/checks", json=request)).status_code == 409
        assert (await client.get(path)).json()["version"] == 0
        manager.run_config.permission_policy.verification = "ask"
        calls = []

        async def unavailable(*args, docker_image):
            """记录 args 及可选镜像 docker_image 并模拟快照失效，用于核对同编号不会再次执行。"""
            assert docker_image is None
            calls.append(args)
            raise TaskError("issue_snapshot_unavailable", "候选快照不可用")

        monkeypatch.setattr("agent_harness.web.issues.run_issue_checks", unavailable)
        for _ in range(2):
            failed = await client.post(path + "/checks", json=request)
            assert failed.status_code == 409 and failed.json()["error"]["code"] == "issue_snapshot_unavailable"
        assert len(calls) == 1
        assert (await client.get(path)).json()["error"] == "候选快照不可用"

        entered = asyncio.Event()

        async def suspended(*args, docker_image):
            """收到已确认的 args 和镜像 docker_image 后报告进入执行，等待正常关停信号。"""
            assert docker_image is None
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("agent_harness.web.issues.run_issue_checks", suspended)
        next_request = {"version": 2, "request_id": str(uuid4())}
        active = asyncio.create_task(client.post(path + "/checks", json=next_request))
        await asyncio.wait_for(entered.wait(), timeout=10)
        running = (await client.get(path)).json()
        assert running["checking"] and not running["error"] and running["version"] == 3
        await manager.issues.shutdown()
        await asyncio.gather(active, return_exceptions=True)
        interrupted = (await client.get(path)).json()
        assert not interrupted["checking"] and interrupted["error_code"] == "issue_interrupted"
        retry = await client.post(path + "/checks", json=next_request)
        assert retry.status_code == 409 and retry.json()["error"]["code"] == "issue_interrupted"
        assert not manager._workspace_actions
