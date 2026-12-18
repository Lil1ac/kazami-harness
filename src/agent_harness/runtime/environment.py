"""在每段能力生效期间持有文件权限、插件资源以及子段与命令的清理栈。"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
import sys

from agent_harness.kernel import ScopeCleanupError
from agent_harness.permissions.controller import PermissionController
from agent_harness.permissions.policy import FILE_SCOPE, roots
from agent_harness.runtime.control import RuntimeControl
from agent_harness.tools.registry import ToolExecutor


@asynccontextmanager
async def owned_scope(plan, kind, context) -> AsyncIterator[AsyncExitStack]:
    """为 kind 激活 plan 的资源；返回清理栈，清理异常时使 context 保留需核对的证据。"""
    # 单独等待退出可区分业务异常和清理失败。业务异常只在资源未收拢时影响清理结论。
    owner = plan.scope(kind, context)
    try:
        stack = await owner.__aenter__()
    except ScopeCleanupError:
        context.result.cleanup_status = "incomplete"  # 挂载中途失败且先前资源未完整回滚，执行租约要保留待核对。
        raise
    try:
        yield stack
    finally:
        details = sys.exc_info()
        try:
            await owner.__aexit__(*details)
        except BaseException as error:
            # 正常上下文管理器可能重新抛出原业务异常；只有另一异常才表明资源撤销失败。
            if error is not details[1]:
                context.result.cleanup_status = "incomplete"
            raise


@asynccontextmanager
async def execution_environment(plan, context, executor) -> AsyncIterator[AsyncExitStack]:
    """为 context 绑定选中的执行段服务并返回作用域；子段、命令和文件权限以逆序释放。"""
    policy = context.manifest.config.permission_policy
    workspace = context.manifest.task.workspace.resolve()
    token = FILE_SCOPE.set((workspace, roots(workspace, policy.read_roots) if policy.read == "allow" else ()))
    try:
        async with owned_scope(plan, "agent", context) as stack:
            if isinstance(executor, ToolExecutor):
                if context.runtime_control is None:
                    context.runtime_control = RuntimeControl(context)
                if executor.permissions is None:
                    spent = context.result.permissions
                    executor.permissions = PermissionController(context, executor.planning, plan=plan)
                    if context.manifest.delegation is not None and context.manifest.permission_resume is None:
                        for field in ("spent_model_turns", "spent_tool_calls", "spent_seconds", "spent_usage", "spent_usage_complete"):
                            setattr(executor.permissions.state, field, getattr(spent, field))
                    context.result.permissions = executor.permissions.state.model_copy(deep=True)
                    context.emit("permissions_prepared", {"state": context.result.permissions.model_dump(mode="json")})
                for bind in plan.contributions("agent.bind").values():
                    bind(plan, context, executor, stack)
            yield stack
    finally:
        FILE_SCOPE.reset(token)
