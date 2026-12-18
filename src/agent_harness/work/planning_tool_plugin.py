"""贡献规划、提问和版本绑定的计划操作。"""

from agent_harness.work.planning import PLANNING_TOOLS
from agent_harness.tools.catalog import READ, ToolAccess, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """仅有规划状态写入者的执行段可展示规划工具。"""
    return host.planning is not None


async def execute(host, name, arguments, call):
    """由规划控制器校验并提交 arguments，对分页计划读取保留剩余标记。"""
    data = host.planning.execute(name, arguments)
    return tool_result(data, truncated=name == "read_plan" and not data["eof"])


PLAN_CHANGE = ToolAccess("control", planning=True, research=True, idle_workspace=True, idle_readers=True, idle_children=True)
PLUGIN = tool_plugin("tools.planning", group_tools(PLANNING_TOOLS, execute, enabled, {
    "read_plan": READ, "enter_plan_mode": PLAN_CHANGE, "submit_plan": PLAN_CHANGE,
    "ask_user_question": ToolAccess("control", planning=True, research=True),
}))
