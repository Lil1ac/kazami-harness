"""普通修复从真实 Git 候选到人工批准的同源接口测试。"""

import asyncio
import json
from pathlib import Path
import shutil
from uuid import uuid4

import httpx
import pytest
from agent_harness.providers.base import ModelResponse, ToolCall

from tests.web.job_helpers import submit_followup, submit_run
from tests.web.test_issue_api import RepairModel, issue_app, issue_request
from tests.web.test_projects import finished, git


def standard_request() -> dict:
    """返回没有预置命令的普通工单请求，每次独立构造，避免用例间共享可变字段。"""
    body = issue_request()
    del body["issue"]["verification_mode"]
    body["issue"]["criteria"] = [{"id": "editable", "text": "编辑状态正常"}]
    return body


def test_standard_candidate_needs_explicit_review(tmp_path: Path) -> None:
    """在 tmp_path 的临时仓库核对未验证风险、快照绑定和采纳权限，无真实网络请求。"""
    async def scenario():
        """通过工单接口批准无测试的补丁，确认普通批准不会写成逐项通过或跨轮复用。"""
        app = issue_app(tmp_path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            created = await submit_run(client, json=standard_request())
            assert created.status_code == 202, created.text
            view = await finished(client, created.json()["run_id"])
            assert view["issue"]["verification_mode"] == "standard"
            path = "/api/runs/" + view["run_id"]
            report = (await client.get(path + "/issue/report")).json()
            assert report["regression"]["reason"] == "no_tests" and report["can_approve"]
            assert any("未收集" in gap for gap in report["gaps"])
            assert (await client.post(path + "/issue/checks", json={
                "version": 0, "request_id": str(uuid4()),
            })).status_code == 409
            decision = {"decision": "approve", "version": 0}
            denied = await client.post(path + "/issue/decision", json=decision)
            assert denied.json()["error"]["code"] == "issue_risk_required"
            approved = await client.post(path + "/issue/decision", json={**decision, "accept_unverified": True})
            assert approved.status_code == 200, approved.text
            state = approved.json()
            assert state["decision"] == "approve" and state["accept_unverified"]
            assert state["checks"] == [] and state["patch_sha256"] and state["snapshot_tree"]
            assert (await client.post(path + "/integrations", json={
                "target_id": "form", "request_id": str(uuid4()),
            })).status_code == 202
            assert "editable = False" in (tmp_path / "form/fields.py").read_text()
    asyncio.run(scenario())


class RetryModel(RepairModel):
    """首轮仅修好编辑态，收到宿主的真实失败输出才补修只读态。"""

    async def complete(self, messages, tools):
        """检查 messages 的宿主反馈，向父类传递同等修改意图，返回实际文件工具请求或最终说明。"""
        if "当前项目测试未通过" in (messages[-1].get("content") or ""):
            assert "test_readonly" in messages[-1]["content"]
            messages = [*messages, {"role": "user", "content": "上一版退回意见"}]
        return await super().complete(messages, tools)


def with_suite(tmp_path: Path):
    """向 tmp_path 中的夹具提交一条失败用例，返回未登记任何回归命令的应用。"""
    app = issue_app(tmp_path)
    source = tmp_path / "form"
    (source / "test_fields.py").write_text(
        "import unittest, fields\nclass Cases(unittest.TestCase):\n"
        "    def test_readonly(self):\n        self.assertTrue(fields.readonly)\n", encoding="utf-8",
    )
    git(source, "add", "test_fields.py")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "test")
    return app


def test_discover_reproduce_repair_and_recheck(tmp_path: Path) -> None:
    """在 tmp_path 上自动发现真实 unittest、复现、返修并确认当前候选的回归证据。"""
    async def scenario():
        """检查普通修复的真实进程结果和回归指纹，避免将模型说明当作通过。"""
        app = with_suite(tmp_path)
        app.state.manager._model_client = RetryModel()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            response = await submit_run(client, json=standard_request())
            assert response.status_code == 202, response.text
            view = await finished(client, response.json()["run_id"])
            result = view["result"]
            assert result["execution_status"] == "completed", result["stop_reason"]
            assert result["issue_baseline"]["status"] == "failed"
            assert "test_readonly" in result["issue_baseline"]["stderr"]
            assert result["repair_attempts"] == 1
            assert [x["result"]["status"] for x in result["verification_attempts"]] == ["failed", "passed"]
            path = "/api/runs/" + view["run_id"]
            approved = await client.post(path + "/issue/decision", json={
                "decision": "approve", "accept_unverified": True, "version": 0,
            })
            assert approved.status_code == 200, approved.text
            assert approved.json()["candidate_digest"] == result["verification"]["code_after"]
    asyncio.run(scenario())


