"""装配只属于本执行段的 Hook 调度器及运行阶段。"""

from agent_harness.hooks.controller import HookController
from agent_harness.runtime import background
from agent_harness.runtime.contributions import component, runtime_plugin
from agent_harness.runtime.pipeline import Stage


def bind(plan, context, executor, stack):
    """为本段 executor 绑定 Hook 调度器并写入固定快照；命令资源由工作区进程管理器收拢。"""
    executor.hooks = plan.get("hooks.factory")(context, executor)
    context.hooks = executor.hooks
    context.emit("hooks_prepared", {"hooks": executor.hooks.snapshot})


PLUGIN = runtime_plugin("runtime.hooks", bind=bind, services={"hooks.factory": HookController}, stages=(
    component("hooks.start", Stage.START, background.run_start_hook, after=("history.restore",), writes=("messages", "workspace")),
    component("hooks.input", Stage.INPUT, background.hook_input, after=("interaction.receive",),
              after_if_present=("command.notifications",), writes=("messages", "workspace")),
    component("hooks.candidate", Stage.CANDIDATE, background.candidate_hooks, after=("interaction.candidate",),
              after_if_present=("command.candidate",), writes=("messages", "workspace")),
    component("hooks.stop", Stage.BEFORE_FINISH, background.stop_hook, after=("completion.boundary",),
              reads=("candidate",), writes=("messages", "runtime", "workspace")),
))
