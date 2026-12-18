"""声明角色阶段及其业务插件的可替换服务。"""

from agent_harness.kernel import Plugin
from agent_harness.runtime.pipeline import ROLES, Component
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_harness.context.builder import ContextBuilder
    from agent_harness.providers.base import ModelClient
    from agent_harness.runtime.runner import RunContext
    from agent_harness.tools.registry import ToolExecutor


ROOT = frozenset({"root"})  # 根运行负责独立项目验收。
CHILDREN = ROLES - ROOT  # 子运行以角色交接为完成条件。
DEVELOP = frozenset({"develop"})  # 开发子段受父级暂停控制。


def component(name, stage, run, *, roles=ROLES, after=(), after_if_present=(), before=(), reads=(), writes=()):
    """用 name 标识 stage 上的 run；roles 限定角色，先后关系及读写事实参与编译，返回不可变贡献。"""
    return Component(name, stage, run, roles=roles, after=tuple(after), reads=frozenset(reads),
                     writes=frozenset(writes), after_if_present=tuple(after_if_present), before=tuple(before))


@dataclass(frozen=True)
class SessionSetup:
    """输入历史已核验、首次请求尚未构建时，领域插件可用的本段依赖。"""

    context: "RunContext"  # 本段计量和持久证据归属。
    client: "ModelClient"  # 根段已打开的客户端，子段根据角色选择共享或单独建立。
    executor: "ToolExecutor"  # 本段执行器，离线评测可提供受限适配器。
    builder: "ContextBuilder"  # 尚未投影首条消息的输入构建器。
    inherited: "ContextBuilder | None"  # 子段固定的输入快照，根段为空。
    scope: AsyncExitStack  # 所有新增资源在此登记，后续步骤失败也能释放。


def runtime_plugin(identifier, *, version="1", stages=(), services=None, requires=(), bind=None, prepare=None):
    """构造领域插件；version 固定运行实现版本，stages 为阶段，services 为工厂，bind 绑定段资源，prepare 在首条输入投影前运行。"""
    services = dict(services or {})

    def setup(ctx, config):
        """向本次装配 ctx 登记服务及阶段；这些内建插件无专有配置，初始化期间不打开资源。"""
        for key, provider in services.items():
            ctx.provide(key, provider)
        for step in stages:
            ctx.contribute("stages", step.name, step)
        if bind is not None:
            ctx.contribute("agent.bind", identifier, bind)
        if prepare is not None:
            ctx.contribute("agent.prepare", identifier, prepare)

    return Plugin(identifier, version, setup, requires=tuple(requires), provides=tuple(services))
