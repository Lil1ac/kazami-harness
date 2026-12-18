"""编译插件阶段图并保留宿主不可缺少的执行门禁。"""

from graphlib import CycleError, TopologicalSorter

from agent_harness.runtime import completion, delegation_steps, input_steps, interaction, resume, tool_steps
from agent_harness.runtime.issue_workflow import reproduce, request_coverage
from agent_harness.runtime.contributions import CHILDREN, ROOT, component
from agent_harness.runtime.pipeline import ROLES, Component, Pipeline, Stage


BOUNDARY = component("completion.boundary", Stage.BEFORE_FINISH, interaction.completion_boundary, writes=("runtime",))
ROOT_CHECK = component("completion.verification", Stage.VERIFY, completion.verify_delivery, roles=ROOT,
                       after=(BOUNDARY.name,), reads=("candidate",), writes=("runtime", "workspace", "verification"))
CHILD_CHECK = component("completion.child_report", Stage.VERIFY, delegation_steps.verify_child_delivery, roles=CHILDREN,
                        after=(BOUNDARY.name,), reads=("candidate",), writes=("messages", "runtime"))
RESULT_GUARD = component("tool.safety", Stage.AFTER_TOOL, tool_steps.guard_tool_result, reads=("receipt",), writes=("runtime",))
COMPRESS = component("input.compress", Stage.INPUT, input_steps.compress_input, after=("delegation.handoff",),
                     after_if_present=("input.memory", "team.input"), reads=("handoff",), writes=("input", "workspace"))
HANDOFF = component("input.handoff", Stage.INPUT, input_steps.handoff_input, after=(COMPRESS.name,),
                    reads=("input", "handoff"), writes=("input",))
RESUME = component("permission.resume", Stage.START, resume.resume_action, after=("history.restore",),
                   after_if_present=("hooks.start",), writes=("messages", "runtime", "workspace", "candidate"))

# 校验实现身份。相同名称的贡献不能用来伪装验收或接续门禁。
REQUIRED = (BOUNDARY, ROOT_CHECK, CHILD_CHECK, RESULT_GUARD, COMPRESS, HANDOFF, RESUME)

# 宿主保证输入投影、预算交接、工具安全和验收；业务扩展由各自领域插件贡献。
HOST_STAGES = (
    component("plan.decision", Stage.START, resume.apply_human_decision, after_if_present=("team.restore",), writes=("runtime",)),
    component("history.restore", Stage.START, resume.restore_projection, after=("plan.decision",), reads=("messages",)),
    RESUME,
    component("issue.reproduce", Stage.START, reproduce, roles=ROOT, after=(RESUME.name,),
              reads=("session",), writes=("messages", "runtime", "workspace")),
    component("interaction.receive", Stage.INPUT, interaction.receive_input, writes=("messages", "runtime")),
    component("delegation.handoff", Stage.INPUT, delegation_steps.collect_for_handoff, after=("interaction.receive",),
              after_if_present=("command.notifications", "hooks.input", "team.guard", "delegation.pause_input"),
              writes=("messages", "runtime", "handoff")),
    COMPRESS, HANDOFF,
    component("interaction.acknowledge", Stage.RESPONSE, interaction.acknowledge_input, writes=("runtime",)),
    component("interaction.guard_tool", Stage.BEFORE_TOOL, interaction.guard_tool_input, writes=("runtime",)),
    RESULT_GUARD,
    component("plan.capture", Stage.AFTER_TOOL, tool_steps.capture_planning, after=(RESULT_GUARD.name,),
              after_if_present=("memory.review", "delegation.review"), writes=("runtime",)),
    component("interaction.settled_batch", Stage.BATCH_END, interaction.settled_batch, after=("interaction.guard_tool",), writes=("runtime",)),
    component("interaction.candidate", Stage.CANDIDATE, interaction.candidate_input, writes=("messages", "runtime")),
    component("issue.coverage", Stage.CANDIDATE, request_coverage, roles=ROOT, after=("interaction.candidate",),
              after_if_present=("team.candidate", "delegation.candidate", "command.candidate", "hooks.candidate"),
              writes=("messages", "runtime")),
    BOUNDARY, ROOT_CHECK, CHILD_CHECK,
    component("completion.repair", Stage.AFTER_FINISH, completion.repair_delivery, roles=ROOT, after=(ROOT_CHECK.name,),
              reads=("verification",), writes=("messages", "runtime")),
    component("interaction.final_check", Stage.AFTER_FINISH, interaction.invalidate_candidate,
              after_if_present=("completion.repair",), writes=("runtime",)),
)


def _order(entries: dict[str, Component], role: str) -> list[Component]:
    """按 role 过滤条目并对同阶段依赖稳定排序；缺失硬依赖、逆序跨阶段及依赖环抛 ValueError。"""
    active = {name: item for name, item in entries.items() if role in item.roles}
    earlier: set[str] = set()
    ordered = []
    for stage in Stage:
        group = {name: item for name, item in active.items() if item.stage == stage}
        graph = {name: set() for name in group}
        for name, item in group.items():
            deps = set(item.after) | (set(item.after_if_present) & active.keys())
            unresolved = deps - earlier - group.keys()
            if unresolved or set(item.before) - group.keys():
                missing = sorted(unresolved | (set(item.before) - group.keys()))
                raise ValueError(f"组件 {name} 在角色 {role} 缺少可排序的阶段依赖 {missing}")
            graph[name].update(deps & group.keys())
            for successor in item.before:
                graph[successor].add(name)
        try:
            # 先以贡献顺序加入节点，再加入边，使无约束同层的顺序也与 hash seed 无关。
            sorter = TopologicalSorter(dict.fromkeys(group, ()))
            for name, deps in graph.items():
                sorter.add(name, *sorted(deps))
            ordered.extend(group[name] for name in sorter.static_order())
        except CycleError as error:
            raise ValueError(f"角色 {role} 的阶段 {stage.value} 存在循环依赖 {error.args[1]}") from None
        earlier.update(group)
    return ordered


def compile_pipelines(plan) -> dict[str, Pipeline]:
    """将 plan 的阶段贡献编译为各角色的复用流水线；启动模型或进入工作区前拒绝无效组合。"""
    entries = plan.contributions("stages")
    owners = {name: plan.owner("stages", name) for name in entries}
    for name, item in entries.items():
        if (not isinstance(item, Component) or name != item.name or not isinstance(item.stage, Stage)
                or not item.roles or not item.roles <= ROLES):
            raise ValueError(f"插件 {owners[name]} 的阶段声明无效 {name}")
    return {role: Pipeline(_order(entries, role), REQUIRED, role, owners) for role in sorted(ROLES)}
