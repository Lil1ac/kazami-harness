"""启动前读取配置与宿主验收清单；本模块不创建运行记录或执行命令。"""

import os
import shutil
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agent_harness.execution.python import PythonExecutionError, prepare_python_execution, python_command
from agent_harness.model_selection import CustomProvider
from agent_harness.schemas import ContextPolicy, RunConfig, RunLimits, TaskSpec, VerifierSpec


class ConfigurationError(Exception):
    """可以直接显示给用户的启动配置错误，消息中不包含输入值。"""


_FIELD_NAMES = (
    set(RunConfig.model_fields)
    | set(CustomProvider.model_fields)
    | set(RunLimits.model_fields)
    | set(ContextPolicy.model_fields)
    | set(TaskSpec.model_fields)
    | set(VerifierSpec.model_fields)
)


def _validation_message(label: str, error: ValidationError) -> str:
    """将首个校验错误转为中文提示，只保留受控字段位置和类别，不回显输入值。"""
    # Pydantic 默认错误包含 input；只使用受控字段名和错误类别，防止密钥泄漏。
    first = error.errors(include_input=False, include_context=False, include_url=False)[0]
    location = ".".join(
        str(part) if isinstance(part, int) or part in _FIELD_NAMES else "未知字段"
        for part in first["loc"]
    )
    problem = {
        "extra_forbidden": "包含不支持的字段",
        "missing": "缺少必填字段",
        "literal_error": "不在支持范围内",
        "greater_than": "必须大于零",
        "string_too_short": "不能为空",
        "too_short": "不能为空",
        "value_error": "内容不符合约束，请检查空白内容或重复工具",
    }.get(first["type"], "类型或取值不正确")
    return f"{label}无效：{location or '配置内容'}{problem}。"


def _read_toml(path: Path, label: str) -> dict[str, Any]:
    """读取显式指定的 TOML 文件，将语法、编码和文件错误转换为安全提示。"""
    if not isinstance(path, Path):
        raise ConfigurationError(f"{label}路径类型不正确。")
    try:
        with path.open("rb") as source:
            return tomllib.load(source)
    except tomllib.TOMLDecodeError:
        # 解析器原文可能引用整行配置，不能直接透传到 CLI 或日志。
        raise ConfigurationError(f"{label}不是有效的 TOML，请检查语法。") from None
    except (OSError, UnicodeError, ValueError):
        raise ConfigurationError(f"无法读取{label}，请确认文件存在、编码正确且可读。") from None


