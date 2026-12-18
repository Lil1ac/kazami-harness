"""注册 MCP 动态工具来源；每一段由固定并核验的连接定义展开。"""

from agent_harness.kernel import Plugin
from agent_harness.tools.catalog import DynamicTool, ToolInvocation, tool_error


def definitions(host) -> dict[str, DynamicTool]:
    """将当前段已核验的 MCP 目录转换为带 Schema、执行入口和角色限制的工具贡献。"""
    if host.mcp is None:
        return {}
    result = {}
    for schema in host.mcp.definitions:
        name = schema["function"]["name"]
        item = host.mcp.entries[name]
        title = f"{item['record']['config']['label']} / {item['tool']['name']}"
        result[name] = DynamicTool(schema, title, host.mcp.research(name), execute)
    return result


async def execute(host, name: str, arguments_json: str, call: ToolInvocation, *, hooked: bool = False) -> dict:
    """校验本轮外部 name/arguments_json 后统一审批及 Hook；返回回执，未获准前不连接服务。"""
    if host.mcp is None or name not in host._enabled_names() or host.permissions is None:
        return tool_error("unknown_tool", "该外部工具未在本轮开放。")
    arguments = host.mcp.validate(name, arguments_json)
    if host.permissions.decision(name) == "deny":
        return tool_error("permission_denied", "宿主、研究、子执行或自动化权限禁止此外部工具。")
    if not host.mcp.research(name) and (host.commands is not None and host.commands.workspace in host.commands.gates or host.subagents is not None and host.subagents.active):
        return tool_error("workspace_command_active", "请先收拢活动命令和子执行，再使用可能修改现场的外部工具。")
    if host.hooks is not None and host.hooks.definitions and not hooked:
        async def original_operation():
            """重新校验同一外部调用；返回回执，不沿用 Hook 前的授权决定。"""
            return await execute(host, name, arguments_json, call, hooked=True)
        return await host.hooks.tool(name, arguments_json, original_operation, call_id=call.call_id)
    pending = host.permissions.check(name, arguments, call.call_id, hook_operation=host.hooks.origin if host.hooks else None)
    if pending:
        return {"ok": False, "data": {"action_id": pending["id"]}, "error": {"code": "approval_required", "message": "外部工具尚未调用，等待本次参数批准。"}, "truncated": False}
    if host.team is not None:
        host.team.check_member()
    host._started(call)
    return await host.mcp.execute(name, arguments)


def setup(ctx, config) -> None:
    """将 MCP 工具目录提供给 ctx；config 留给宿主连接和本轮批准策略。"""
    ctx.contribute("tool_sources", "mcp", definitions)


PLUGIN = Plugin("tools.mcp", "1", setup, requires=("mcp.factory",))
