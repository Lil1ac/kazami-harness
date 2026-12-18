"""贡献团队协调能力，成员工具由已绑定的团队身份决定。"""

from agent_harness.teams.models import TEAM_TOOLS
from agent_harness.tools.catalog import CONTROL, READ, ToolAccess, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """返回当前团队身份是否开放 name；负责人和成员各有独立视图。"""
    return host.team is not None and name in host.team.names


async def execute(host, name, arguments, call):
    """以当前调用编号提交幂等团队动作，并返回真实状态回执。"""
    return tool_result(await host.team.execute(name, arguments, call_id=call.call_id))


PLUGIN = tool_plugin("tools.teams", group_tools(TEAM_TOOLS, execute, enabled, {
    "team_create": CONTROL, "team_add_member": CONTROL, "team_offer_task": CONTROL,
    "team_dispatch": ToolAccess("control", idle_workspace=True),
    "team_send_message": CONTROL, "team_get": READ, "team_stop": CONTROL,
}), requires=("agent.teams",))
