"""贡献直属子代理的委派、查询、等待和取消操作。"""

from agent_harness.subagents.service import SUBAGENT_TOOLS
from agent_harness.tools.catalog import READ, ToolAccess, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """只有持有子代理控制器的宿主段才可委派或收拢子项。"""
    return host.subagents is not None


async def execute(host, name, arguments, call):
    """提交 name 对应的子执行动作；部分交接在回执中显式标记失败。"""
    data = await host.subagents.execute(name, arguments)
    child = data.get("subagent")
    receipt = tool_result(data, truncated=not data.get("eof", True))
    if not data.get("accepted", False) and child is not None and (child["status"] != "completed" or child["report"]["partial"]):
        receipt.update(ok=False, error={"code": "subagent_not_completed", "message": "子研究未完成，请核对状态和轨迹。"})
    return receipt


PLUGIN = tool_plugin("tools.subagents", group_tools(SUBAGENT_TOOLS, execute, enabled, {
    "delegate_readonly": ToolAccess("control", planning=True, research=True, idle_workspace=True),
    "delegate_develop": ToolAccess("control", idle_workspace=True),
    "cancel_subagent": ToolAccess("control", planning=True, research=True),
    "wait_subagents": READ, "read_subagent": READ,
}), requires=("agent.delegation",))
