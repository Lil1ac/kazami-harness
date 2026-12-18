"""随宿主发布的运行时插件目录；Profile 选择启用项，依赖与贡献由内核检查。"""

from agent_harness.context.builder import ContextBuilder
from agent_harness.context.compression import ContextCompressor
from agent_harness.context.plugin import PLUGIN as SKILLS
from agent_harness.execution.plugin import PLUGIN as COMMANDS
from agent_harness.hooks.plugin import PLUGIN as HOOKS
from agent_harness.mcp.plugin import PLUGIN as MCP
from agent_harness.memory.plugin import PLUGIN as MEMORY
from agent_harness.providers.factory import build_chat_client
from agent_harness.runtime.agent import next_candidate
from agent_harness.runtime.assembly import HOST_STAGES
from agent_harness.runtime.contributions import runtime_plugin
from agent_harness.runtime.factory import AgentFactory
from agent_harness.subagents.plugin import PLUGIN as SUBAGENTS
from agent_harness.teams.plugin import PLUGIN as TEAMS


RUNTIME_PLUGINS = (
    runtime_plugin("runtime.core", version="2", stages=HOST_STAGES, services={"agent.factory": AgentFactory}),
    runtime_plugin("runtime.context", services={"context.builder": ContextBuilder, "context.compressor": ContextCompressor}),
    runtime_plugin("runtime.loop", services={"agent.loop": next_candidate}),
    runtime_plugin("model.chat", services={"model.factory": build_chat_client}),
    MEMORY, SKILLS, COMMANDS, HOOKS, MCP, SUBAGENTS, TEAMS,
)
