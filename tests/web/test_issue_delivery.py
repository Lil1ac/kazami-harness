"""在真实 Git 目录、命令和审阅接口上核对工单交付范围、临时自测和自动匹配。"""

import asyncio
import json
from io import BytesIO
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from agent_harness.issues.contract import allows, match_checks, violations
from agent_harness.issues.materials import verified_image
from agent_harness.projects.manager import ProjectManager
from agent_harness.providers.base import ModelResponse, ToolCall
from agent_harness.review.analysis import _structured_reply
from agent_harness.schemas import IssueDelivery, IssueDraft
from agent_harness.work.tasks import TaskError
from tests.web.job_helpers import issue_started, submit_run
from tests.web.test_issue_api import RepairModel, issue_app, issue_request
from tests.web.test_issue_standard import standard_request
from tests.web.test_projects import finished, git


def test_accepted_issue_waits_for_visible_run(tmp_path: Path, monkeypatch):
    """在 tmp_path 冻结真实 Runner 的启动点，monkeypatch 只延迟建档，检查准备期和运行期的对外状态。"""
    from agent_harness.web import service

    async def scenario():
        """提交后先核对 SQLite 工单与作业，再放行运行清单的创建，确认没有过早暴露的运行链接。"""
        app = issue_app(tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()  # 抵达建档前、允许继续写入。
        original = service.run_task

        async def delayed(*args, **kwargs):
            """等待显式放行后按原 args 和 kwargs 调用真实执行器并返回结果。"""
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(service, "run_task", delayed)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            request = {"request_id": str(uuid4()), "create": standard_request()}
            try:
                async with asyncio.timeout(40):
                    queued = (await client.post("/api/jobs", json=request)).raise_for_status().json()
                    await entered.wait()
                path = "/api/issues/" + queued["issue_id"]
                book = (await client.get(path)).json()
                assert book["summary"]["stage"] == "准备中"
                assert not book["runs"][0]["available"] and not app.state.manager.active_run_ids
                assert (await client.get("/api/jobs/" + queued["id"])).json()["status"] == "preparing"
                history = (await client.get("/api/lab/issues/" + queued["issue_id"])).raise_for_status().json()
                assert history["runs"] == []
                assert history["unavailable"] == [dict(ordinal=1, job=queued["id"], status="preparing", error=None)]
            finally:
                release.set()
            started = await issue_started(client, queued)
            assert (await client.get(path)).json()["runs"][0]["available"]
            assert (await client.get("/api/runs/" + started["run_id"])).status_code == 200
            await finished(client, started["run_id"])
            history = (await client.get("/api/lab/issues/" + queued["issue_id"])).raise_for_status().json()
            assert not history["unavailable"] and history["runs"][0]["ordinal"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["PNG", "JPEG"])
def test_evidence_requires_complete_image(kind: str):
    """用 Pillow 产生 kind 格式的微型图片，确保截断或拼接的字节不能冒充完整证据。"""
    from PIL import Image
    stream = BytesIO()
    Image.new("RGB", (2, 2)).save(stream, kind)
    raw = stream.getvalue()
    assert verified_image(raw) == "image/" + kind.lower()
    assert not any(verified_image(data) for data in (raw[:-1], raw[:8] + raw[-12:], raw + b"trailer"))


@pytest.mark.parametrize("damaged", [False, True])
def test_missing_screen_evidence_blocks_approval(tmp_path: Path, damaged: bool):
    """在 tmp_path 模拟未生成截图的成功命令或只写文件头的失败命令（damaged），两者都要阻断。"""
    async def scenario():
        """对两侧副本执行命令，核对证据不足时不可批准或自动返修。"""
        app = issue_app(tmp_path)
        if damaged:
            repo = tmp_path / "form"
            (repo / "check.py").write_text(
                "import sys, pathlib\npathlib.Path(sys.argv[2]).write_bytes(b'\\x89PNG\\r\\n\\x1a\\n')\nassert False\n",
                encoding="utf8")
            git(repo, "add", "check.py")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "bad capture")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            saved = await client.put("/api/projects/form/settings", json={"python_executable": sys.executable,
                                     "issue_commands": {"编辑态": "python check.py editable {screenshot}"}})
            assert saved.status_code == 200
            request = standard_request()
            request["issue"]["criteria"] = [dict(id="editable", text="编辑态：中文显示正确")]
            created = await submit_run(client, json=request)
            assert created.status_code == 202 and "run_id" in created.json(), created.text
            run = await finished(client, created.json()["run_id"])
            path = "/api/runs/" + run["run_id"] + "/issue"
            response = await client.post(path + "/checks", json=dict(version=0, request_id=str(uuid4())))
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["checks"][0]["reason"] == "screenshot_missing"
            assert result["checks"][0]["status"] == "blocked" and not result["repair"]["eligible"]
            assert result["repair"]["failures"][0]["kind"] == "information"
            denied = await client.post(path + "/decision", json=dict(version=result["version"], decision="approve"))
            assert denied.status_code == 409
    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["before", "during", "queued"])
