"""登记子运行控制器，以及由父子交接实际使用的阶段贡献。"""

from agent_harness.runtime import delegation_steps
from agent_harness.runtime.contributions import DEVELOP, ROOT, component, runtime_plugin
from agent_harness.runtime.pipeline import Stage
from agent_harness.subagents.service import SubagentController
from agent_harness.tools.registry import ToolExecutor


def prepare(plan, segment):
    """仅为允许委派的根段安装控制器；在安装后立即将 close 加入段资源栈。"""
    context, executor = segment.context, segment.executor
    if (isinstance(executor, ToolExecutor) and context.manifest.delegation is None
            and executor.readonly is None and set(context.manifest.config.tools).intersection(executor.allowed_for("explore"))):
        executor.subagents = plan.get("agent.delegation")(context, segment.client, executor)
        segment.scope.push_async_callback(executor.subagents.close)
        context.subagent_controller = executor.subagents


PLUGIN = runtime_plugin("runtime.subagents", prepare=prepare, services={"agent.delegation": SubagentController}, stages=(
    component("delegation.resume", Stage.START, delegation_steps.resume_children, roles=ROOT, after=("permission.resume",), writes=("messages", "workspace")),
    component("delegation.pause_input", Stage.INPUT, delegation_steps.guard_child_pause, roles=DEVELOP,
              after=("interaction.receive",), after_if_present=("hooks.input", "command.notifications"), writes=("runtime",)),
    component("delegation.check", Stage.RESPONSE, delegation_steps.check_child_errors, roles=ROOT, after=("interaction.acknowledge",),
              after_if_present=("team.acknowledge",), writes=("runtime",)),
    component("delegation.pause_tool", Stage.BEFORE_TOOL, delegation_steps.guard_child_pause, roles=DEVELOP, after=("interaction.guard_tool",), writes=("runtime",)),
    component("delegation.accept", Stage.BEFORE_TOOL, delegation_steps.note_delegation, roles=ROOT, after=("interaction.guard_tool",), reads=("tool",), writes=("runtime",)),
    component("delegation.review", Stage.AFTER_TOOL, delegation_steps.review_delegation, roles=ROOT, after=("tool.safety",), reads=("tool", "receipt"), writes=("runtime",)),
    component("delegation.candidate", Stage.CANDIDATE, delegation_steps.collect_candidate_reports, roles=ROOT, after=("interaction.candidate",),
              after_if_present=("hooks.candidate", "command.candidate"), writes=("messages",)),
))
