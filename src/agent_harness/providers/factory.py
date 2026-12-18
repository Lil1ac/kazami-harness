"""在宿主侧根据冻结配置选择模型客户端和凭据。"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

import httpx

from agent_harness.providers.base import ModelClient, ModelDelta
from agent_harness.providers.chat import ChatCompletionsClient
from agent_harness.schemas import RunConfig


class ModelFactory(Protocol):
    """model.factory 服务的类型；每次调用产生一个可关闭的模型连接，密钥不离开调用边界。"""

    def __call__(self, config: RunConfig, api_key: str, *, on_attempt: Callable[[int], None] | None = None,
                 on_delta: Callable[[ModelDelta], None] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> AbstractAsyncContextManager[ModelClient]:
        """用 config 和本次 api_key 建立未打开的客户端；回调和测试传输为空时采用适配器默认值。"""
        ...

def build_chat_client(
    config: RunConfig,
    api_key: str,
    *,
    on_attempt: Callable[[int], None] | None = None,
    on_delta: Callable[[ModelDelta], None] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ChatCompletionsClient:
    """用 config 中已登记的端点构造未打开的兼容客户端。

    api_key 仅用于该供应商认证；回调分别记录 HTTP 尝试和可展示增量。
    transport 为测试注入，None 使用真实 HTTPS。调用方负责异步关闭客户端。
    """
    return ChatCompletionsClient(api_key, config, on_attempt=on_attempt, on_delta=on_delta, transport=transport)


def create_model_client(config: RunConfig, api_key: str, *, on_attempt: Callable[[int], None] | None = None,
                        on_delta: Callable[[ModelDelta], None] | None = None,
                        transport: httpx.AsyncBaseTransport | None = None) -> AbstractAsyncContextManager[ModelClient]:
    """通过 config 选中的模型工厂创建客户端；回调或传输为 None 时采用适配器默认值，调用方负责关闭。"""
    from agent_harness.composition import resolve
    factory: ModelFactory = resolve(config).get("model.factory")
    return factory(config, api_key, on_attempt=on_attempt, on_delta=on_delta, transport=transport)
