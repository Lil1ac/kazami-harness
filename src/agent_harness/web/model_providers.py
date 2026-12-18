"""使用合成消息探测已登记的自定义模型，不读取项目或执行工具。"""

import asyncio
import json
import ssl

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from agent_harness.model_selection import ModelId, ModelProvider, ModelVersion, valid_model_key
from agent_harness.providers.base import ModelError
from agent_harness.providers.factory import create_model_client
from agent_harness.schemas import DataModel, RunConfig
from agent_harness.web.service import WebRunManager, WebServiceError

_PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "harness_probe",
        "description": "Return a fixed marker for a connectivity check.",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
    },
}  # 只用来检查模型的工具调用格式，从不进入 Runner 工具分发。


class CatalogRequest(DataModel):
    """目录操作必须绑定页面当前展示的服务商版本。"""

    version: ModelVersion  # 页面已确认的连接版本。


class ModelProbeRequest(CatalogRequest):
    """使用宿主的合成消息测试指定对话模型。"""

    requested_model: ModelId | None = None  # 省略使用此连接的默认对话模型。


def install_model_routes(app: FastAPI, manager: WebRunManager) -> None:
    """注册已登记自定义端点的探测入口，每个宿主同时只运行一次。"""
    lock = asyncio.Lock()

    @app.post("/api/model-providers/{provider}/discover")
    async def discover(provider: ModelProvider, body: CatalogRequest) -> dict:
        """读取 provider 的兼容模型列表并返回 ID 和登记用途；body 固定连接版本，发现结果供用户选择保存。"""
        manager.check_model_versions({provider: body.version})
        definition = manager.run_config.custom_providers[provider]
        config = RunConfig(provider=provider, custom_providers={provider: definition})
        key = manager.api_key(config)
        if config.requires_model_key and not valid_model_key(key):
            raise WebServiceError(400, "model_credentials_invalid", "请先配置此服务商的 API Key。")
        headers = {"Authorization": f"Bearer {key}"} if config.requires_model_key else {}
        try:
            async with asyncio.timeout(20), httpx.AsyncClient(
                transport=manager._transport, follow_redirects=False, trust_env=False, verify=ssl.create_default_context(),
            ) as client, client.stream("GET", definition.base_url + "/models", headers=headers) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 1024 * 1024:
                        raise ValueError
                    content.extend(chunk)
                data = json.loads(content)
                if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                    raise ValueError
                identifier = TypeAdapter(ModelId)
                ids = dict.fromkeys(identifier.validate_python(row["id"], strict=True) for row in data["data"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401, 403}:
                raise WebServiceError(400, "model_authentication", "模型目录认证失败，请检查当前服务商凭据。") from None
            raise WebServiceError(502, "model_catalog_unavailable", "服务商未返回模型目录，可手工登记模型 ID。") from None
        except (httpx.HTTPError, TimeoutError):
            raise WebServiceError(502, "model_transport", "连接模型目录失败，请检查服务地址及网络。") from None
        except (KeyError, ValueError, TypeError, RecursionError):
            raise WebServiceError(502, "model_protocol_error", "服务商模型目录格式无效，可手工登记模型 ID。") from None
        manager.check_model_versions({provider: body.version})
        return {"models": [{"id": model, "kind": definition.model_kinds.get(model, "chat" if model in definition.model_ids else "unknown")}
                           for model in ids]}

    @app.post("/api/model-providers/{provider}/probe")
    async def probe(provider: ModelProvider, body: ModelProbeRequest) -> dict:
        """用两次有界请求检查 provider 的正文流和工具流，返回受控状态。"""
        if lock.locked():
            raise WebServiceError(409, "model_probe_busy", "已有连接测试正在运行。")
        async with lock:
            manager.check_model_versions({provider: body.version})
            definition = manager.run_config.custom_providers[provider]
            model = body.requested_model or definition.default_model
            if not definition.supports_chat(model):
                raise WebServiceError(422, "model_not_chat", "请选择已登记的对话模型进行连接测试。")
            config = RunConfig(provider=provider, requested_model=model, custom_providers={provider: definition},
                               limits={"max_http_attempts_per_turn": 1, "model_turn_timeout_seconds": 20.0, "model_max_output_tokens": 128})
            status = {"connection": "not_tested", "authentication": "not_required" if not config.requires_model_key else "not_tested",
                      "stream": "not_tested", "tools": "not_tested", "error_code": None}
            try:
                async with create_model_client(config, manager.api_key(config), transport=manager._transport) as client:
                    response = await client.complete([{"role": "user", "content": "Reply with the word OK."}], [])
                    if response.tool_calls or not response.message["content"]:
                        raise ModelError("model_protocol_error", "连接测试未收到正文。")
                    status.update(connection="passed", stream="passed")
                    if config.requires_model_key:
                        status["authentication"] = "passed"
                    manager.check_model_versions({provider: body.version})
                    response = await client.complete(
                        [{"role": "user", "content": 'Call the harness_probe tool with value "ok".'}], [_PROBE_TOOL],
                    )
                    if len(response.tool_calls) == 1:
                        tool = response.tool_calls[0]
                        if tool.name == "harness_probe" and json.loads(tool.arguments_json) == {"value": "ok"}:
                            return {**status, "tools": "passed"}
                    return {**status, "tools": "failed", "error_code": "model_probe_tool_missing"}
            except ValueError:
                return {**status, "tools": "failed", "error_code": "model_protocol_error"}
            except ModelError as error:
                if status["stream"] == "passed":
                    status["tools"] = "failed"
                elif error.code == "model_credentials_invalid":
                    status["authentication"] = "failed"
                elif error.code == "model_authentication":
                    status.update(connection="passed", authentication="failed")
                elif error.code in {"model_transport", "model_tls_verification", "model_timeout"}:
                    status["connection"] = "failed"
                else:
                    status.update(connection="passed", stream="failed")
                return {**status, "error_code": error.code}
