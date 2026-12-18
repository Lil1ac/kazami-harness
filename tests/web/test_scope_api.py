"""用离线模型和真实执行器验证子任务从网页作业、可逆投影到服务重启接续的完整链路。"""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from agent_harness.context.compression import message_groups
from agent_harness.providers.base import ModelResponse, ToolCall
from agent_harness.schemas import ContextPolicy
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig, WebWorkspace
from tests.helpers.models import configured_run
from tests.web.job_helpers import submit_followup, submit_run
from tests.web.test_compression_api import _finished


OLD_TEXT = "旧记录·12ms\n" + "历史观测 " * 140  # 足以测出重复正文的真实字节节省。
NEW_TEXT = "新记录·37ms\n" + "当前观测 " * 140  # 同一路径的新版本必须重新展示。


def _receipts(messages: list[dict]) -> list[dict]:
    """解码 messages 中仍可见的工具回执，按原有顺序返回；配对错误由调用方检查。"""
    return [json.loads(message["content"]) for message in messages if message["role"] == "tool"]


class ScopeScenarioModel:
    """按固定轨迹提出真实工具调用，所有编号和历史引用都从当次模型可见输入取得。"""

    def __init__(self) -> None:
        """初始化两段空请求记录，用于核验模型实际收到的消息；不访问网络。"""
        self.first: list[list[dict]] = []  # 首段模型输入，依次覆盖嵌套、去重、修改和失败。
        self.followup: list[list[dict]] = []  # 用户要求“复核历史”时进入第二段。

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """根据当前 messages 返回下一步调用；tools 必须含范围和回读工具，使用零个外部请求。"""
        assert {"open_scope", "close_scope", "read_context"} <= {tool["function"]["name"] for tool in tools}
        message_groups(messages)
        follow = any("复核历史" in msg.get("content", "") for msg in messages if msg["role"] == "user")
        requests = self.followup if follow else self.first
        requests.append(deepcopy(messages))
        step = len(requests)
        scopes = {data["title"]: data for receipt in _receipts(messages)
                  if (data := receipt.get("data")) and "scope_id" in data}
        name, arguments = "", {}
        if follow:
            if step == 1:
                name, arguments = "read_context", {"reference": scopes["核对旧日志"]["reference"], "max_bytes": 16384}
            elif step == 2:
                name, arguments = "close_scope", {"scope_id": scopes["排查耗时"]["scope_id"], "result": "已核对两版日志"}
        elif step <= 2:
            name, arguments = "open_scope", {"title": "排查耗时" if step == 1 else "核对旧日志"}
        elif step in {3, 4, 6}:
            name, arguments = "read_file", {"path": "evidence.txt"}
        elif step == 5:
            name, arguments = "write_file", {"path": "evidence.txt", "content": NEW_TEXT, "overwrite": True}
        elif step == 7:
            name, arguments = "close_scope", {"scope_id": scopes["核对旧日志"]["scope_id"], "result": "同一路径已更新"}
        elif step == 8:
            name, arguments = "read_file", {"path": "missing.txt"}
        calls = [ToolCall("same-id", name, json.dumps(arguments, ensure_ascii=False))] if name else []
        # 故意跨批复用调用编号，确保范围和去重选择依赖真实批次。
        message = {"role": "assistant", "content": "" if name else "本段核对完成。"}
        if not follow:
            message["reasoning_content"] = "测试用旧模型协议字段"
        if calls:
            message["tool_calls"] = [{"id": calls[0].call_id, "type": "function",
                                      "function": {"name": name, "arguments": calls[0].arguments_json}}]
        return ModelResponse(message, calls, "tool_calls" if name else "stop", "scope-fixture")


