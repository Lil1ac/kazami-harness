"""验证第二轮工单中心、固定源码、审阅阻塞与返修预算，使用临时 Git 仓库和离线模型。"""

import asyncio
import json
import sys
from uuid import uuid4

import httpx

from agent_harness.providers.base import ModelResponse
from tests.web.job_helpers import submit_followup, submit_run
from tests.web.test_issue_api import issue_app, issue_request
from tests.web.test_projects import finished, git


def test_issue_workbench(tmp_path):
    """在 tmp_path 中从独立工单开始，验证调查与修复使用同一固定版本。"""
    asyncio.run(workbench(tmp_path))


async def workbench(root):
    """在 root 临时仓库运行完整前后端协议，检查权限、锚点、证据、版本和阻塞行为。"""
    app = issue_app(root)
    source = root / "form"
    (source / "helpers.py").write_text("def render():\n    return 1\n", encoding="utf-8")
    (source / "test_show.py").write_text("from helpers import render as show\ndef test_form():\n    show()\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "fixture")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        options = {"python_executable": sys.executable, "search_provider": "python",
                   "test_command": "python check.py editable", "issue_repeat_limit": 2, "issue_auto_repair": False,
                   "issue_commands": {"编辑态": "python check.py editable", "只读态": "python check.py readonly"}}
        response = await client.put("/api/projects/form/settings", json=options)
        assert response.status_code == 200, response.text
        request = issue_request()
        body = {"draft": request["issue"], "description": request["prompt"], "project_id": "form", "source": "bug-17"}
        response = await client.post("/api/issues", json=body)
        assert response.status_code == 200, response.text
        value = response.json()
        path = "/api/issues/" + value["id"]
        assert (await client.post("/api/issues", json=body)).json()["id"] == value["id"]
        other = (await client.post("/api/issues", json={**body, "source": "bug-18"})).json()
        assert (await client.get(path)).json()["related"][0]["id"] == other["id"]

        async def change(suffix, **data):
            """向 suffix 提交 data 并刷新乐观并发版本，失败输出原始受控响应。"""
            nonlocal value
            result = await client.post(path + "/" + suffix, json={"version": value["version"], **data})
            assert result.status_code == 200, result.text
            value = result.json()
            return value

        await change("relations", target=other["id"], kind="related")
        await change("materials", name="原始日志", kind="log", text="Trace fields.py:2\nAuthorization: Bearer SECRETSECRET")
        material = value["materials"][0]
        assert "SECRETSECRET" not in material["preview"] and material["locations"]
        assert "SECRETSECRET" in (await client.get(path + "/materials/" + material["id"])).text
        await change("investigations", project_id="form", query="render", mode="callers", share=True)
        item = value["investigations"][0]
        assert item["hits"][0]["path"] == "test_show.py" and item["hits"][0]["line"] == 3
        assert "show()" in (await client.get(path + "/source/" + item["id"] + "/0")).text
        await change("investigations", project_id="form", query="render", mode="definition")
        assert value["investigations"][-1]["cached"] >= 2
        index = "/api/projects/form/issue-index"
        assert (await client.get(index)).json()["provider"] == "search.python"
        assert (await client.delete(index)).json()["cached"] == 0
        # 第二个仓库提供同名符号，调查只能增加引用，不切换修复目标。
        manager = app.state.manager
        extra = root / "viewer"
        extra.mkdir()
        (extra / "view.py").write_text("def render():\n    return 42\n", encoding="utf-8")
        git(extra, "init", "-q")
        git(extra, "add", ".")
        git(extra, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "other")
        project = manager.catalog.create(manager.catalog.select_directory(extra)["selection_id"], "只读调查")
        await change("investigations", project_id=project, query="render")
        external = value["investigations"][-1]
        assert external["hits"][0]["path"] == "view.py" and external["repo"] != item["repo"]
        assert external["provider"] == "search.text" and value["project_id"] == "form"
        manager.run_config.permission_policy.read = "deny"
        denied = await client.get(path + "/source/" + external["id"] + "/0")
        assert denied.status_code == 409
        manager.run_config.permission_policy.read = "allow"
        wrong = await submit_run(client, json={**request, "project_id": project, "issue_id": value["id"], "base_ref": external["commit"]})
        assert wrong.status_code == 409
        assert (extra / "view.py").read_text() == "def render():\n    return 42\n"
        request.update(issue_id=value["id"], base_ref=value["base_commit"])
        submitted = await submit_run(client, json=request)
        assert submitted.status_code == 202, submitted.text
        first = (await finished(client, submitted.json()["run_id"]))["run_id"]
        value = (await client.get(path)).json()
        diff = await client.get(path + "/candidates/" + first)
        assert diff.status_code == 200, diff.text
        block = diff.json()["blocks"][0]
        assert block["path"] == "fields.py"
        await change("threads", run_id=first, anchor=block["anchor"], line=1, text="请保持字段名", blocking=True)
        await change("groups", run_id=first, anchor=block["anchor"], label="编辑态显示")
        await change("analysis", run_id=first)
        assert len(value["reviews"][0]["findings"]) == 2
        key = str(uuid4())
        checked = await client.post("/api/runs/" + first + "/issue/checks", json={"version": 0, "request_id": key})
        assert checked.status_code == 200, checked.text
        state = checked.json()
        assert state["repair"]["eligible"] and len(state["steps"]) == 8
        from agent_harness.work.tasks import TaskController, TaskError, IssueEvidence
        from agent_harness.storage.runs import RunStore
        import pytest
        result = await submit_followup(client, "/api/runs/" + first + "/followup", json={
            "request_id": str(uuid4()), "prompt": "请依据断言修复", "repair_version": state["version"]})
        assert result.status_code == 202, result.text
        second = (await finished(client, result.json()["run_id"]))["run_id"]
        value = (await client.get(path)).json()
        assert value["runs"][-1]["repair"]
        history = RunStore.read(manager.runs_root, second)
        from types import SimpleNamespace
        controller = TaskController(manager.management.store, history.manifest, SimpleNamespace(state=history.manifest.planning))
        evidence = controller.execute("read_issue_evidence", IssueEvidence(job_id=key, check="只读态"))
        assert evidence["checks"][0]["candidate"]["exit"] == 1
        with pytest.raises(TaskError):
            controller.execute("read_issue_evidence", IssueEvidence(job_id=str(uuid4())))
        diff = await client.get(path + "/candidates/" + second + "?previous=" + first)
        assert diff.status_code == 200 and "readonly = True" in diff.text, diff.text
        base = "/api/runs/" + second + "/issue/"
        verified = (await client.post(base + "checks", json={"version": 0, "request_id": str(uuid4())})).json()
        assert verified["repair"]["remaining"] == 1 and not verified["repair"]["failures"], verified
        decision = {"version": verified["version"], "decision": "approve"}
        assert (await client.post(base + "decision", json=decision)).status_code == 409
        await change("threads/" + value["threads"][0]["id"], run_id=second, note="已逐行核对", state="resolved")
        assert (await client.post(base + "decision", json=decision)).status_code == 200

        class Reviewer:
            """仅返回结构化意见，断言审阅模型不能调用写工具。"""

            async def complete(self, messages, tools):
                """从 messages 读取真实候选锚点并生成高风险意见；tools 必须为空。"""
                assert not tools
                anchor = json.loads(messages[-1]["content"])["blocks"][0]["anchor"]
                item = {"severity": "high", "criterion_id": "a", "anchor": anchor, "text": "核对约束",
                        "basis": "字段契约", "suggestion": "核对输出"}
                return ModelResponse(message={"role": "assistant", "content": json.dumps({"findings": [item]})},
                                     tool_calls=[], finish_reason="stop", response_model="fixture")
        value = (await client.get(path)).json()
        app.state.manager._model_client = Reviewer()
        await change("analysis", run_id=second, use_model=True)
        assert value["threads"][-1]["blocking"]
        assert (await client.get(base.rstrip("/"))).json()["decision"] is None
        assert (await client.post(path + "/state", json={"version": 1, "state": "archived"})).status_code == 409
