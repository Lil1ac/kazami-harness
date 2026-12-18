"""验证注册事务、服务依赖与资源清理，不触发模型请求或后台进程。"""

import asyncio
from contextlib import asynccontextmanager

import pytest
from pydantic import BaseModel

from agent_harness.kernel import CompositionError, Plugin, compile_plugins


class ReaderConfig(BaseModel):
    """示例插件的公开配置。"""

    limit: int = 1  # 最多允许读取的行数，影响组合指纹。


def test_dependency_sort_validation_and_fingerprint():
    """逆序登记消费方，检查拓扑排序、来源、配置校验和重复定义诊断。"""
    def reader(ctx, config):
        """以校验的行数配置提供服务；不打开实际资源。"""
        ctx.provide("rows", config.limit)

    def consumer(ctx, config):
        """消费已声明的服务并向示例扩展点登记实现。"""
        ctx.contribute("tools", "rows", ctx.get("rows"))

    source = Plugin("reader", "1", reader, provides=("rows",), config_model=ReaderConfig)
    usage = Plugin("consumer", "2", consumer, requires=("rows",))
    first = compile_plugins("sample", [usage, source], {})
    second = compile_plugins("sample", [source, usage], {"reader": {"limit": 1}})
    assert first.snapshot() == second.snapshot()
    assert first.owner("tools", "rows") == "consumer"
    assert first.contributions("tools")["rows"] == 1
    changed = compile_plugins("sample", [usage, source], {"reader": {"limit": 2}})
    assert first.snapshot()["fingerprint"] != changed.snapshot()["fingerprint"]
    with pytest.raises(CompositionError, match="缺少服务 rows"):
        compile_plugins("sample", [usage], {})
    with pytest.raises(CompositionError, match="成环"):
        compile_plugins("sample", [Plugin("loop", "1", reader, requires=("rows",), provides=("rows",))], {})
    with pytest.raises(CompositionError, match="同时由"):
        compile_plugins("sample", [source, Plugin("other", "1", reader, provides=("rows",))], {})
    with pytest.raises(CompositionError, match="同时来自"):
        compile_plugins("sample", [source, usage, Plugin("other", "1", consumer, requires=("rows",))], {})
    with pytest.raises(CompositionError, match="未声明"):
        compile_plugins("sample", [source, Plugin("bad", "1", consumer)], {})
    with pytest.raises(CompositionError, match="配置无效"):
        compile_plugins("sample", [source], {"reader": {"limit": "private-value"}})


def test_scope_rolls_back_partial_activation_and_releases_in_reverse():
    """对同一静态图重复挂载：后一资源失败时撤销先前资源，正常退出按逆序释放。"""
    trace = []

    @asynccontextmanager
    async def first(owner):
        """先取得 owner 的资源，并在作用域结束或其他插件失败时标记释放。"""
        trace.append("open/first")
        try:
            yield
        finally:
            trace.append("close/first")

    @asynccontextmanager
    async def second(owner):
        """owner 为 fail 时模拟连接失败，正常时登记相应释放顺序。"""
        if owner == "fail":
            raise OSError("连接失败")
        trace.append("open/second")
        try:
            yield
        finally:
            trace.append("close/second")

    def setup(ctx, config):
        """登记两个 Agent 资源工厂；编译阶段不打开连接。"""
        ctx.effect("agent", "first", first)
        ctx.effect("agent", "second", second)

    plan = compile_plugins("sample", [Plugin("resources", "1", setup)], {})
    async def exercise():
        """依次模拟启动失败和多个成功的独立作用域。"""
        with pytest.raises(OSError):
            async with plan.scope("agent", "fail"):
                pytest.fail("启动失败的作用域不可用")
        async with plan.scope("agent", "ok"):
            trace.append("run")
        async with plan.scope("host"):
            assert trace[-1] == "close/first"

    asyncio.run(exercise())
    assert trace == ["open/first", "close/first", "open/first", "open/second", "run", "close/second", "close/first"]
