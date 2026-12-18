"""本地控制台的宿主预设：页面只选择登记编号，不接受任意路径和验收命令。"""

from pathlib import Path
import tomllib
import os
import shutil

from pydantic import Field, ValidationError, model_validator

from agent_harness.config import ConfigurationError
from agent_harness.schemas import DataModel
from agent_harness.projects import ProjectPreset


# 受控普通目录登记；每轮直接使用已登记目录。
class WebWorkspace(DataModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")  # 页面选择使用的稳定编号。
    label: str = Field(min_length=1, max_length=100)  # 面向用户的目录用途说明。
    path: Path  # 解析后的宿主目录；仅服务端配置能够登记。
    python_executable: str | None = Field(default=None, max_length=4096)  # 项目解释器；None 按 PATH，目录相对实际执行工作区。
    python_paths: list[str] | None = None  # 共享源码范围；None 自动根/src，[] 仅根目录。


# 宿主预置验收器索引；实际 argv 仍由既有验收 TOML 定义。
class WebVerifier(DataModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")  # 页面可提交的验收器编号。
    label: str = Field(min_length=1, max_length=100)  # 界面显示名称。
    description: str = Field(default="", max_length=500)  # 使用范围，尤其说明固定样例限制。
    path: Path  # 验收 TOML 的绝对路径，不向提交接口开放。


# 本地服务的固定目录与允许页面选择的预设，不保存任何凭据。
class WebConfig(DataModel):
    project_dir: Path  # 项目根目录，用于默认记录位置与构建提示。
    worktrees_root: Path  # 显式 Git 隔离执行创建工作树的专用父目录，普通目录不会使用它。
    frontend_dist: Path  # Vite 构建目录；未构建时服务仍可提供 API。
    workspaces: list[WebWorkspace] = Field(default_factory=list)  # 普通工作区；可由项目预设替代。
    projects: list[ProjectPreset] = Field(default_factory=list)  # 宿主 Git 项目与固定测试命令。
    verifiers: list[WebVerifier] = Field(default_factory=list)  # 空列表表示不提供独立验收预设。
    max_concurrent_runs: int = Field(default=2, ge=1, le=8)  # 主 Run 与集成作业合计槽位；1 恢复串行调度。
    max_model_requests: int = Field(default=2, ge=1, le=32)  # 全部主运行、摘要和子执行共享的模型请求上限。
    max_processes: int = Field(default=4, ge=1, le=32)  # 全部命令、Hook 和验收共享的进程容量，含清理阶段。
    serial_resource_groups: dict[str, list[Path]] = Field(default_factory=dict)  # 名称相同的目录共享数据库、端口等外部资源，强制串行。

    @model_validator(mode="after")
    def unique_identifiers(self) -> "WebConfig":
        """校验各预设列表内部编号唯一；空列表允许首次打开本机项目；返回自身，不访问文件系统。"""
        for entries in (self.workspaces, self.verifiers, self.projects):
            if len({entry.id for entry in entries}) != len(entries):
                raise ValueError("预设编号不能重复")
        return self


def _absolute(base: Path, raw: object) -> Path:
    """将配置字符串 raw 相对 base 解析为绝对路径；无效类型抛受控配置错误。"""
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ConfigurationError("Web 配置路径必须是非空字符串。")
    return (base / raw).resolve()


def prepare_project_test(preset: ProjectPreset, base: Path) -> ProjectPreset:
    """固定 preset 的回归和分项检查入口；base 解释相对程序路径，无效命令拒绝整次设置。"""
    return preset.model_copy(update={
        "test_argv": _prepare_command(preset.test_argv, base),
        "issue_argv": {name: _prepare_command(argv, base) for name, argv in preset.issue_argv.items()},
    }, deep=True)


def _prepare_command(argv: list[str], base: Path) -> list[str]:
    """核验 argv 首项并返回固定入口的参数，base 是项目根目录；空列表跳过，始终不启动进程。"""
    if not argv:
        return []
    program = argv[0]
    if program in {"python", "python3"}:
        return list(argv)  # 任务接纳时与模型命令一起按实际项目解释器固定。
    if "{workspace}" in program:
        raise ConfigurationError("项目测试入口不能来自任务工作树。")
    local = base / program
    if Path(program).is_absolute() or "/" in program or "\\" in program or local.exists():
        executable = local.resolve(strict=True)
    else:
        found = shutil.which(program)
        if found is None:
            raise ConfigurationError("未找到项目测试入口，请登记已配置依赖的解释器或程序。")
        executable = Path(found).resolve(strict=True)
    if not executable.is_file() or (os.name != "nt" and not os.access(executable, os.X_OK)):
        raise ConfigurationError("项目测试入口必须是可执行文件。")
    if os.name == "nt" and executable.suffix.lower() not in {".exe", ".com"}:
        raise ConfigurationError("Windows 项目测试需通过 .exe 或 .com 解释器启动。")
    return [str(executable), *argv[1:]]


def load_web_config(path: Path | None = None, *, project_dir: Path | None = None) -> WebConfig:
    """读取本地预设并返回绝对路径 WebConfig；None 使用内置安全默认值。

    project_dir=None 取当前目录；显式 TOML 的相对路径按其父目录解释。
    默认不登记或创建工作区；显式普通目录必须已存在，工作树按隔离请求创建。不读取凭据。
    文件、语法、字段及目录错误统一抛不含原始配置正文的 ConfigurationError。
    """
    try:
        project = (project_dir or Path.cwd()).resolve(strict=True)
        if path is None:
            return WebConfig(
                project_dir=project,
                worktrees_root=project / ".runtime" / "project-worktrees",
                frontend_dist=project / "frontend" / "dist",
            )
        location = path.resolve(strict=True)
        with location.open("rb") as source:
            raw = tomllib.load(source)
        # 允许的顶层字段全部固定，凭据与任意命令不能混入 Web 配置。
        if set(raw) - {"worktrees_root", "frontend_dist", "workspaces", "verifiers", "projects", "max_concurrent_runs", "max_model_requests", "max_processes", "serial_resource_groups"}:
            raise ConfigurationError("Web 配置包含不支持的字段。")
        base = location.parent
        groups = raw.get("serial_resource_groups", {})
        if not isinstance(groups, dict) or any(not isinstance(name, str) or not name.strip() or name.startswith("__") or not isinstance(members, list) or not members for name, members in groups.items()):
            raise ConfigurationError("串行资源组必须提供非空名称及目录列表，名称不能以双下划线开头。")
        for key in ("workspaces", "verifiers", "projects"):
            entries = raw.get(key, [])
            if not isinstance(entries, list):
                raise ConfigurationError("Web 配置的预设必须是表数组。")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ConfigurationError("Web 预设格式无效。")
                entry["path"] = _absolute(base, entry.get("path"))
        config = WebConfig(
            project_dir=project,
            worktrees_root=_absolute(base, raw.get("worktrees_root", ".runtime/project-worktrees")),
            frontend_dist=_absolute(base, raw.get("frontend_dist", "frontend/dist")),
            workspaces=raw.get("workspaces", []),
            verifiers=raw.get("verifiers", []),
            projects=raw.get("projects", []),
            max_concurrent_runs=raw.get("max_concurrent_runs", 2),
            max_model_requests=raw.get("max_model_requests", 2),
            max_processes=raw.get("max_processes", 4),
            serial_resource_groups={name: [_absolute(base, member) for member in members] for name, members in raw.get("serial_resource_groups", {}).items()},
        )
        for workspace in config.workspaces:
            if not workspace.path.is_dir():
                raise ConfigurationError("登记的工作区必须是已存在的目录。")
        for verifier in config.verifiers:
            if not verifier.path.is_file():
                raise ConfigurationError("登记的验收配置文件不存在。")
        config.projects = [prepare_project_test(preset, base) for preset in config.projects]
        return config
    except ConfigurationError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, ValidationError):
        raise ConfigurationError("无法读取 Web 配置，请检查文件、字段与目录。") from None
