"""贡献项目记忆的只读查询和候选提议工具。"""

from dataclasses import replace

from agent_harness.memory.service import MEMORY_TOOLS
from agent_harness.tools.catalog import CONTROL, SHARED_READ, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """根据运行策略和绑定控制器开放读取或提议；关闭记忆后不会公开 Schema。"""
    return host.memory is not None and (host.config.memory.capture if name == "memory_propose" else host.config.memory.use)


def schema(host, name, parameters):
    """把本轮固定的记忆读取限制投影进 Schema；候选提议使用原定义。"""
    if name == "memory_propose":
        return MEMORY_TOOLS[name][1], parameters
    return host.memory.read_definition(name, parameters)


async def execute(host, name, arguments, call):
    """交由当前项目记忆控制器处理 arguments，并返回可分页的读取或提议回执。"""
    data = host.memory.execute(name, arguments)
    return tool_result(data, truncated=name == "memory_get" and not data["eof"])


PLUGIN = tool_plugin("tools.memory", group_tools(MEMORY_TOOLS, execute, enabled, {
    "memory_search": SHARED_READ, "memory_get": SHARED_READ, "memory_propose": replace(CONTROL, idle_readers=True),
}, schema=schema), requires=("memory.factory",))
