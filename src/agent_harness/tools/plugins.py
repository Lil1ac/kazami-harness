"""随程序分发的受信任工具插件，显式导入保证桌面冻结包也能收集实现。"""

from agent_harness.tools import file_plugin, command_plugin, search_plugin
from agent_harness.context import tool_plugin as context_tools, skill_tool_plugin as skill_tools
from agent_harness.memory import tool_plugin as memory_tools
from agent_harness.work import planning_tool_plugin, task_tool_plugin
from agent_harness.subagents import tool_plugin as subagent_tools
from agent_harness.teams import tool_plugin as team_tools
from agent_harness.mcp import tool_plugin as mcp_tools


TOOL_PLUGINS = (search_plugin.TEXT, search_plugin.PYTHON, file_plugin.PLUGIN, command_plugin.PLUGIN, context_tools.PLUGIN, skill_tools.PLUGIN,
                memory_tools.PLUGIN, planning_tool_plugin.PLUGIN, task_tool_plugin.PLUGIN, subagent_tools.PLUGIN,
                team_tools.PLUGIN, mcp_tools.PLUGIN)