@pytest.mark.parametrize("switch_model", [False, True])
def test_scope_job_restarts_and_restores_original(tmp_path: Path, switch_model: bool) -> None:
    """在 tmp_path 启动两次离线服务并回读，switch_model 为真时追加切换连接，验证两种继承路径。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "evidence.txt").write_bytes(OLD_TEXT.encode("utf-8"))
    web = WebConfig(project_dir=tmp_path, worktrees_root=tmp_path / "copies", frontend_dist=tmp_path / "dist",
                    workspaces=[WebWorkspace(id="code", label="作用域验证", path=workspace)])
    config = configured_run(local=True, tools=["read_file", "write_file"], context=ContextPolicy(compression="scoped"))
    runs = tmp_path / "runs"

    async def scenario() -> None:
        """依次从作业入口发起首轮、在新服务接续、重读最终视图，并校验逐轮模型输入。"""
        first_model = ScopeScenarioModel()
        app = create_app(web, config, runs, model_client=first_model)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False,
        ) as client:
            accepted = await submit_run(client, json={"workspace_id": "code", "prompt": "核对日志，保留原始要求。"})
            assert accepted.status_code == 202, accepted.text
            first = await _finished(client, accepted.json()["run_id"])
            assert first["result"]["execution_status"] == "completed", first["result"]["stop_reason"]
            parent, child = first["context"]["scopes"]
            assert child["parent_id"] == parent["scope_id"] and parent["result"] is None
            assert child["result"] == "同一路径已更新" and child["reference"]
            assert {a["kind"] for a in first["context"]["actions"]} >= {"deduplicate", "scope_fold"}
            assert _receipts(first_model.first[4])[-1]["data"]["duplicate_of"] >= 0
            assert _receipts(first_model.first[6])[-1]["data"]["content"] == NEW_TEXT
            visible_text = [r["data"].get("content") for r in _receipts(first_model.first[7]) if r.get("data")]
            assert OLD_TEXT not in visible_text and NEW_TEXT not in visible_text
            assert (workspace / "evidence.txt").read_text(encoding="utf-8") == NEW_TEXT

        second_model = ScopeScenarioModel()
        app = create_app(web, config, runs, model_client=second_model)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False,
        ) as client:
            assert (await client.get("/api/runs/" + first["run_id"])).json()["context"] == first["context"]
            request = {"request_id": str(uuid4()), "prompt": "复核历史，然后结束排查。"}
            if switch_model:
                provider = "custom-secondary"
                request.update(config={"provider": provider, "requested_model": "fixture-review", "role_models": {}},
                               model_versions={provider: app.state.manager.run_config.custom_providers[provider].version})
            accepted = await submit_followup(client, "/api/runs/" + first["run_id"] + "/followups", json=request)
            assert accepted.status_code == 202, accepted.text
            second = await _finished(client, accepted.json()["run_id"])
            assert second["result"]["execution_status"] == "completed", second["result"]["stop_reason"]
            has_old_protocol = any("reasoning_content" in m for m in second_model.followup[0] if m["role"] == "assistant")
            assert has_old_protocol == (not switch_model)
            parent_after, child_after = second["context"]["scopes"]
            assert parent_after["scope_id"] == parent["scope_id"] and parent_after["result"] == "已核对两版日志"
            assert child_after == child
            assert second["context"]["reads"][-1]["reference"] == child["reference"]
            page = _receipts(second_model.followup[1])[-1]["data"]
            assert page["eof"] and page["offset"] == 0
            restored = _receipts(json.loads(page["content"]))
            assert [r["data"]["content"] for r in restored if "content" in r["data"]] == [OLD_TEXT, OLD_TEXT, NEW_TEXT]
            # 父范围跨越用户新要求与失败批次；关闭后这两类原始证据仍要直接可见。
            final = second_model.followup[-1]
            assert len([m for m in final if m["role"] == "user" and "复核历史" in m["content"]]) == 1
            assert any(receipt["ok"] is False for receipt in _receipts(final))
            assert any(a["kind"] == "scope_fold" and a["scope_id"] == parent["scope_id"]
                       for a in second["context"]["actions"])
            assert second["context"]["summary_calls"] == first["context"]["summary_calls"] == 0
            assert "context_action" in (await client.get("/api/runs/" + second["run_id"] + "/stream")).text
            assert (await client.get("/api/runs/" + second["run_id"])).json()["context"] == second["context"]

    asyncio.run(scenario())