def test_handoff_stops_automatic_repair(tmp_path: Path, monkeypatch, stage: str):
    """在 tmp_path 启用失败返修，用 monkeypatch 在 stage 对应的验收前、执行中或排队后变更接手状态。"""
    async def scenario():
        """保留失败回执并确认旧任务不再启动模型，即使维护者立即交回也须重新确认。"""
        app = issue_app(tmp_path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            queue = app.state.manager.jobs
            settings = dict(python_executable=sys.executable, issue_auto_repair=True,
                            issue_commands={"编辑态": "python check.py editable", "只读态": "python check.py readonly"})
            assert (await client.put("/api/projects/form/settings", json=settings)).status_code == 200
            created = await submit_run(client, json=issue_request())
            run = await finished(client, created.json()["run_id"])
            issue = run["issue"]["id"]
            route = "/api/forge/issues/" + issue + "/handoff"
            take = dict(version="0", owner="维护者", note="人工排查", action="take")
            if stage == "before":
                assert (await client.post(route, json=take)).status_code == 200
            original = queue.enqueue
            reached = asyncio.Event()

            async def intercept(*args, **kwargs):
                """把原始 args 与 kwargs 转交队列，按测试时机接手或阻塞调度，返回真实接纳结果。"""
                if kwargs.get("repair_authority") is not None:
                    if stage == "during":
                        assert (await client.post(route, json=take)).status_code == 200
                    if stage == "queued":
                        queue.paused = True
                    reached.set()
                return await original(*args, **kwargs)

            monkeypatch.setattr(queue, "enqueue", intercept)
            key = str(uuid4())
            path = "/api/runs/" + run["run_id"] + "/issue"
            state = await client.post(path + "/checks", json=dict(version=0, request_id=key))
            assert state.status_code == 200 and state.json()["repair"]["eligible"], state.text
            if stage != "before":
                await asyncio.wait_for(reached.wait(), 10)
            if stage == "queued":
                async with asyncio.timeout(15):
                    while len((book := app.state.manager.issue_book.get(issue))["runs"]) < 2:
                        await asyncio.sleep(.05)
                identifier = book["runs"][-1]["job"]
                assert queue.get(identifier)["status"] == "queued"
                held = await client.post(route, json=take)
                assert held.status_code == 200
                resumed = await client.post(route, json=dict(take, version=held.json()["version"], action="resume"))
                assert resumed.status_code == 200
                queue.paused = False
                queue.kick()
                async with asyncio.timeout(20):
                    while (job := queue.get(identifier))["status"] in {"queued", "preparing"}:
                        await asyncio.sleep(.1)
                assert job["status"] == "failed" and job["error_code"] == "repair_revoked", job
                assert not (tmp_path / "runs" / job["run_id"] / "run.json").exists()
            else:
                if stage == "during":
                    async with asyncio.timeout(10):
                        while "自动返修已停止" not in queue.get(key)["phase"]:
                            await asyncio.sleep(.05)
                assert len(app.state.manager.issue_book.get(issue)["runs"]) == 1
            assert app.state.manager.issue_book.spent(app.state.manager.issue_book.get(issue)) == 0

    asyncio.run(scenario())


def test_scope_uses_both_paths_and_unique_check_names():
    """检查重命名的源端、相邻目录、常规测试目录和重名检查，返回 None，不创建仓库。"""
    issue = IssueDraft.model_validate(standard_request()["issue"])
    issue.delivery = IssueDelivery(paths=["src/", "fields.py"], tests=False)
    files = ProjectManager._changed_files(b"R100\0protected.py\0src/new.py\0", set())
    assert violations(issue, files) == ["protected.py"]
    assert all(allows(issue.delivery, p) for p in ("src/nested/ok.py", "fields.py"))
    assert not any(allows(issue.delivery, p) for p in ("src/test_a.py", "src/tests/foo.ts", "src2/file", "fields.pyc"))
    for unsafe in ("../x", ".", "/", "C:/path", ".git/config", "ok//file", "docs/*", "x\\y", "NUL"):
        with pytest.raises(ValidationError):
            IssueDelivery(paths=[unsafe])
    issue.criteria[0].text = "显示：不转义"
    assert match_checks(issue, ["显示", "显"]) == {"editable": "显示"}
    assert not match_checks(issue, ["显示", "显示。"])
    assert not match_checks(issue, ["显"])


def test_errors_do_not_echo_issue_text():
    """固定模拟回复，测试重复键、空内容、截断和单一代码块的处理，错误不得泄露用户输入。"""
    response = ModelResponse(message={"content": "\x60\x60\x60json\n{\"expected\":\"成功\"}\n\x60\x60\x60"},
                             tool_calls=[], response_model="fixture", finish_reason="stop")
    assert _structured_reply(response) == {"expected": "成功"}
    for body, reason, code in (('{"x":1,"x":"PRIVATE"}', "stop", "issue_invalid_json"),
                               (" ", "stop", "issue_empty"), ("PRIVATE", "length", "issue_truncated"),
                               ("{}{}", "stop", "issue_invalid_json")):
        with pytest.raises(TaskError) as caught:
            _structured_reply(ModelResponse(message={"content": body}, tool_calls=[], response_model="fixture",
                                            finish_reason=reason))
        assert caught.value.code == code and "PRIVATE" not in caught.value.message


class ProbeModel(RepairModel):
    """先修改允许的源码，再用独立副本验证。越界场景改由命令在主工作树写文件。"""

    def __init__(self, leak: bool = False):
        """leak 为真时模拟命令越界；默认测试只存在于副本。"""
        self.leak = leak  # 用同一模型覆盖正常与越界路径。
        self.step = 0  # 第一轮沿用标准修复，第二轮验证，其后收尾。

    async def complete(self, messages, tools):
        """按 step 从 messages 生成单次工具调用或完成消息，tools 为本轮工具，不访问外部模型。"""
        self.step += 1
        if self.step == 1:
            return await super().complete(messages, tools)
        if self.step > 2:
            return ModelResponse(message={"role": "assistant", "content": "已完成测试"}, tool_calls=[],
                                 finish_reason="stop", response_model="offline-issue")
        script = 'from pathlib import Path; import fields; assert fields.editable; Path("extra.py").write_text("x")'
        args = {"argv": ["python", "-c", script]} if self.leak else {
            "argv": ["python", "test_once.py"], "probe": {"path": "test_once.py", "content": script}}
        call = ToolCall(uuid4().hex, "run_command", json.dumps(args))
        return ModelResponse(message={"role": "assistant", "content": None, "tool_calls": [
            {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments_json}}]},
            tool_calls=[call], finish_reason="tool_calls", response_model="offline-issue")


