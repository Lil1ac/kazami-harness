"""贡献固定历史证据回读和上下文作用域工具。"""

from agent_harness.context.archive import ReadContextArguments
from agent_harness.context.scopes import OpenScope, SCOPE_TOOLS, scope_receipt
from agent_harness.tools.catalog import READ, SHARED_READ, ToolDefinition, group_tools, tool_error, tool_plugin, tool_result


def archive_enabled(host, name) -> bool:
    """返回是否已配置历史证据归档；未绑定归档的独立测试执行器会返回受控错误。"""
    return host.config.context.compression != "off"


def scopes_enabled(host, name) -> bool:
    """仅 scoped 策略开放作用域回执；其他压缩策略没有此能力。"""
    return host.config.context.compression == "scoped"


async def read_archive(host, name, arguments, call):
    """按 arguments 的引用和分页位置读取本段归档，未绑定时返回受控错误。"""
    if host.context_archive is None:
        return tool_error("context_not_ready", "历史证据尚未绑定。")
    data = host.context_archive.read(arguments)
    return tool_result(data, truncated=not data["eof"])


async def scope(host, name, arguments, call):
    """核验任务关联和当前栈后生成作用域回执，供后续消息投影重建。"""
    if host.context_archive is None or host.context_messages is None:
        return tool_error("context_not_ready", "子任务尚未绑定当前会话。")
    if isinstance(arguments, OpenScope) and arguments.task_id is not None:
        if host.tasks is None:
            return tool_error("task_not_found", "当前运行没有可关联的任务清单。")
        host.tasks.service.get(arguments.task_id)
    return tool_result(scope_receipt(arguments, host.context_messages, host.context_archive))


PLUGIN = tool_plugin("tools.context", (
    ToolDefinition("read_context", ReadContextArguments, "只读ctx引用的历史证据，按UTF-8字节分页。使用next_offset继续；不会执行历史命令，也不代表当前文件状态。",
                   read_archive, SHARED_READ, enabled=archive_enabled),
    *group_tools(SCOPE_TOOLS, scope, scopes_enabled, dict.fromkeys(SCOPE_TOOLS, READ)),
))
