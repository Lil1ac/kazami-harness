"""Chat Completions 供应商共用的流式协议、校验和请求生命周期。"""

import asyncio
import ssl
from copy import deepcopy
from types import TracebackType
from typing import Callable

import httpx

from agent_harness.model_selection import valid_model_key
from agent_harness.schemas import RunConfig

from agent_harness.providers.base import ModelDelta, ModelError, ModelResponse, ToolCall
from agent_harness.providers.streaming import StreamAssembler
from agent_harness.providers.connection import certificate_error, model_transport


_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
)


def _protocol_error() -> ModelError:
    """生成不包含响应正文的协议错误，供各个响应校验分支统一使用。"""
    return ModelError("model_protocol_error", "模型响应格式无效，未执行本轮工具。")


def _optional_text(payload: dict, key: str) -> str | None:
    """读取可缺省的文本字段；字段存在且非空值时必须是字符串。"""
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise _protocol_error()
    return value


def _usage(payload: object) -> dict | None:
    """筛选并校验已知 token 用量字段；缺失时返回 None，不把未知用量当作零。"""
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise _protocol_error()
    # 只保留可解释的 token 计数，未知供应商字段不进入公共契约。
    usage: dict = {}
    for field in _TOKEN_FIELDS:
        if field in payload:
            value = payload[field]
            if type(value) is not int or value < 0:
                raise _protocol_error()
            usage[field] = value
    if "prompt_tokens_details" in payload and payload["prompt_tokens_details"] is not None:
        details = payload["prompt_tokens_details"]
        if not isinstance(details, dict):
            raise _protocol_error()
        if "cached_tokens" in details and details["cached_tokens"] is not None:
            cached = details["cached_tokens"]
            if type(cached) is not int or cached < 0:
                raise _protocol_error()
            usage["prompt_tokens_details"] = {"cached_tokens": cached}  # 保留标准缓存命中数供本轮费用估算。
    if "completion_tokens_details" in payload:
        details = payload["completion_tokens_details"]
        if not isinstance(details, dict):
            raise _protocol_error()
        if "reasoning_tokens" in details:
            value = details["reasoning_tokens"]
            if type(value) is not int or value < 0:
                raise _protocol_error()
            usage["completion_tokens_details"] = {"reasoning_tokens": value}
    return usage


def _parse_response(payload: object) -> ModelResponse:
    """先提取payload中可信用量再校验内容，返回响应；内容拒绝时随ModelError保留计数，不保存正文。"""
    usage = _usage(payload.get("usage")) if isinstance(payload, dict) else None
    try:
        return _parse_message(payload)
    except ModelError as error:
        error.usage = usage
        model = payload.get("model") if isinstance(payload, dict) else None
        error.response_model = model if isinstance(model, str) and model.strip() else None
        raise


