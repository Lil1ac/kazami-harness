"""登记技能索引与按执行段绑定的资源读取器。"""

from agent_harness.context.skill_library import SkillLibrary
from agent_harness.context.skill_runtime import SkillRuntime
from agent_harness.runtime.contributions import runtime_plugin

PLUGIN = runtime_plugin("runtime.skills", services={"skills.library": SkillLibrary, "skills.runtime": SkillRuntime})
