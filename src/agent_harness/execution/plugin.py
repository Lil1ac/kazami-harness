"""登记后台命令的运行段工厂、通知及收尾步骤。"""

from agent_harness.execution.commands import CommandController
from agent_harness.runtime import background
from agent_harness.runtime.contributions import component, runtime_plugin
from agent_harness.runtime.pipeline import Stage


def bind(plan, context, executor, stack):
    """创建 context 的命令控制器；stack 退出时先收拢进程再撤销父 Run 的命令归属。"""
    executor.commands = plan.get("commands.factory")(context, executor)
    context.command_controller = executor.commands
    active = (context.budget_parent or context).command_controllers
    identifier = str(context.manifest.run_id)
    active[identifier] = executor.commands
    stack.callback(active.pop, identifier, None)
    stack.push_async_callback(executor.commands.settle, stop=True)


PLUGIN = runtime_plugin("runtime.commands", bind=bind, services={"commands.factory": CommandController}, stages=(
    component("command.notifications", Stage.INPUT, background.command_input, after=("interaction.receive",), writes=("messages",)),
    component("command.candidate", Stage.CANDIDATE, background.settle_candidate_commands, after=("interaction.candidate",), writes=("messages",)),
))