def load_config(path: Path | None = None, overrides: dict | None = None, *, defaults: dict | None = None,
                bind_generation: bool = False) -> RunConfig:
    """按产品预设、入口默认项、显式 TOML、CLI 覆盖的顺序合并并返回已校验的运行配置。

    limits、context、memory 与 permission_policy 按字段合并，列表等其他值整体替换；不修改覆盖字典。
    TOML 的 skill_roots 相对该配置文件解释，overrides 仍要求严格的 Path 列表。
    defaults 为入口适用的资源和工具初值，None 表示通用运行；显式 TOML 可逐项替换。
    bind_generation 供交互选模使用；覆盖目标时只继承属于相同连接和模型的采样参数。显式评测协议默认沿用冻结参数。
    不读取环境变量值或 .env，返回的配置只保存各连接登记的环境变量名。
    """
    if overrides is not None and not isinstance(overrides, dict):
        raise ConfigurationError("配置覆盖参数必须是字典。")
    merged = RunConfig().model_dump(mode="python")
    # 将预设放在输入侧，冻结过的运行清单不随出厂默认值变化；显式登记的目录可整体替换。
    sources = [_read_toml(Path(__file__).with_name("ecnu.toml"), "默认模型目录")]
    explicit_tools = overrides is not None and "tools" in overrides  # 用户显式选择的名称必须全部受支持。
    if defaults is not None:
        sources.append(defaults)
    if path is not None:
        document = _read_toml(path, "运行配置文件")
        explicit_tools = explicit_tools or "tools" in document
        if "skill_roots" in document:
            roots = document["skill_roots"]
            if not isinstance(roots, list) or any(not isinstance(item, str) or not item.strip() for item in roots):
                raise ConfigurationError("技能目录必须是非空路径字符串数组。")
            try:
                # 只转换 TOML 输入边界；目录可暂时缺失，由技能目录页解释不可用原因。
                document["skill_roots"] = [(path.absolute().parent / item).absolute() for item in roots]
            except (OSError, ValueError):
                raise ConfigurationError("技能目录路径无法解析。") from None
        sources.append(document)
    if overrides is not None:
        sources.append(overrides)
    generation_source = None  # 捕获命令行覆盖前的配置；同一次读取 TOML，避免选模与参数来源读到不同版本。
    for source in sources:
        if (bind_generation and source is overrides and "generation" not in source
                and ("provider" in source or "requested_model" in source)):
            generation_source = merged.copy()
        if "provider" in source and source["provider"] != merged["provider"] and "requested_model" not in source:
            merged.pop("requested_model", None)  # 改供应商时让统一模型字段按新供应商生成默认值。
        for key, value in source.items():
            # 预算、上下文和记忆策略逐字段覆盖；工具数组等值由高优先级来源整体替换。
            if key in {"limits", "context", "memory", "permission_policy", "hooks", "plugins"} and isinstance(value, dict) and isinstance(merged[key], dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
    try:
        config = RunConfig.model_validate(merged)
    except ValidationError as error:
        raise ConfigurationError(_validation_message("运行配置", error)) from None
    from agent_harness.composition import check_tools, tool_catalog
    from agent_harness.kernel import CompositionError
    try:
        if defaults and "tools" in defaults and not explicit_tools:
            available = {row["id"] for row in tool_catalog(config)}
            # 入口建议的工具随组合收窄；调用者显式配置的错误名称仍需报错。
            selected = [name for name in config.tools if name in available]
            if selected:
                config = config.model_copy(update={"tools": selected})
        check_tools(config)
    except CompositionError as error:
        raise ConfigurationError(f"插件配置无效：{error}") from None
    if path is not None and any(item.auth == "bearer" and not item.api_key_env for item in config.custom_providers.values()):
        raise ConfigurationError("TOML 中使用 API Key 的自定义服务商需要配置 api_key_env。")
    if generation_source is not None:
        try:
            previous = RunConfig.model_validate(generation_source)
        except ValidationError:
            # 来源选择无效但 CLI 已修正时，没有可证明属于目标模型的旧采样参数。
            return config.inherit_generation()
        return config.inherit_generation(previous)
    return config


def _resolve_directory(path: Path, label: str) -> Path:
    """要求路径指向已存在且可访问的目录，返回解析符号链接后的绝对路径。"""
    if not isinstance(path, Path):
        raise ConfigurationError(f"{label}路径类型不正确。")
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_dir():
            raise ConfigurationError(f"{label}必须是已存在的目录。")
        return resolved
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError(f"{label}必须是已存在且可访问的目录。") from None


def _prepare_verifier(path: Path, timeout_seconds: float) -> VerifierSpec:
    """读取宿主验收清单，解析工作目录和程序入口，但不执行程序。

    相对 cwd 和程序路径以清单目录为基准；裸命令名也可通过 PATH 查找。
    清单未指定超时时使用传入默认值；Python 别名交任务配置解析，其他入口固定为绝对路径。
    """
    raw = _read_toml(path, "验收配置文件")
    try:
        base = path.resolve(strict=True).parent
        cwd = raw.get("cwd", ".")
        if not isinstance(cwd, str) or not cwd.strip():
            raise ConfigurationError("验收配置无效：cwd 必须是非空路径字符串。")
        # TOML 不支持 Path，解析字符串是输入边界的显式转换，不放宽模型类型。
        raw["cwd"] = _resolve_directory(base / cwd, "验收工作目录")
        raw.setdefault("timeout_seconds", timeout_seconds)
        # 宿主清单的 Python 源码目录相对验收 cwd 解释，不接受跨工作区导入。
        imports = raw.get("python_paths", [])
        if not isinstance(imports, list) or any(not isinstance(item, str) or not item.strip() for item in imports):
            raise ConfigurationError("验收 Python 搜索目录必须是路径字符串数组。")
        raw["python_paths"] = [(raw["cwd"] / item).resolve() for item in imports]
        spec = VerifierSpec.model_validate(raw)
    except ValidationError as error:
        raise ConfigurationError(_validation_message("验收配置", error)) from None
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("验收配置路径无法解析。") from None

    program = spec.argv[0]
    if program in {"python", "python3"}:
        return spec  # 与任务模型命令一起在 prepare_task 中按项目解释器固定。
    try:
        local = base / program
        is_path = Path(program).is_absolute() or "/" in program or "\\" in program
        if is_path or local.exists():
            executable = local.resolve(strict=True)
            if not executable.is_file() or (os.name != "nt" and not os.access(executable, os.X_OK)):
                raise ConfigurationError("验收入口必须是可执行文件。")
        else:
            found = shutil.which(program)
            if found is None:
                raise ConfigurationError("未找到验收入口，请使用有效路径或 PATH 中的命令。")
            executable = Path(found).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("验收入口不存在或无法解析。") from None

    if os.name == "nt" and executable.suffix.lower() not in {".exe", ".com"}:
        raise ConfigurationError("Windows 验收脚本需通过可执行解释器启动，入口应为 .exe 或 .com。")

    # 固定启动前找到的入口，避免运行时工作目录变化导致调用其他同名程序。
    return spec.model_copy(update={"argv": [str(executable), *spec.argv[1:]]})


def prepare_task(
    prompt: str,
    workspace: Path,
    verifier_path: Path | None = None,
    verifier_timeout: float = 30.0,
    *,
    python_paths: list[str] | None = None,
    python_executable: str | None = None,
) -> TaskSpec:
    """将任务文本、已存在的工作目录和可选验收清单校验为 TaskSpec。

    工作目录会规范化为绝对路径；python_paths 为宿主共享源码目录，None 自动根/src，
    [] 仅根目录；python_executable 为项目解释器，None 按 PATH 查找；返回含执行快照的任务，不创建运行记录，也不要求 API 密钥。
    """
    resolved_workspace = _resolve_directory(workspace, "任务工作目录")
    verifier = (
        _prepare_verifier(verifier_path, verifier_timeout) if verifier_path is not None else None
    )
    try:
        execution = prepare_python_execution(resolved_workspace, python_paths, python_executable=python_executable)
        if verifier is not None:
            verifier = verifier.model_copy(update={"argv": python_command(verifier.argv, execution)})
        return TaskSpec(prompt=prompt, workspace=resolved_workspace, python_execution=execution, verifier=verifier)
    except ValidationError as error:
        raise ConfigurationError(_validation_message("任务参数", error)) from None
    except PythonExecutionError as error:
        raise ConfigurationError(str(error)) from None