def _parse_message(payload: object) -> ModelResponse:
    """将单候选供应商响应校验为 ModelResponse，拒绝截断或无法可靠配对的调用。

    工具 ID 必须非空且不重复，结束原因必须与消息内容一致。
    本层保留原始工具参数字符串和必要 assistant 字段，参数是否合法由工具层判断。
    """
    if not isinstance(payload, dict):
        raise _protocol_error()
    model = payload.get("model")
    choices = payload.get("choices")
    if not isinstance(model, str) or not model.strip():
        raise _protocol_error()
    if not isinstance(choices, list) or len(choices) != 1:
        raise _protocol_error()
    choice = choices[0]
    if not isinstance(choice, dict):
        raise _protocol_error()
    finish_reason = choice.get("finish_reason")
    # 即便截断响应带有看似完整的工具，也不能执行可能不完整的动作。
    if finish_reason == "length":
        raise ModelError("model_output_truncated", "模型输出达到长度限制，未执行本轮工具。")
    if finish_reason == "content_filter":
        raise ModelError("model_content_filtered", "模型输出被服务端过滤，未执行本轮工具。")
    if not isinstance(finish_reason, str) or finish_reason not in {"stop", "tool_calls"}:
        raise _protocol_error()
    raw_message = choice.get("message")
    if not isinstance(raw_message, dict) or raw_message.get("role") != "assistant":
        raise _protocol_error()
    content = _optional_text(raw_message, "content")
    _optional_text(raw_message, "reasoning_content")
    raw_calls = raw_message.get("tool_calls")
    if raw_calls is not None and not isinstance(raw_calls, list):
        raise _protocol_error()
    calls: list[ToolCall] = []
    identifiers: set[str] = set()
    for raw_call in raw_calls or []:
        if not isinstance(raw_call, dict) or raw_call.get("type") != "function":
            raise _protocol_error()
        call_id = raw_call.get("id")
        function = raw_call.get("function")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in identifiers:
            raise _protocol_error()
        if not isinstance(function, dict):
            raise _protocol_error()
        name = function.get("name")
        arguments = function.get("arguments")
        if not isinstance(name, str) or not name.strip() or not isinstance(arguments, str):
            raise _protocol_error()
        identifiers.add(call_id)
        calls.append(ToolCall(call_id, name, arguments))
    if calls:
        if finish_reason != "tool_calls":
            raise _protocol_error()
    elif finish_reason != "stop" or not isinstance(content, str) or not content.strip():
        raise _protocol_error()
    # 多轮工具协议需要原样回传 reasoning_content 与工具调用，不能只留下 content。
    message = {"role": "assistant", "content": content}
    for key in ("reasoning_content", "tool_calls"):
        if key in raw_message:
            message[key] = deepcopy(raw_message[key])
    return ModelResponse(
        message=message,
        tool_calls=calls,
        finish_reason=finish_reason,
        response_model=model,
        response_id=_optional_text(payload, "id"),
        system_fingerprint=_optional_text(payload, "system_fingerprint"),
        usage=_usage(payload.get("usage")),
    )


def _http_error(status_code: int) -> ModelError:
    """把响应 status_code 转为受控错误，不读取或返回供应商错误正文。"""
    if status_code in {401, 403}:
        return ModelError("model_authentication", "模型服务拒绝认证，请检查该连接的 API Key。")
    if 300 <= status_code < 400:
        return ModelError("model_redirect", "模型端点返回重定向，请配置实际服务地址。")
    if status_code == 429:
        return ModelError("model_rate_limited", "模型服务请求过于频繁，已用完本轮重试次数。")
    if 400 <= status_code < 500:
        return ModelError("model_bad_request", "模型服务拒绝了请求，请检查模型名与请求配置。")
    if status_code >= 500:
        return ModelError("model_unavailable", "模型服务暂时不可用，已停止本轮请求。")
    return _protocol_error()


