"""受信任插件的声明、依赖校验、作用域和可追溯装配。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError


class CompositionError(ValueError):
    """报告装配或来源冲突；错误只包含公开的组件标识。"""


class ScopeCleanupError(RuntimeError):
    """作用域已尝试逆序清理但未能确认成功；宿主据此保留执行租约的待核对状态。"""


@dataclass(frozen=True)
class Plugin:
    """宿主登记的一种实现；setup 只登记贡献，资源在作用域生效时打开。"""

    id: str  # 稳定插件名，供组合和诊断引用。
    version: str  # 实现或协议变化时更新，参与审批接续指纹。
    setup: Callable[[Registration, Any], None]  # 同步接收注册上下文及校验后的公开配置。
    requires: tuple[str, ...] = ()  # 启动前须已提供的服务键。
    provides: tuple[str, ...] = ()  # 由本插件独占提供的服务键。
    config_model: type[BaseModel] | None = None  # None 表示插件没有配置项。


class Registration:
    """仅在 setup 期间有效的注册事务，每个定义都绑定一个所有者。"""

    def __init__(self, plugin: Plugin, available: Mapping[str, Any]):
        """用已挂载的 available 为 plugin 创建私有暂存区，提交前不影响其他插件。"""
        self._plugin = plugin  # 当前插件及其声明。
        self._available = available  # 已完成注册的服务，用声明的键读取。
        self._services: dict[str, Any] = {}  # 本次提供的服务。
        self._items: dict[tuple[str, str], Any] = {}  # 本次贡献，按扩展点和局部名称定位。

    def get(self, key: str) -> Any:
        """返回声明依赖 key 的实现；未声明的读取在装配时失败。"""
        if key not in self._plugin.requires:
            raise CompositionError(f"{self._plugin.id} 读取了未声明的服务 {key}")
        return self._available[key]

    def provide(self, key: str, value: Any) -> None:
        """登记声明过的非空服务 value，同一 key 只能提供一次。"""
        if key not in self._plugin.provides or key in self._services or value is None:
            raise CompositionError(f"{self._plugin.id} 的服务注册无效 {key}")
        self._services[key] = value

    def contribute(self, kind: str, name: str, value: Any) -> None:
        """向 kind 扩展点登记具名贡献；相同名称的覆盖会破坏来源追踪，因此拒绝。"""
        if not kind or not name or value is None or (kind, name) in self._items:
            raise CompositionError(f"{self._plugin.id} 的贡献注册无效 {kind}/{name}")
        self._items[kind, name] = value

    def effect(self, scope: str, name: str, factory: Callable) -> None:
        """登记资源上下文工厂；factory(owner) 须返回异步上下文管理器，按作用域逆序退出。"""
        if scope not in {"host", "run", "agent"}:
            raise CompositionError(f"未知插件作用域 {scope}")
        self.contribute(f"effects.{scope}", name, factory)


def _digest(value: object) -> str:
    """对公开的可序列化 value 计算稳定摘要，忽略对象键次序，保留数组顺序。"""
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class CompositionPlan:
    """一次确定性编译的结果；服务和贡献只读，资源按每次进入的作用域创建。"""

    def __init__(self, profile: str, plugins: list[Plugin], settings: dict,
                 services: dict, providers: dict, contributions: dict, origins: dict):
        """冻结 profile 的插件、设置摘要、服务和贡献；参数均来自已完成的装配事务。"""
        self.profile = profile  # 可读的组合名称。
        self._plugins = {plugin.id: plugin for plugin in plugins}  # 保留真实装配顺序。
        self._services = MappingProxyType(services)  # 不可写的服务索引。
        self._providers = providers  # 每个服务唯一来源。
        self._contributions = {kind: MappingProxyType(items) for kind, items in contributions.items()}  # 各扩展点的已登记定义。
        self._origins = origins  # 按扩展点和名称索引来源插件。
        self._settings = {key: _digest(value) for key, value in settings.items()}  # 持久记录只包含配置摘要。
        self.pipelines: Mapping = MappingProxyType({})  # 由运行时在组合发布前一次性编译各角色。

    def has(self, plugin_id: str) -> bool:
        """判断 plugin_id 是否在当前组合内启用。"""
        return plugin_id in self._plugins

    def has_service(self, key: str) -> bool:
        """判断服务 key 是否存在，供可选业务能力选择实现。"""
        return key in self._services

    def get(self, key: str) -> Any:
        """返回单实现服务 key，缺失时给出明确的组合错误。"""
        if key not in self._services:
            raise CompositionError(f"缺少必需服务 {key}")
        return self._services[key]

    def contributions(self, kind: str) -> Mapping:
        """返回 kind 的只读注册表；空扩展点返回空映射。"""
        return self._contributions.get(kind, MappingProxyType({}))

    def owner(self, kind: str, name: str) -> str:
        """返回已登记 kind/name 的插件 ID；未登记的键抛 KeyError。"""
        return self._origins[kind, name]

    @asynccontextmanager
    async def scope(self, kind: str = "agent", context: Any = None):
        """为 kind 作用域创建释放栈，context 是宿主或运行对象；异常时也撤销先前资源。"""
        if kind not in {"host", "run", "agent"}:
            raise CompositionError(f"未知插件作用域 {kind}")
        stack = AsyncExitStack()
        try:
            for factory in self.contributions(f"effects.{kind}").values():
                await stack.enter_async_context(factory(context))
            yield stack
        except BaseException as original:
            # 挂载阶段失败时上下文还未交给调用方，须在这里区分启动失败和回滚失败。
            try:
                await stack.__aexit__(type(original), original, original.__traceback__)
            except BaseException as cleanup:
                if cleanup is original:
                    raise
                raise ScopeCleanupError(f"{kind} 作用域回滚未完成") from cleanup
            raise
        else:
            try:
                await stack.aclose()
            except BaseException as cleanup:
                raise ScopeCleanupError(f"{kind} 作用域资源未能全部释放") from cleanup

    def snapshot(self) -> dict:
        """返回可独立序列化的来源、执行顺序和指纹；不返回配置值、凭据或运行实例。"""
        data = {
            "profile": self.profile,
            "plugins": [{"id": item.id, "version": item.version, "requires": list(item.requires),
                         "provides": list(item.provides), "config_digest": self._settings[item.id]}
                        for item in self._plugins.values()],
            "services": dict(self._providers),
        }
        for kind in ("tools", "stages"):
            data[kind] = [{"id": name, "plugin": self.owner(kind, name)} for name in self.contributions(kind)]
        data["roles"] = {role: {stage.value: [item.name for item in entries] for stage, entries in pipeline.stages.items() if entries}
                         for role, pipeline in sorted(self.pipelines.items())}
        return {**data, "fingerprint": _digest(data)}


def compile_plugins(profile: str, plugins: Iterable[Plugin], settings: Mapping[str, dict]) -> CompositionPlan:
    """校验 profile 选中的插件、配置和依赖图，按声明顺序稳定拓扑排序；任一错误均不发布部分结果。"""
    selected: dict[str, Plugin] = {}
    providers: dict[str, str] = {}
    configs: dict[str, Any] = {}
    public_settings = {}
    for plugin in plugins:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,95}", plugin.id) or not re.fullmatch(r"[0-9A-Za-z_.+-]{1,96}", plugin.version) or plugin.id in selected:
            raise CompositionError(f"插件标识或版本无效、重复 {plugin.id}")
        selected[plugin.id] = plugin
        for key in plugin.provides:
            if key in providers:
                raise CompositionError(f"服务 {key} 同时由 {providers[key]} 和 {plugin.id} 提供")
            providers[key] = plugin.id
        raw = settings.get(plugin.id, {})
        if raw and not plugin.config_model:
            raise CompositionError(f"插件 {plugin.id} 不接受配置项")
        try:
            configs[plugin.id] = plugin.config_model.model_validate(raw) if plugin.config_model else {}
        except ValidationError:
            raise CompositionError(f"插件 {plugin.id} 配置无效") from None
        public_settings[plugin.id] = configs[plugin.id].model_dump(mode="json") if plugin.config_model else {}
    if unknown := set(settings) - selected.keys():
        raise CompositionError("配置指向未启用插件 " + ", ".join(sorted(unknown)))

    order: list[Plugin] = []
    done: set[str] = set()
    pending: list[str] = []

    def visit(plugin: Plugin) -> None:
        """递归解析 plugin 的提供者；pending 仅含当前调用路径，用于给出依赖环。"""
        if plugin.id in pending:
            raise CompositionError("插件依赖成环 " + " → ".join([*pending, plugin.id]))
        if plugin.id in done:
            return
        pending.append(plugin.id)
        for key in plugin.requires:
            if key not in providers:
                raise CompositionError(f"插件 {plugin.id} 缺少服务 {key}")
            visit(selected[providers[key]])
        pending.pop()
        done.add(plugin.id)
        order.append(plugin)

    for plugin in selected.values():
        visit(plugin)
    services, contributions, origins = {}, {}, {}
    for plugin in order:
        ctx = Registration(plugin, MappingProxyType(services))
        try:
            plugin.setup(ctx, configs[plugin.id])
        except CompositionError:
            raise
        except Exception as error:
            raise CompositionError(f"插件 {plugin.id} 注册失败（{type(error).__name__}）") from error
        if missing := set(plugin.provides) - ctx._services.keys():
            raise CompositionError(f"插件 {plugin.id} 未提供声明的服务 {', '.join(sorted(missing))}")
        for (kind, name), item in ctx._items.items():
            if (kind, name) in origins:
                raise CompositionError(f"贡献 {kind}/{name} 同时来自 {origins[kind, name]} 和 {plugin.id}")
            contributions.setdefault(kind, {})[name] = item
            origins[kind, name] = plugin.id
        services.update(ctx._services)
    return CompositionPlan(profile, order, public_settings, services, providers, contributions, origins)