@pytest.mark.parametrize("leak", [False, True])
def test_probe_and_approval(tmp_path: Path, leak: bool):
    """在 tmp_path 核对临时自测与最终验收。leak 为真时应拒绝越界候选而不擅自清理模型改动。"""
    async def scenario():
        """走真实排队、自动匹配和审核接口，核对公开回执不会替代固定检查。"""
        app = issue_app(tmp_path)
        manager = app.state.manager
        manager._model_client = ProbeModel(leak)
        manager.run_config.tools = [*manager.run_config.tools, "run_command"]
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            body = standard_request()
            body["issue"].update(delivery={"paths": ["fields.py"], "tests": False},
                                 criteria=[{"id": "edit", "text": "编辑态：正确显示中文"}])
            request = {"request_id": str(uuid4()), "create": body}
            created = await client.post("/api/jobs", json=request)
            assert created.status_code == 202, created.text
            identifier = created.json()["issue_id"]
            assert created.json()["status"] == "queued"
            assert (await client.get("/api/issues/" + identifier)).json()["runs"][0]["job"] == created.json()["id"]
            assert (await client.post("/api/jobs", json=request)).json()["issue_id"] == identifier
            started = await issue_started(client, created.json())
            view = await finished(client, started["run_id"])
            assert view["issue"]["id"] == identifier
            assert view["issue"]["matched"] == {"edit": "编辑态"}
            url = "/api/runs/" + view["run_id"] + "/issue"
            report = (await client.get(url + "/report")).json()
            assert not report["can_approve"] and report["commands"][-1]["ok"], report
            denial = await client.post(url + "/decision", json={"version": 0, "decision": "approve", "accept_unverified": True})
            if leak:
                assert report["outside"] == ["extra.py"]
                assert denial.json()["error"]["code"] == "issue_out_of_scope"
                assert (Path(view["project"]["worktree"]) / "extra.py").exists()
                return
            assert denial.json()["error"]["code"] == "issue_not_verified"
            assert "临时自测" in report["commands"][-1]["command"]
            assert [item["path"] for item in report["files"]] == ["fields.py"]
            assert not list((tmp_path / "runs" / ".issue-probes").iterdir())
            response = await client.post(url + "/checks", json={"version": 0, "request_id": str(uuid4())})
            assert response.status_code == 200, response.text
            state = response.json()
            assert state["checks"][0]["status"] == "passed"
            report = (await client.get(url + "/report")).json()
            assert report["can_approve"] and not report["requires_ack"] and not report["unverified"], report
            approved = await client.post(url + "/decision", json={"version": state["version"], "decision": "approve"})
            assert approved.status_code == 200, approved.text
    asyncio.run(scenario())
