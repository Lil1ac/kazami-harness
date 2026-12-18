"""将本轮已有技能快照的读取和激活能力贡献给工具目录。"""

from agent_harness.context.skill_runtime import SKILL_TOOLS
from agent_harness.tools.catalog import READ, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """根据本段实际绑定的技能运行器判断 name 是否开放。"""
    return host.skill_runtime is not None and name in host.skill_runtime.names


async def execute(host, name, arguments, call):
    """使用本段核验过的技能快照激活或读取 arguments 指定的资源，并返回回执。"""
    data = (host.skill_runtime.activate(arguments.name) if name == "activate_skill"
            else host.skill_runtime.read(arguments.name, arguments.path))
    return tool_result(data)


PLUGIN = tool_plugin("tools.skills", group_tools(SKILL_TOOLS, execute, enabled, dict.fromkeys(SKILL_TOOLS, READ)),
                     requires=("skills.runtime",))
