"""由宿主 Profile 将 Python 插件编译成 CLI、Web、桌面和评测共用的能力图。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from importlib.metadata import entry_points
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from agent_harness.kernel import CompositionError, CompositionPlan, Plugin, compile_plugins

if TYPE_CHECKING:
    from agent_harness.schemas import RunConfig, RunManifest


# 基础宿主负责持久证据、预算和阶段门禁；每个业务组同时声明运行服务和可发现工具。
BUNDLES = {
    "base": ("runtime.core", "runtime.context", "runtime.loop", "model.chat", "search.text", "tools.files"),
    "commands": ("runtime.commands", "tools.commands"),
    "context": ("tools.context",),
    "planning": ("tools.planning", "tools.tasks"),
    "memory": ("runtime.memory", "tools.memory"),
    "skills": ("runtime.skills", "tools.skills"),
    "hooks": ("runtime.hooks",),
    "mcp": ("runtime.mcp", "tools.mcp"),
    "subagents": ("runtime.subagents", "tools.subagents"),
    "teams": ("runtime.teams", "tools.teams"),
}
PROFILES = {"minimal": ("base",), "workbench": tuple(BUNDLES)}  # 配置展开次序稳定，服务依赖另行排序。
_extra: ContextVar[tuple[Plugin, ...]] = ContextVar("trusted_harness_plugins", default=())  # 内嵌宿主注册仅在当前异步上下文生效。


@contextmanager
def use_plugins(*plugins: Plugin):
    """为当前宿主登记额外可信实现；需在 Profile 中显式启用，退出后撤销本次登记。"""
    token = _extra.set((*_extra.get(), *plugins))
    try:
        yield
    finally:
        _extra.reset(token)


def _registered(host: str, extras: tuple[Plugin, ...]) -> dict[str, Plugin]:
    """返回当前 host 可用实现；CLI 和评测无需导入 Web 或原生宿主。"""
    from agent_harness.runtime.plugins import RUNTIME_PLUGINS
    from agent_harness.tools.plugins import TOOL_PLUGINS
    plugins = (*RUNTIME_PLUGINS, *TOOL_PLUGINS, *extras)
    if host in {"evaluation", "web", "desktop"}:
        from agent_harness.evaluation.plugins import PLUGIN
        plugins += (PLUGIN,)
    if host in {"web", "desktop"}:
        from agent_harness.web.plugins import WEB_PLUGINS
        plugins += tuple(WEB_PLUGINS)
    catalog = {plugin.id: plugin for plugin in plugins}
    if len(catalog) != len(plugins):
        raise CompositionError("宿主登记了重复的插件标识")
    return catalog


def _external(plugin_id: str) -> Plugin:
    """按显式选择从已安装的 Python 分发包读取唯一插件入口；不搜索项目文件或下载包。"""
    matches = list(entry_points(group="agent_harness.plugins", name=plugin_id))
    if len(matches) != 1:
        raise CompositionError(f"插件未登记或入口不唯一 {plugin_id}")
    try:
        plugin = matches[0].load()
    except (ImportError, AttributeError):
        raise CompositionError(f"安装包的插件入口无法导入 {plugin_id}") from None
    if not isinstance(plugin, Plugin) or plugin.id != plugin_id:
        raise CompositionError(f"安装包的插件声明不匹配 {plugin_id}")
    return plugin


@lru_cache(maxsize=48)
def _compile(serialized: str, host: str, extras: tuple[Plugin, ...]) -> CompositionPlan:
    """按公开选择和宿主类型缓存静态图；不缓存客户端、会话、执行器或作用域资源。"""
    from agent_harness.runtime.assembly import compile_pipelines
    from agent_harness.tools.catalog import validate_tools
    selection = json.loads(serialized)
    catalog = _registered(host, extras)
    groups = [*PROFILES[selection["profile"]], *selection["bundles"]]
    if unknown := set(groups) - BUNDLES.keys():
        raise CompositionError("未知插件组 " + ", ".join(sorted(unknown)))
    excluded = set()
    for item in selection["disable"]:
        if item in {"forge.github", "forge.tapd"} and host not in {"web", "desktop"}:
            continue  # 仅宿主挂载的插件可以在共享配置中停用。
        if item not in BUNDLES and item not in catalog:
            raise CompositionError(f"停用清单中有未知插件或组 {item}")
        excluded.update(BUNDLES.get(item, (item,)))
    selected = dict.fromkeys(plugin for group in groups for plugin in BUNDLES[group] if plugin not in excluded)
    for item in selection["enable"]:
        if item.startswith("host.") or item in {"forge.github", "forge.tapd"}:
            raise CompositionError(f"宿主插件由启动入口选择 {item}")
        if item in excluded:
            raise CompositionError(f"插件与停用的业务组冲突 {item}")
        if item not in catalog:
            catalog[item] = _external(item)
        selected[item] = None
    # 宿主能力由启动入口决定，任务级配置不能将 Web 或桌面服务注入普通运行。
    if host in {"evaluation", "web", "desktop"}:
        selected["host.evaluation"] = None
    if host in {"web", "desktop"}:
        selected["host.issues"] = None
        # 两个来源独立装配，停用 GitHub 不应连带关闭 TAPD 工单导入。
        for source in ("forge.github", "forge.tapd"):
            if source not in excluded:
                selected[source] = None
        selected["host.web"] = None
    if host == "desktop":
        selected["host.desktop"] = None
    plan = compile_plugins(selection["profile"], (catalog[item] for item in selected), selection["settings"])
    validate_tools(plan)
    for key in ("agent.factory", "agent.loop", "model.factory", "context.builder", "context.compressor"):
        plan.get(key)
    try:
        plan.pipelines = MappingProxyType(compile_pipelines(plan))
    except ValueError as error:
        raise CompositionError(f"生命周期组合无效：{error}") from None
    return plan


def resolve(config: RunConfig, host: str = "run") -> CompositionPlan:
    """根据 config.plugins 解析指定 host；模型选择和角色授权不改变底层插件图。"""
    if host not in {"run", "evaluation", "web", "desktop"}:
        raise CompositionError(f"未知宿主 {host}")
    selection = json.dumps(config.plugins.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return _compile(selection, host, _extra.get())


def with_search_provider(config: RunConfig, provider: Literal["text", "python"] | None) -> RunConfig:
    """返回以 provider 选择内建检索器的独立运行配置；None 直接沿用宿主 config。

    text 使用基础组合的字面量检索，python 同时提供定义查询。先检查原装配，避免
    项目选项覆盖第三方服务、显式禁用的能力或不相容的专有设置；冲突抛 CompositionError。
    """
    if provider is None:
        return config
    if provider not in {"text", "python"}:
        raise CompositionError("未知检索器，请选择文本或 Python 检索")
    builtins = {"search.text", "search.python"}
    current = resolve(config).snapshot()["services"].get("workspace.search")
    if current not in builtins:
        raise CompositionError("当前组合未使用内建 workspace.search，项目无法替换检索器")
    if current == f"search.{provider}":
        return config.model_copy(deep=True)
    choices = config.plugins.model_dump()
    if provider == "python" and "search.python" in choices["disable"]:
        raise CompositionError("宿主已停用 search.python，请先核对插件配置")
    choices["enable"] = [key for key in choices["enable"] if key not in builtins]
    choices["disable"] = [key for key in choices["disable"] if key not in builtins]
    if provider == "python":
        choices["disable"].append("search.text")
        choices["enable"].append("search.python")
    updated = config.model_copy(deep=True)
    try:
        updated.plugins = type(config.plugins).model_validate(choices)
    except ValidationError as error:
        raise CompositionError("项目检索器与宿主插件配置冲突，请检查启用和停用清单") from error
    resolve(updated)
    return updated


def tool_catalog(config: RunConfig) -> list[dict[str, str]]:
    """返回设置页可配置的工具与来源；派生工具和作用域内外部工具在运行详情展示。"""
    from agent_harness.tools.catalog import configurable_tools
    return [{"id": row["name"], "label": row["label"], "plugin": row["plugin"]}
            for row in configurable_tools(resolve(config))]


def check_tools(config: RunConfig, plan: CompositionPlan | None = None) -> None:
    """校验可配置工具及策略所需能力；plan 缺省时解析 config，在宿主接纳前阻止无法完成的组合。"""
    from agent_harness.tools.catalog import configurable_tools
    plan = plan or resolve(config)
    allowed = {row["name"] for row in configurable_tools(plan)}
    if not set(config.tools) <= allowed:
        raise CompositionError("工具选择无效，请核对当前 Profile 的可配置工具")
    required = set()
    if config.context.compression in {"hybrid", "scoped"}:
        required.add("read_context")
    if config.context.compression == "scoped":
        required.update(("open_scope", "close_scope"))
    if config.planning_policy == "required":
        required.add("submit_plan")
    if config.mcp_tools and not plan.contributions("tool_sources").get("mcp"):
        raise CompositionError("已选择 MCP 工具，请启用提供 MCP 工具来源的插件")
    if absent := required - plan.contributions("tools").keys():
        raise CompositionError("已选运行策略缺少工具 " + ", ".join(sorted(absent)))


def check_snapshot(expected: dict, actual: dict) -> None:
    """核对排队、恢复或已冻结的清单；指纹不同时指出变更的插件，拒绝开始新副作用。"""
    if expected.get("fingerprint") == actual["fingerprint"]:
        return
    old = {row["id"]: row for row in expected.get("plugins", ())}
    new = {row["id"]: row for row in actual["plugins"]}
    changed = sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))
    raise CompositionError("运行插件组合已变化，请核对后重新提交：" + "、".join(changed or ["Profile 或贡献顺序"]))


def freeze_manifest(manifest: RunManifest, plan: CompositionPlan) -> RunManifest:
    """返回已固定装配快照的运行清单；已签定组合只允许原实现继续。"""
    check_tools(manifest.config, plan)
    current = plan.snapshot()
    if manifest.composition:
        check_snapshot(manifest.composition, current)
        return manifest
    return manifest.model_copy(update={"composition": current})
