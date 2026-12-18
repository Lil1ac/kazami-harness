"""通过统一作业、权限和真实流式适配器验收多供应商配置。"""

import asyncio
from collections import deque
import json
from uuid import uuid4

import httpx
import pytest

from agent_harness.schemas import RunConfig
from agent_harness.web.api import create_app
from tests.helpers.streaming import model_stream_response
from tests.permissions.test_permissions import decide
from tests.subagents.test_subagents import report
from tests.web.job_helpers import submit_followup, submit_run
from tests.web.test_jobs_api import wait_job
from tests.web.test_planning_api import call, finished, reply
from tests.web.test_subagents_api import app_config


PROVIDERS = {
    f"custom-{name}": {"name": name, "base_url": f"https://custom-{name}.example.test/v1",
                      "default_model": f"custom-{name}-requested", "api_key_env": f"HARNESS_TEST_{name.upper()}_KEY"}
    for name in ("alpha", "beta")
}  # 两条独立的模拟连接，无真实供应商预设。


@pytest.mark.parametrize("provider,role_provider", [("custom-alpha", "custom-beta"), ("custom-beta", "custom-alpha")])
def test_provider_selection_role_approval_and_history(tmp_path, monkeypatch, provider, role_provider):
    """分别以 provider 为主模型、role_provider 为审阅模型完成同一项审批和文件交付。"""
    web = app_config(tmp_path, monkeypatch)
    monkeypatch.setenv("HARNESS_TEST_ALPHA_KEY", "offline-custom-alpha")
    monkeypatch.setenv("HARNESS_TEST_BETA_KEY", "offline-custom-beta")
    read = call("read_file", path="api.py")
    steps = deque([
        (provider, reply(call("delegate_readonly", title="核对源码", objective="检查 api.py", role="review"))),
        (role_provider, reply(read)),
        (role_provider, reply(text=report("value=42", ids=[read.call_id]))),
        (provider, reply(call("write_file", path="result.txt", content="42"))),
        (provider, reply(text="已核对并写入结果。")),
    ])

    def send(request: httpx.Request) -> httpx.Response:
        """核对 request 的模型、域名、凭据和回传消息，返回下一帧离线 SSE。"""
        expected, response = steps.popleft()
        body = json.loads(request.content)
        assert request.url.host == f"{expected}.example.test"
        assert request.headers["Authorization"] == f"Bearer offline-{expected}"
        assert body["model"] == f"{expected}-requested"
        assert body["stream"] is True and "stream_options" not in body
        if expected == provider:
            assert body["thinking"] == {"type": "enabled"} and body["reasoning_effort"] == "xhigh"
        else:
            assert "reasoning_effort" not in body and "thinking" not in body
        for message in body["messages"]:
            if message["role"] == "assistant" and message.get("tool_calls"):
                assert message["content"] is None
        if not steps:
            assert any(message["role"] == "tool" and "result.txt" in message["content"] for message in body["messages"])
        return model_stream_response(200, json={
            "model": f"{expected}-actual",
            "choices": [{"message": response.message, "finish_reason": response.finish_reason}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })

    async def scenario():
        """通过正式接纳、审批和事件接口完成任务，返回 None，副作用只写测试目录。"""
        config = RunConfig(provider=provider, custom_providers=PROVIDERS, tools=["read_file", "write_file"],
                           generation={"thinking": "enabled", "reasoning_effort": "xhigh"})
        app = create_app(web, config, tmp_path / "records", transport=httpx.MockTransport(send))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            assert all(item["key_configured"] for item in (await client.get("/api/options")).json()["model_providers"].values())
            first = await finished(client, await submit_run(client, json={
                "workspace_id": "sample", "prompt": "核对并写入结果", "config": {
                    "provider": provider, "requested_model": f"{provider}-requested", "permission_mode": "strict",
                    "role_models": {"review": {"provider": role_provider, "requested_model": f"{role_provider}-requested"}},
                },
            }))
            assert first["result"]["execution_status"] == "waiting_input", first["result"]["stop_reason"]
            assert first["config"]["provider"] == provider
            assert first["result"]["usage"]["total_tokens"] == 20
            children = (await client.get(f"/api/runs/{first['run_id']}/subagents")).json()["items"]
            assert children[0]["report"]["summary"] == "value=42"
            assert children[0]["model"]["provider"] == role_provider
            assert children[0]["response_model"] == f"{role_provider}-actual"
            path = web.workspaces[0].path / "result.txt"
            assert not path.exists()

            # 改宿主默认后，审批恢复仍只使用原会话已记录的模型。
            app.state.manager.run_config = RunConfig(provider=role_provider, custom_providers=PROVIDERS)
            second = await finished(client, await submit_followup(client, f"/api/runs/{first['run_id']}/followups", json=decide(first)))
            assert second["result"]["execution_status"] == "completed", second["result"]["stop_reason"]
            assert second["result"]["response_model"] == f"{provider}-actual"
            assert second["config"]["provider"] == provider
            assert path.read_text(encoding="utf-8") == "42"
            events = (await client.get(f"/api/runs/{second['run_id']}/events")).json()["items"]
            assert any(event["type"] == "model_delta" for event in events)
            assert not steps

            # 显式撤去角色覆盖后，审阅子代理从新主模型继承地址和凭据。
            steps.extend([(role_provider, reply(call("delegate_readonly", title="复核", objective="检查 api.py", role="review"))),
                          (role_provider, reply(read)), (role_provider, reply(text=report("value=42", ids=[read.call_id]))),
                          (role_provider, reply(text="已复核。"))])
            version = app.state.manager.run_config.custom_providers[role_provider].version
            switched = await finished(client, await submit_followup(client, f"/api/runs/{second['run_id']}/followups", json={
                "request_id": str(uuid4()), "prompt": "复核刚才的结果", "model_versions": {role_provider: version},
                "config": {"provider": role_provider, "requested_model": f"{role_provider}-requested", "role_models": {}},
            }))
            assert switched["result"]["execution_status"] == "completed", switched["result"]["stop_reason"]
            assert switched["config"]["role_models"] == {} and set(switched["config"]["custom_providers"]) == {role_provider}
            children = (await client.get(f"/api/runs/{switched['run_id']}/subagents")).json()["items"]
            assert children[0]["model"]["provider"] == role_provider and not steps

    asyncio.run(scenario())


def test_followup_switches_endpoint_with_history_and_queue_binding(tmp_path, monkeypatch):
    """以隔离目录 tmp_path 和测试环境 monkeypatch 验证普通续轮切换、版本绑定与幂等。"""
    web = app_config(tmp_path, monkeypatch)
    alpha, beta = "custom-alpha", "custom-beta"
    monkeypatch.setenv("HARNESS_TEST_ALPHA_KEY", "offline-alpha")
    monkeypatch.setenv("HARNESS_TEST_BETA_KEY", "offline-beta")
    calls = []  # 按真实传输顺序记录请求模型，用于区分重试和额外发单。

    def send(request: httpx.Request) -> httpx.Response:
        """核对 request 的凭据、已继承的消息及目标模型，返回携带实际模型 ID 的合成流。"""
        body = json.loads(request.content)
        provider = alpha if not calls else beta
        assert request.url.host == f"{provider}.example.test"
        assert request.headers["Authorization"] == f"Bearer offline-{provider.removeprefix('custom-')}"
        assert body["model"] == f"{provider}-requested"
        if provider == alpha:
            assert body["reasoning_effort"] == "max" and body["top_p"] == 0.75
        elif len(calls) == 1:
            assert any(message.get("content") == "上一轮完成" for message in body["messages"])
            assert all("reasoning_content" not in message for message in body["messages"])
        if provider == beta:
            assert "reasoning_effort" not in body and "top_p" not in body
        calls.append(provider)
        message = {"role": "assistant", "content": "上一轮完成", "reasoning_content": "仅当前模型使用"}
        return model_stream_response(200, json={"model": f"{provider}-actual", "choices": [{"message": message, "finish_reason": "stop"}]})

    async def scenario():
        """从真实作业入口跨服务商切换，检查旧版本与重复编号；完成后返回 None。"""
        host = RunConfig(provider=alpha, custom_providers=PROVIDERS, generation={"reasoning_effort": "max", "top_p": 0.75})
        app = create_app(web, host, tmp_path / "records", transport=httpx.MockTransport(send))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            first = await finished(client, await submit_run(client, json={"workspace_id": "sample", "prompt": "记录上一轮"}))
            assert set(first["config"]["custom_providers"]) == {alpha}
            path = f"/api/runs/{first['run_id']}/followups"
            switch = {"request_id": str(uuid4()), "prompt": "改用第二个服务商继续",
                      "config": {"provider": beta, "requested_model": f"{beta}-requested"}}
            for versions in (None, {beta: "0" * 64}):
                denied = await submit_followup(client, path, json={**switch, "model_versions": versions})
                assert denied.status_code == 409 and denied.json()["error"]["code"] == "model_provider_changed"
            switch["model_versions"] = {beta: host.custom_providers[beta].version}
            app.state.manager.jobs.paused = True
            queued = await submit_followup(client, path, json=switch)
            assert queued.status_code == 202 and queued.json()["status"] == "queued"
            # 目录里更改可选清单和默认 ID，不改变已接纳作业的端点或模型快照。
            updated = {**PROVIDERS, beta: {**PROVIDERS[beta], "default_model": "another-model"}}
            app.state.manager.run_config = RunConfig(provider=alpha, custom_providers=updated)
            await client.post("/api/queue/resume")
            job = await wait_job(client, switch["request_id"])
            assert job["status"] == "completed", job
            second = (await client.get(f"/api/runs/{job['run_id']}")).json()
            assert second["parent_run_id"] == first["run_id"] and second["session_id"] == first["session_id"]
            assert second["config"]["provider"] == beta and set(second["config"]["custom_providers"]) == {beta}
            assert second["result"]["response_model"] == f"{beta}-actual" and second["config"]["role_models"] == {}
            assert (await submit_followup(client, path, json=switch)).json()["run_id"] == second["run_id"]
            conflict = await submit_followup(client, path, json={**switch, "model_versions": {beta: "1" * 64}})
            assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "request_conflict"
            assert (await client.get(f"/api/runs/{first['run_id']}")).json()["config"]["provider"] == alpha
            app.state.manager.run_config = host
            new_run = await finished(client, await submit_run(client, json={"workspace_id": "sample", "prompt": "单独测试新建",
                "config": {"provider": beta, "requested_model": f"{beta}-requested"}}))
            assert new_run["result"]["execution_status"] == "completed"
            assert calls == [alpha, beta, beta]

    asyncio.run(scenario())


def test_each_provider_requires_its_own_key(tmp_path, monkeypatch):
    """只有首个连接的密钥时，拒绝另一个连接的运行。"""
    web = app_config(tmp_path, monkeypatch)
    monkeypatch.setenv("HARNESS_TEST_ALPHA_KEY", "offline-alpha")
    monkeypatch.delenv("HARNESS_TEST_BETA_KEY", raising=False)

    async def scenario():
        """读取两条连接状态并提交缺少密钥的请求，返回 None，不建立运行记录。"""
        app = create_app(web, RunConfig(custom_providers=PROVIDERS), tmp_path / "records")
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            providers = (await client.get("/api/options")).json()["model_providers"]
            assert providers["custom-alpha"]["key_configured"] and not providers["custom-beta"]["key_configured"]
            denied = await submit_run(client, json={
                "workspace_id": "sample", "prompt": "检查项目",
                "config": {"provider": "custom-beta", "requested_model": "custom-beta-requested"},
            })
            assert denied.status_code == 400 and "HARNESS_TEST_BETA_KEY" in denied.json()["error"]["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,reason,attempts", [
    ("rate_limited", "model_rate_limited", 2),
    ("interrupted", "model_stream_interrupted", 1),
])
def test_provider_failure_does_not_apply_incomplete_action(tmp_path, monkeypatch, mode, reason, attempts):
    """分别注入限流和未完成的工具响应；核对停止原因、尝试次数及工作区无写入。"""
    web = app_config(tmp_path, monkeypatch)
    monkeypatch.setenv("HARNESS_TEST_BETA_KEY", "offline-qwen")

    def send(request: httpx.Request) -> httpx.Response:
        """按 mode 返回供应商限流或缺少 DONE 的工具响应，忽略测试请求正文。"""
        if mode == "rate_limited":
            return httpx.Response(429, json={"message": "离线限流"})
        tool = reply(call("write_file", path="bad.txt", content="不可执行"))
        response = model_stream_response(200, json={
            "model": "custom-beta-requested",
            "choices": [{"message": tool.message, "finish_reason": "tool_calls"}],
        })
        return httpx.Response(200, content=response.content.split(b"data: [DONE]", 1)[0])

    async def scenario():
        """通过真实运行器触发故障并核对终态，无未验证副作用。"""
        config = RunConfig(provider="custom-beta", custom_providers=PROVIDERS, tools=["write_file"], limits={"max_http_attempts_per_turn": 2})
        app = create_app(web, config, tmp_path / "records", transport=httpx.MockTransport(send))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            view = await finished(client, await submit_run(client, json={"workspace_id": "sample", "prompt": "测试异常"}))
            result = view["result"]
            assert result["stop_reason"] == reason
            assert result["http_attempts"] == attempts and result["tool_calls"] == 0
            assert not result["usage_complete"]
            assert not (web.workspaces[0].path / "bad.txt").exists()

    asyncio.run(scenario())
