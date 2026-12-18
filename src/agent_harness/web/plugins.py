"""Web 与桌面宿主贡献。装配阶段登记工厂和路由，实例仅在实际宿主中创建。"""

from collections.abc import Callable
from dataclasses import dataclass

from agent_harness.kernel import Plugin


def prepare_web(manager, desktop):
    """按 manager 的已编译组合建立本机服务；desktop 为 None 时使用普通目录选择器。"""
    from agent_harness.automations.service import AutomationService
    from agent_harness.execution.local import LocalChangeStore
    from agent_harness.execution.scheduling import Coordinator
    from agent_harness.mcp.store import McpStore
    from agent_harness.projects import ProjectManager
    from agent_harness.web.conversation_index import ConversationIndex
    from agent_harness.web.conversation_management import ConversationManager
    from agent_harness.web.conversations import ConversationService
    from agent_harness.web.folder_picker import FolderPicker
    from agent_harness.web.integrations import IntegrationService
    from agent_harness.issues.service import IssueBook
    from agent_harness.web.jobs import JobQueue
    from agent_harness.web.memory_jobs import MemoryJobs
    from agent_harness.web.project_catalog import ProjectCatalog

    config = manager.web_config
    root = manager.runs_root
    manager.catalog = ProjectCatalog(root, config)  # 固定首轮与接续可用的登记目录。
    manager.folder_picker = desktop or FolderPicker()  # 读取选项不打开原生窗口。
    manager.projects = ProjectManager(root, config.worktrees_root)  # 工作树的来源与成果审阅。
    manager.local_changes = LocalChangeStore(root, (manager.projects.worktrees_root,))
    manager.conversation_index = ConversationIndex(manager)  # 按项目归组的只读导航。
    manager.conversations = ConversationService(manager)  # 新输入追加到会话的唯一入口。
    manager.management = ConversationManager(manager)  # 会话身份、归属和删除事务。
    manager.coordinator = Coordinator(manager.management.store, config.max_concurrent_runs,
                                      config.max_model_requests, config.max_processes)
    manager.integrations = IntegrationService(manager)  # 人工成果集成与后台任务共用队列。
    manager.issues = manager.plan.get("issue.evidence")(manager)  # 工单复用持久作业、资源租约与受保护的版本化审阅记录。
    manager.issue_book = IssueBook(manager)  # 项目级工单与运行独立，队列接纳时建立关联。
    manager.skills = manager.plan.get("skills.library")(root, manager.run_config.skill_roots) if manager.plan.has_service("skills.library") else None
    manager.mcp = McpStore(root) if manager.plan.has_service("mcp.factory") else None
    manager.memory_jobs = MemoryJobs(manager) if manager.plan.has_service("memory.factory") else None
    manager.mcp_credential_provider = None  # 桌面贡献负责安装本机秘密读取器。
    from agent_harness.forge.service import Forge
    manager.forge = Forge(manager, desktop)  # 队列恢复之前建立关联表，禁用插件仍可读历史。
    from agent_harness.evaluation.service import Lab
    manager.lab = Lab(manager.management.store, manager.run_config, manager.plan, manager)  # 队列恢复前绑定批次。
    manager.jobs = JobQueue(manager)  # 初始化时可能核对之前的任务，领域服务须已准备。
    manager.automations = AutomationService(manager)  # 实际执行仍由统一队列接纳。


def prepare_desktop(manager, desktop):
    """绑定当前 Electron 进程的原生通道，供目录选择、凭据和通知使用。"""
    desktop.manager = manager
    manager.automations.native = desktop.native
    manager.mcp_credential_provider = desktop.mcp_credential


@dataclass(frozen=True)
class WebRoute:
    """将两个参数的业务路由安装函数绑定到可替换服务接口。"""

    install: Callable  # 接收 app 和 manager，注册具体 HTTP 路由。
    service: str | None = None  # None 为所有 Web 组合提供；其他值只在该服务可用时挂载。

    def __call__(self, app, manager, desktop):
        """将路由安装到 app；desktop 已绑定在 manager，通用安装器只传递所需的宿主。"""
        if self.service is None or manager.plan.has_service(self.service):
            self.install(app, manager)


def mcp_routes(app, manager, desktop):
    """当前组合提供 MCP 时挂载目录与审核路由；desktop 供原生凭据操作使用。"""
    from agent_harness.web.mcp import install_mcp_routes
    if manager.mcp is not None:
        install_mcp_routes(app, manager, desktop)