def test_baseline_and_candidate_need_distinct_permission(tmp_path: Path) -> None:
    """在 tmp_path 核对自动发现命令的两次独立授权，验证审批接续不会重复修前复现。"""
    async def scenario():
        """仅将命令策略收紧为 ask，验证自动测试仍需要用户许可，且不改变宿主配置。"""
        app = with_suite(tmp_path)
        app.state.manager.run_config.permission_policy.command = "ask"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            body = standard_request()
            body["config"] = {"auto_repair": False}
            response = await submit_run(client, json=body)
            for phase in ("baseline", "candidate"):
                assert response.status_code == 202, response.text
                current = await finished(client, response.json()["run_id"])
                assert current["result"]["execution_status"] == "waiting_input", current["result"]["stop_reason"]
                action = current["result"]["permissions"]["pending"]
                assert action["name"] == "verification" and action["arguments"]["issue_phase"] == phase
                item = (await client.get("/api/issues")).json()["items"][0]
                assert item["stage"] == "待审批" and item["group"] == "待审批"
                if phase == "baseline":
                    assert not current["project"]["files"] and current["result"]["model_turns"] == 0
                else:
                    assert current["result"]["issue_baseline"]["status"] == "failed"
                response = await submit_followup(client, "/api/runs/" + current["run_id"], json={
                    "request_id": str(uuid4()), "prompt": "批准本次检查",
                    "action_decision": {"action": "approve", "action_id": action["id"], "fingerprint": action["fingerprint"]},
                })
            assert response.status_code == 202, response.text
            final = await finished(client, response.json()["run_id"])
            assert final["result"]["issue_baseline_run_id"] == current["run_id"]
            assert final["result"]["validation_status"] == "failed" and not final["result"]["repair_attempts"]
            failed = await client.post("/api/runs/" + final["run_id"] + "/issue/decision", json={
                "decision": "approve", "version": 0, "accept_unverified": True,
            })
            assert failed.json()["error"]["code"] == "issue_regression_failed"
    asyncio.run(scenario())