class ChatCompletionsClient:
    """在宿主绑定的端点发送流式请求，封装有界重试、超时及协议校验。"""

    def __init__(
        self,
        api_key: str,
        config: RunConfig,
        *,
        on_attempt: Callable[[int], None] | None = None,
        on_delta: Callable[[ModelDelta], None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """保存凭据、config 和测试 transport；on_attempt 观察重试，on_delta 观察真实增量，None 不通知。"""
        definition = config.custom_providers.get(config.provider)
        if definition is None or not config.requested_model:
            raise ModelError("model_not_configured", "请先添加模型服务并选择模型。")
        self.endpoint = definition.endpoint  # 只向创建客户端时绑定的地址发送请求和凭据。
        # 提前拒绝非法 header 字符，避免第三方异常包含原始凭据。
        if config.requires_model_key and not valid_model_key(api_key):
            raise ModelError("model_credentials_invalid", "模型 API 密钥格式无效，请检查当前供应商凭据。")
        self._config = config.model_copy(deep=True)
        self._on_attempt = on_attempt
        self._on_delta = on_delta  # 完整响应验证前的展示观察器，不允许执行工具。
        self._entered = False
        # 禁用环境代理与重定向，确保凭据只发送到绑定端点。
        verify = ssl.create_default_context()
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"} if config.requires_model_key else {},
            timeout=httpx.Timeout(config.limits.model_turn_timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            # Windows等平台的系统信任库可能包含受管理网络所需的根证书；仍强制验签和主机名校验。
            verify=verify,
            transport=model_transport(transport, verify),
        )

    async def __aenter__(self) -> "ChatCompletionsClient":
        """进入底层客户端的异步上下文，允许随后发送请求并复用连接池。"""
        await self._client.__aenter__()
        self._entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出异步上下文并关闭 HTTP 客户端资源，异常信息交由底层上下文处理。"""
        self._entered = False
        await self._client.__aexit__(exc_type, exc_value, traceback)

    @property
    def tracks_http_attempts(self) -> bool:
        """返回客户端是否在每次请求前同步通知宿主；用于证明本轮是否进入传输。"""
        return self._on_attempt is not None

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """流式发送 messages/tools 并返回完整响应；单轮预算覆盖读流、重试与退避。"""
        return await self._complete(messages, tools)

    async def complete_structured(self, messages: list[dict], schema: dict) -> ModelResponse:
        """用 messages 发起无工具提议，返回完整响应。仅已核实的官方模型接收 schema 约束。"""
        # 同名第三方模型未必支持约束解码，工单提取和策略生成只在已核对的连接启用约束。
        if (self.endpoint == "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"
                and self._config.requested_model == "ecnu-plus"):
            return await self._complete(messages, [], schema)
        return await self.complete(messages, [])

    async def _complete(self, messages: list[dict], tools: list[dict], schema: dict | None = None) -> ModelResponse:
        """组装 messages 和 tools 并读取响应。schema 缺省时沿用普通请求体及相同的超时、用量校验。"""
        if not self._entered:
            raise ModelError("model_not_ready", "模型客户端必须在异步上下文中使用。")
        body = {
            "model": self._config.requested_model,
            "messages": messages,
            "stream": True,
            "max_tokens": self._config.limits.model_max_output_tokens,
            **self._config.generation.request_fields(),
        }
        if tools:
            body["tools"] = tools
        elif schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "issue" if schema.get("title") == "Interpretation" else "mutation", "schema": schema,
            }}
        try:
            # 超时预算包含每次 HTTP 请求及退避，不能因重试把单轮时间扩大数倍。
            async with asyncio.timeout(self._config.limits.model_turn_timeout_seconds):
                return await self._complete_with_retries(body)
        except TimeoutError:
            raise ModelError("model_timeout", "模型轮次超时，已停止本轮请求。") from None

    async def _complete_with_retries(self, body: dict) -> ModelResponse:
        """发送 body，只有明确的临时 HTTP 状态按配置重试；读写失败即停止，成功返回完整校验结果。"""
        attempts = self._config.limits.max_http_attempts_per_turn
        for attempt in range(1, attempts + 1):
            if self._on_attempt is not None:
                self._on_attempt(attempt)
            assembler = StreamAssembler(self._on_delta)
            try:
                async with self._client.stream("POST", self.endpoint, json=body) as response:
                    if response.status_code in _RETRYABLE_STATUSES and attempt < attempts:
                        pass
                    elif response.status_code != 200:
                        raise _http_error(response.status_code)
                    else:
                        return _parse_response(await assembler.read(response))
            except httpx.RequestError as error:
                diagnostic = {"stage": "stream" if assembler.received_content else "request", "exception_type": type(error).__name__, "received_content": assembler.received_content}
                if certificate_error(error):
                    raise ModelError("model_tls_verification", "模型服务证书校验失败，请检查系统受信任证书；修正后再接续。", transport_diagnostic=diagnostic) from None
                if assembler.received_content:
                    raise ModelError("model_stream_interrupted", "模型输出连接中断，已保留收到的内容，未重新执行请求。", transport_diagnostic=diagnostic) from None
                raise ModelError("model_transport", "模型请求传输失败，已停止本轮请求。", transport_diagnostic=diagnostic) from None
            # 固定上限防止服务端 Retry-After 或连续故障消耗无界等待时间。
            await asyncio.sleep(min(0.1 * (2 ** min(attempt - 1, 4)), 1.0))
        raise ModelError("model_unavailable", "模型服务暂时不可用，已停止本轮请求。")
