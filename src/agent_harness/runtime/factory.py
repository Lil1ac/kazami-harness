"""通过同一个宿主入口装配根段、受限子段及其模型循环。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from agent_harness.runtime.completion import finish_candidate
from agent_harness.runtime.agent import AgentLoop, LoopDriver
from agent_harness.runtime.environment import execution_environment
from agent_harness.runtime.pipeline import Finish, Stage, apply_decision
from agent_harness.runtime.session import prepare_session
from agent_harness.runtime.runner import AgentStopped
from agent_harness.storage.runs import StorageError
from agent_harness.tools.registry import ToolExecutor

if TYPE_CHECKING:
    from agent_harness.context.builder import ContextBuilder
    from agent_harness.kernel import CompositionPlan
    from agent_harness.providers.base import ModelClient
    from agent_harness.runtime.runner import RunContext
    from agent_harness.runtime.verifier import Verifier
    from agent_harness.schemas import RunManifest


class AgentFactoryService(Protocol):
    """agent.factory(plan) 返回的段装配契约；根与子调用相同的两个入口。"""

    plan: CompositionPlan  # 本次 Run 固定的组合，子段共享同一实例。

    def executor(self, manifest: RunManifest, runs_root: Path, *, allowed: frozenset[str] | None = None,
                 supplied: ToolExecutor | None = None) -> ToolExecutor:
        """为 manifest 返回工具执行器；子段必须提供父级上限 allowed，supplied 可注入评测适配器。"""
        ...

    async def run(self, context: RunContext, client: ModelClient, executor: ToolExecutor, *,
                  verifier: Verifier | None = None, inherited_context: ContextBuilder | None = None) -> None:
        """运行 context 到交付或中断；verifier 限根段，子段依靠 inherited_context 固定输入。"""
        ...


class AgentFactory:
    """持有一次 Run 的固定组合；每个执行段单独分配工具视图、资源及消息状态。"""

    def __init__(self, plan: CompositionPlan) -> None:
        """保存已编译的 plan；构造时不创建执行器、进程或模型连接。"""
        self.plan = plan  # 所有子段继承同一个冻结的组合，角色不能扩大可用插件集合。

    def executor(self, manifest: RunManifest, runs_root: Path, *, allowed: frozenset[str] | None = None,
                 supplied: ToolExecutor | None = None) -> ToolExecutor:
        """为 manifest 返回执行器；allowed 为父授予子段的上限，根段为 None；supplied 为宿主的评测适配器。"""
        child = manifest.delegation
        if child is not None and allowed is None:
            raise ValueError("子 Agent 必须提供父段已授权的工具集合")
        if supplied is not None:
            return supplied
        readonly = allowed if child and child.role != "develop" else None
        executor = ToolExecutor(manifest.task.workspace, runs_root, manifest.config,
                                python_execution=manifest.task.python_execution, readonly=readonly, plan=self.plan)
        executor.delegation_tools = allowed if child and child.role == "develop" else None
        return executor

    async def run(self, context: RunContext, client: ModelClient, executor: ToolExecutor, *,
                  verifier: Verifier | None = None, inherited_context: ContextBuilder | None = None) -> None:
        """用 context 的角色执行；verifier 为根验收，inherited_context 为子段固定输入，否则从历史构建。

        在段内按 Profile 激活插件资源；无论候选答复由哪个 Loop 产生，宿主都执行验收和清理。
        """
        delegation = context.manifest.delegation
        role = "root" if delegation is None else delegation.role
        pipeline = self.plan.pipelines[role]
        async with execution_environment(self.plan, context, executor) as scope:
            session = prepare_session(context, client, executor, inherited_context, verifier, self.plan, scope)
            startup = await pipeline.run(Stage.START, session)
            resume_delivery = isinstance(startup, Finish)
            if not resume_delivery:
                apply_decision(session, startup)
            while True:
                await asyncio.sleep(0)  # 无模型调用的自定义策略也要响应取消和总截止时间。
                if not resume_delivery:
                    loop: AgentLoop = self.plan.get("agent.loop")
                    driver = LoopDriver(session, pipeline)
                    try:
                        answer = await loop(driver)
                    except StorageError:
                        driver.settle_abandoned(writable=False)
                        raise  # 已无法写证据，避免用补写回执掩盖原错。
                    except BaseException:
                        driver.settle_abandoned()
                        raise
                    if driver.settle_abandoned():
                        raise AgentStopped("failed", "loop_unsettled_tools")
                    checked = await driver.check_candidate(answer)
                    if checked is None:
                        continue
                    context.result.final_answer = checked
                if not apply_decision(session, await finish_candidate(session, pipeline)):
                    return
                resume_delivery = False
