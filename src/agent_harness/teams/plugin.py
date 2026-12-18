"""登记团队控制器及仅在该组合启用时运行的团队协议。"""

from agent_harness.runtime import team_steps
from agent_harness.runtime.contributions import ROOT, component, runtime_plugin
from agent_harness.runtime.pipeline import Stage
from agent_harness.teams.controller import TeamController


def prepare(plan, segment):
    """绑定根段团队或受派成员；子段用父 Run 授予的成员身份，普通只读子段无团队控制器。"""
    context, executor = segment.context, segment.executor
    delegated = context.manifest.delegation
    if delegated is not None and delegated.team_id is not None:
        executor.team = plan.get("agent.teams")(context, context.budget_parent.subagent_controller,
                                                 delegated.team_member_id, executor=executor)
    elif getattr(executor, "subagents", None) is not None:
        executor.team = plan.get("agent.teams")(context, executor.subagents)
        executor.subagents.team = executor.team
        executor.team.reconcile()


PLUGIN = runtime_plugin("runtime.teams", prepare=prepare, services={"agent.teams": TeamController}, requires=("agent.delegation",), stages=(
    component("team.restore", Stage.START, team_steps.restore_team_input, writes=("messages",)),
    component("team.guard", Stage.INPUT, team_steps.guard_team, roles=ROOT, after=("interaction.receive",),
              after_if_present=("hooks.input", "command.notifications"), writes=("runtime",)),
    component("team.input", Stage.INPUT, team_steps.team_input, after=("delegation.handoff",),
              after_if_present=("input.memory",), writes=("messages", "runtime")),
    component("team.acknowledge", Stage.RESPONSE, team_steps.acknowledge_team, after=("interaction.acknowledge",), writes=("runtime",)),
    component("team.candidate", Stage.CANDIDATE, team_steps.candidate_team, roles=ROOT, after=("delegation.candidate",),
              reads=("candidate",), writes=("runtime",)),
))