class CoverageModel(RepairModel):
    """模拟初稿未写测试、收到覆盖提醒后补写标准库回归用例的模型。"""

    async def complete(self, messages, tools):
        """使用 messages 的覆盖提示触发一次真实写入，tools 由受测宿主决定。"""
        if not any("【补充回归用例】" in (m.get("content") or "") for m in messages):
            return await super().complete(messages, tools)
        if messages[-1]["role"] == "tool":
            return ModelResponse(message={"role": "assistant", "content": "根因：编辑态未启用\n修复：启用编辑态\n风险：只读尚未检查"},
                                 tool_calls=[], finish_reason="stop", response_model="offline-coverage")
        args = json.dumps({"path": "test_editable.py", "content": "import unittest, fields\n"
                           "class Test(unittest.TestCase):\n    def test_editable(self):\n        self.assertTrue(fields.editable)\n"})
        call = ToolCall(uuid4().hex, "write_file", args)
        return ModelResponse(message={"role": "assistant", "content": None, "tool_calls": [
            {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": args}},
        ]}, tool_calls=[call], finish_reason="tool_calls", response_model="offline-coverage")


def test_new_regression_test_and_report(tmp_path: Path) -> None:
    """对 tmp_path 的无测试项目实际补测并执行，报告须区分候选通过和原版未复现。"""
    async def scenario():
        """通过 HTTP 读取修复报告，核对测试文件、进程回执及模型分析来源。"""
        app = issue_app(tmp_path)
        app.state.manager._model_client = CoverageModel()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            response = await submit_run(client, json=standard_request())
            assert response.status_code == 202, response.text
            view = await finished(client, response.json()["run_id"])
            assert view["result"]["validation_status"] == "passed", view["result"]["stop_reason"]
            report = (await client.get("/api/runs/" + view["run_id"] + "/issue/report")).json()
            assert report["analysis"]["cause"] == "编辑态未启用"
            assert report["analysis"]["change"] == "启用编辑态"
            assert report["analysis"]["risk"] == "只读尚未检查"
            assert report["test_files"] == ["test_editable.py"]
            assert report["source"] == "discovered" and report["regression"]["status"] == "passed"
            assert report["baseline"] is None and report["unverified"] == ["编辑状态正常"]
            assert report["gaps"] and report["requires_ack"] and report["can_approve"]
            assert not (tmp_path / "form/test_editable.py").exists()
    asyncio.run(scenario())


def test_upgrade_requires_strict_proof_and_cannot_be_downgraded(tmp_path: Path) -> None:
    """在 tmp_path 从无登记回归的普通项目提升为严格工单，核对门槛不会因自动返修配置失效。"""
    async def scenario():
        """切换策略后，旧审阅和风险确认均不能替代新版本的固定检查。"""
        app = issue_app(tmp_path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            first = await submit_run(client, json=standard_request())
            initial = await finished(client, first.json()["run_id"])
            upgraded = await submit_followup(client, "/api/runs/" + initial["run_id"], json={
                "request_id": str(uuid4()), "prompt": "增加严格检查", "issue": issue_request()["issue"],
            })
            assert upgraded.status_code == 202, upgraded.text
            latest = await finished(client, upgraded.json()["run_id"])
            assert latest["issue"]["verification_mode"] == "strict" and not latest.get("issue_workflow")
            path = "/api/runs/" + latest["run_id"]
            denied = await client.post(path + "/issue/decision", json={
                "decision": "approve", "version": 0, "accept_unverified": True,
            })
            assert denied.json()["error"]["code"] == "issue_not_verified", denied.text
            downgrade = await submit_followup(client, path, json={
                "request_id": str(uuid4()), "prompt": "清空检查", "issue": standard_request()["issue"],
            })
            assert downgrade.json()["error"]["code"] == "issue_mode"
    asyncio.run(scenario())


class BuildRepairModel(RepairModel):
    """只在收到宿主构建失败回执后才修复遗漏的字段，用于检验跨权限审批的反馈链路。"""

    async def complete(self, messages, tools):
        """检查 messages 中的实际构建输出，沿用 tools 中的写入能力，返回用于修正第二个字段的工具调用。"""
        if "当前项目构建未通过" in (messages[-1].get("content") or ""):
            assert "readonly missing" in messages[-1]["content"]
            messages = [*messages, {"role": "user", "content": "上一版退回意见"}]
        return await super().complete(messages, tools)


@pytest.mark.skipif(not shutil.which("npm") or not shutil.which("node"), reason="需要本地 Node 与 npm")
def test_build_then_test_with_separate_approvals(tmp_path: Path) -> None:
    """用 tmp_path 的无依赖项目运行真实 npm 构建与测试；先失败再返修，逐次审批且不安装依赖。"""
    async def scenario():
        """模拟同一候选的完整权限接续，核对构建回执不会被当成项目回归，也不会跨版本复用。"""
        app = issue_app(tmp_path)
        app.state.manager.run_config.permission_policy.command = "ask"
        app.state.manager._model_client = BuildRepairModel()
        source = tmp_path / "form"
        (source / "package.json").write_text(json.dumps({
            "private": True, "scripts": {"build": "node build.cjs", "test": "node test.cjs"},
        }), encoding="utf-8")
        (source / "build.cjs").write_text(
            "if(!require('node:fs').readFileSync('fields.py','utf8').includes('readonly = True'))"
            "{console.error('readonly missing');process.exitCode=1}", encoding="utf-8")
        (source / "test.cjs").write_text(
            "require('node:assert')(require('node:fs').readFileSync('fields.py','utf8').includes('editable = True'))",
            encoding="utf-8")
        git(source, "add", ".")
        git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "npm")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            response = await submit_run(client, json=standard_request())
            for phase in ("baseline", "build", "build", "candidate"):
                assert response.status_code == 202, response.text
                view = await finished(client, response.json()["run_id"])
                action = view["result"]["permissions"]["pending"]
                assert action, view["result"]["stop_reason"]
                assert action["arguments"]["issue_phase"] == phase
                expected = ["run", "build"] if phase == "build" else ["test"]
                assert action["arguments"]["argv"][-len(expected):] == expected
                if phase == "candidate":
                    assert not view["result"]["verification"]
                response = await submit_followup(client, "/api/runs/" + view["run_id"], json={
                    "request_id": str(uuid4()), "prompt": "批准本次检查",
                    "action_decision": {"action": "approve", "action_id": action["id"], "fingerprint": action["fingerprint"]},
                })
            assert response.status_code == 202, response.text
            final = await finished(client, response.json()["run_id"])
            report = (await client.get("/api/runs/" + final["run_id"] + "/issue/report")).json()
            assert report["build_command"] == "npm run build"
            assert [row["result"]["status"] for row in report["build_attempts"]] == ["failed", "passed"]
            assert [row["result"]["status"] for row in report["attempts"]] == ["passed"]
            assert report["repair_attempts"] == 1 and report["can_approve"]
            assert report["baseline"]["status"] == "failed" and report["regression"]["status"] == "passed"
    asyncio.run(scenario())


@pytest.mark.skipif(not shutil.which("npm") or not shutil.which("node"), reason="需要本地 Node 与 npm")
@pytest.mark.parametrize("code", [0, 1])
def test_only_build_is_not_a_regression_pass(tmp_path: Path, code: int) -> None:
    """用临时项目 tmp_path 核对仅构建时的公开回执，退出码 code 非零时风险确认也不能绕过。"""
    async def scenario():
        """无测试入口且关闭自动返修，构建只运行一次，项目回归始终未执行。"""
        source = tmp_path / "form"
        source.mkdir()
        (source / "package.json").write_text(json.dumps({"scripts": {"build": "node build.cjs"}}), encoding="utf-8")
        (source / "build.cjs").write_text(f"process.exitCode={code}", encoding="utf-8")
        git(source, "init", "-q")
        git(source, "add", ".")
        git(source, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "build")
        app = issue_app(tmp_path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            request = standard_request()
            request["config"] = {"auto_repair": False}
            created = await submit_run(client, json=request)
            assert created.status_code == 202, created.text
            final = await finished(client, created.json()["run_id"])
            path = "/api/runs/" + final["run_id"] + "/issue"
            report = (await client.get(path + "/report")).json()
            assert report["source"] == "none" and report["regression"] is None and not report["attempts"]
            assert len(report["build_attempts"]) == 1 and report["build_attempts"][0]["result"]["exit_code"] == code
            assert report["can_approve"] == (code == 0), report["blocked"]
            approved = await client.post(path + "/decision", json={"version": 0, "decision": "approve", "accept_unverified": True})
            if code:
                assert approved.json()["error"]["code"] == "issue_build_failed"
            else:
                assert approved.status_code == 200, approved.text
    asyncio.run(scenario())


def test_repeated_failure_stops_across_approvals(tmp_path: Path) -> None:
    """对 tmp_path 的故障重复执行真实检查，跨审批接续也应在相同错误第二次出现后停止。"""
    async def scenario():
        """核实三个阶段各执行一次，累计失败记录不能重置，也不能伪造新的回归通过。"""
        app = with_suite(tmp_path)
        app.state.manager.run_config.permission_policy.command = "ask"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            response = await submit_run(client, json=standard_request())
            for phase in ("baseline", "candidate", "candidate"):
                assert response.status_code == 202, response.text
                current = await finished(client, response.json()["run_id"])
                action = current["result"]["permissions"]["pending"]
                assert action and action["arguments"]["issue_phase"] == phase, current["result"]["stop_reason"]
                response = await submit_followup(client, "/api/runs/" + current["run_id"], json={
                    "request_id": str(uuid4()), "prompt": "批准本次检查",
                    "action_decision": {"action": "approve", "action_id": action["id"], "fingerprint": action["fingerprint"]},
                })
            final = await finished(client, response.json()["run_id"])
            assert final["result"]["stop_reason"] == "issue_repeated_failure", final["result"]["stop_reason"]
            assert final["result"]["repair_attempts"] == 1
            report = (await client.get("/api/runs/" + final["run_id"] + "/issue/report")).json()
            assert [item["attempt"] for item in report["attempts"]] == [0, 1] and not report["can_approve"]
    asyncio.run(scenario())