def skill_routes(app, manager, desktop):
    """当前组合提供技能库时，将管理页绑定到该实际实例。"""
    from agent_harness.web.skills import install_skill_routes
    if manager.skills is not None:
        install_skill_routes(app, manager.skills)


def desktop_routes(app, manager, desktop):
    """为当前受认证的桌面 app 安装原生接口，仅从 desktop 宿主贡献调用。"""
    from agent_harness.desktop.api import install_routes
    install_routes(app, desktop, manager)


def setup_issues(ctx, config):
    """向 ctx 登记工单服务，config 不含凭据；索引和验证存储由每个宿主独立注入。"""
    from agent_harness.intelligence.index import investigate
    from agent_harness.intelligence.symbols import parse_python
    from agent_harness.issues.experience import remember
    from agent_harness.issues.materials import prepare_material
    from agent_harness.issues.routing import preview
    from agent_harness.review.analysis import analyze
    from agent_harness.review.patches import hunks
    from agent_harness.web.issues import IssueService

    ctx.provide("workspace.symbols", parse_python)
    ctx.provide("workspace.index", investigate)
    ctx.provide("issue.materials", prepare_material)
    ctx.provide("issue.routing", preview)
    ctx.provide("issue.evidence", IssueService)
    ctx.provide("review.analysis", analyze)
    ctx.provide("review.grouping", hunks)
    ctx.provide("knowledge.experience", remember)


def setup_web(ctx, config):
    """将 Web 服务初始化和路由登记到 ctx；本插件无配置项，不创建外部资源。"""
    from agent_harness.forge.routes import install as install_forge
    from agent_harness.web.automations import install_automation_routes
    from agent_harness.web.evaluations import install_evaluation_routes
    from agent_harness.evaluation.routes import install as install_lab
    from agent_harness.web.file_references import install_file_reference_routes
    from agent_harness.web.hooks import install_hook_routes
    from agent_harness.web.memory import install_memory_routes
    from agent_harness.web.issues import install_issue_routes
    from agent_harness.web.model_providers import install_model_routes
    from agent_harness.web.runtime import install_runtime_routes
    from agent_harness.web.subagents import install_subagent_routes
    from agent_harness.web.teams import install_team_routes

    ctx.provide("web.host", prepare_web)
    routes = {
        "evaluations": WebRoute(install_evaluation_routes),
        "lab": WebRoute(install_lab, "evaluation.dataset"),
        "file-references": WebRoute(install_file_reference_routes),
        "issues": WebRoute(install_issue_routes),
        "forge": WebRoute(install_forge),
        "automations": WebRoute(install_automation_routes),
        "runtime": WebRoute(install_runtime_routes),
        "models": WebRoute(install_model_routes),
        "memory": WebRoute(install_memory_routes, "memory.factory"),
        "hooks": WebRoute(install_hook_routes, "hooks.factory"),
        "subagents": WebRoute(install_subagent_routes, "agent.delegation"),
        "teams": WebRoute(install_team_routes, "agent.teams"),
        "mcp": mcp_routes,
        "skills": skill_routes,
    }
    for name, route in routes.items():
        ctx.contribute("web.routes", name, route)


def setup_desktop(ctx, config):
    """为继承 Web 的桌面装配登记原生初始化与路由，不持有凭据值。"""
    ctx.contribute("host.prepare", "desktop", prepare_desktop)
    ctx.contribute("web.routes", "desktop", desktop_routes)


from agent_harness.forge.github import setup as setup_forge
from agent_harness.forge.tapd_source import setup as setup_tapd


WEB_PLUGINS = (
    Plugin("forge.tapd", "1", setup_tapd, requires=("issue.materials",), provides=("issue.source.tapd",)),
    Plugin("forge.github", "2", setup_forge, requires=("issue.evidence",), provides=("issue.source.github", "forge.repository",
           "forge.issues", "forge.pull_requests", "forge.checks", "forge.events")),  # 仅 Web 与 Electron 的宿主组合加载这些贡献。
    Plugin("host.issues", "3", setup_issues, provides=("workspace.symbols", "workspace.index", "issue.materials", "issue.routing",
           "issue.evidence", "review.analysis", "review.grouping", "knowledge.experience")),
    Plugin("host.web", "2", setup_web, requires=("issue.evidence", "workspace.index", "issue.materials", "issue.routing",
           "review.analysis", "review.grouping", "workspace.symbols", "knowledge.experience"), provides=("web.host",)),
    Plugin("host.desktop", "1", setup_desktop, requires=("web.host",)),
)
