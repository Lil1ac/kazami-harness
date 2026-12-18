"""装配每段独立的项目记忆控制器与相关阶段。"""

from agent_harness.memory.service import MemoryController, MemoryError
from agent_harness.runtime import input_steps, tool_steps
from agent_harness.runtime.contributions import component, runtime_plugin
from agent_harness.runtime.pipeline import Stage


def prepare(plan, segment):
    """把固定记忆归属装入 segment；子段沿用已复制的快照，根段按清单读取一次。"""
    from agent_harness.runtime.runner import AgentStopped
    context = segment.context
    try:
        memory = (segment.inherited.memory if segment.inherited is not None
                  else plan.get("memory.factory")(context.runs_root, context.manifest, context.emit))
    except MemoryError as error:
        context.emit("memory_failed", {"code": error.code, "message": error.message})
        raise AgentStopped("failed", error.code) from None
    segment.executor.memory = segment.builder.memory = memory


PLUGIN = runtime_plugin("runtime.memory", prepare=prepare, services={"memory.factory": MemoryController}, stages=(
    component("input.memory", Stage.INPUT, input_steps.select_memory, after=("delegation.handoff",),
              reads=("messages", "turn"), writes=("memory",)),
    component("memory.review", Stage.AFTER_TOOL, tool_steps.review_memory_change, after=("tool.safety",),
              after_if_present=("delegation.review",), reads=("receipt",)),
))
