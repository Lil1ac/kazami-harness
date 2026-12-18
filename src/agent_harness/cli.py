"""CLI 启动前校验、真实执行与只读历史查看。"""

import argparse
import asyncio
import json
import os
import signal
import threading
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from agent_harness import __version__
from agent_harness.config import ConfigurationError, load_config, prepare_task
from agent_harness.schemas import RunManifest, RunResult
from agent_harness.runtime.runner import CancellationState, RunOutcome, exit_code, run_task, validate_auto_repair
from agent_harness.storage.runs import RunStore, StorageError
from agent_harness.work.tasks import TaskError


def _usd_cents(value: str) -> int:
    """把 value 表示的正美元金额精确换为分；拒绝非数字及低于一分的粒度。"""
    try:
        cents = Decimal(value) * 100
        if cents.is_finite() and cents > 0 and cents == cents.to_integral_value():
            return int(cents)
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("美元上限应为正数，且至多两位小数")


def _parser() -> argparse.ArgumentParser:
    """定义 run/show/serve/worker/connect/hooks/eval 参数，返回解析器；帮助与非法参数交给 argparse 处理。"""
    parser = argparse.ArgumentParser(prog="harness", description="Agent Harness 任务运行入口")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    from agent_harness.evaluation.replay import arguments
    arguments(commands.add_parser("replay", help="运行无模型的工单检索与验收对照"))
    run = commands.add_parser("run", help="执行模型文件与命令任务")
    task = run.add_mutually_exclusive_group(required=True)
    task.add_argument("--task", help="任务描述，建议写明工作区内文件名")
    task.add_argument("--task-file", type=Path, help="UTF-8 任务描述文件")
    run.add_argument("--workspace", type=Path, required=True, help="已存在的任务工作目录")
    run.add_argument("--config", type=Path, help="运行配置 TOML")
    run.add_argument("--profile", choices=["workbench", "minimal"], help="选择插件组合；省略时沿用 TOML")
    run.add_argument("--verifier", type=Path, help="宿主侧验收清单 TOML；执行完成后独立运行")
    run.add_argument("--runs-dir", type=Path, default=Path(".runs"), help="运行记录目录")
    run.add_argument("--python-executable", help="项目 Python 解释器；相对实际工作区，省略按 PATH 查找")
    run.add_argument("--model", help="覆盖 requested_model")
    run.add_argument("--provider", help="选择内置或 TOML 登记的服务商")
    run.add_argument("--max-model-turns", type=int, help="覆盖模型轮次上限")
    run.add_argument("--auto-repair", action="store_true", default=None, help="公开项目测试失败后最多修复两次；验收清单须声明kind=project_tests")
    run.add_argument("--use-memory", action=argparse.BooleanOptionalAction, default=None, help="使用本项目已确认记忆；--no-use-memory 只关闭读取")
    run.add_argument("--capture-memory", action=argparse.BooleanOptionalAction, default=None, help="允许模型提出记忆候选；--no-capture-memory 关闭候选")
    run.add_argument("--json", action="store_true", help="输出 JSON，便于脚本读取")

    show = commands.add_parser("show", help="只读查看历史运行")
    show.add_argument("run_id", help="UUID 格式的运行标识")
    show.add_argument("--runs-dir", type=Path, default=Path(".runs"))
    show.add_argument("--json", action="store_true")

    serve = commands.add_parser("serve", help="启动本地任务API与前端控制台")
    serve.add_argument("--web-config", type=Path, help="宿主工作区、验收预设及前端构建目录TOML")
    serve.add_argument("--config", type=Path, help="任务默认运行配置TOML；网页仅能覆盖支持字段")
    serve.add_argument("--profile", choices=["workbench", "minimal"], help="覆盖宿主插件组合")
    plugins = commands.add_parser("plugins", help="检查插件来源和执行顺序")
    inspect = plugins.add_subparsers(dest="plugin_command", required=True).add_parser("inspect", help="显示生效的插件图")
    inspect.add_argument("--config", type=Path, help="宿主 TOML；省略时使用内置配置")
    inspect.add_argument("--profile", choices=["workbench", "minimal"], help="覆盖 TOML 选用的组合")
    inspect.add_argument("--host", choices=["run", "web", "desktop", "evaluation"], default="run", help="同时检查该宿主装配")
    serve.add_argument("--runs-dir", type=Path, default=Path(".runs"), help="与CLI共用的运行记录根目录")
    serve.add_argument("--port", type=int, default=8765, help="本机监听端口，范围1至65535，默认8765")
    worker = commands.add_parser("worker", help="在独立节点持久托管 Git 工单，项目命令必须在断网容器执行")
    worker.add_argument("--name", required=True, help="与客户端一致的节点名")
    worker.add_argument("--image", required=True, help="节点已有的 Linux 镜像完整 sha256 ID")
    worker.add_argument("--web-config", required=True, type=Path, help="节点独立的 Git 项目白名单")
    worker.add_argument("--config", type=Path, help="节点模型和执行策略")
    worker.add_argument("--runs-dir", required=True, type=Path, help="专用的持久化数据目录")
    worker.add_argument("--port", type=int, default=8766, help="只监听回环地址，远程访问使用安全隧道")
    connect = commands.add_parser("connect", help="启动只连接指定执行节点的本地控制台")
    connect.add_argument("--name", required=True, help="已核实的目标节点名")
    connect.add_argument("--url", required=True, help="受信任 HTTPS 源或回环隧道地址")
    connect.add_argument("--viewer", action="store_true", help="仅使用观察者身份")
    connect.add_argument("--web-config", type=Path, help="只读取本机静态前端位置")
    connect.add_argument("--port", type=int, default=8765, help="本机工作台端口")
    hooks = commands.add_parser("hooks", help="查看、审核或启停项目生命周期脚本；不执行脚本")
    hooks.add_argument("action", choices=["list", "trust", "enable", "disable"])
    hooks.add_argument("--workspace", type=Path, required=True, help="已存在的实际项目目录")
    hooks.add_argument("--config", type=Path, help="与运行相同的宿主 TOML")
    hooks.add_argument("--runs-dir", type=Path, default=Path(".runs"), help="与运行相同的记录和审核目录")
    hooks.add_argument("--key", help="list 展示的 source:id")
    hooks.add_argument("--fingerprint", help="实际审核的完整定义指纹；变化后拒绝")
    evaluation = commands.add_parser("eval", help="冻结题集并执行上下文或记忆对照；不会自动重放中断")
    evaluation.add_argument("--suite", type=Path, required=True, help="可信本地题集JSON")
    evaluation.add_argument("--config", type=Path, help="模型与评测参数 TOML；省略时采用默认模型目录和独立评测设置")
    evaluation.add_argument("--profile", choices=["workbench", "minimal"], help="覆盖评测宿主组合")
    evaluation.add_argument("--provider", help="切换至模型目录中的服务商")
    evaluation.add_argument("--model", help="切换至所选服务商的已登记对话模型")
    evaluation.add_argument("--runs-dir", type=Path, default=Path(".runs"))
    evaluation.add_argument("--work-dir", type=Path, required=True, help="独立试次目录，须在运行记录之外")
    evaluation.add_argument("--split", choices=["dev", "test"], default="dev")
    evaluation.add_argument("--groups", nargs="+", choices=["off", "masking", "hybrid", "hybrid_handoff", "hybrid_budgeted", "hybrid_budgeted_verified_handoff", "A", "B", "C", "window"], help="执行器与上下文分组；记忆题集按协议固定四组")
    evaluation.add_argument("--repeats", type=int, default=1)
    evaluation.add_argument("--max-model-calls", type=int, default=160)
    evaluation.add_argument("--max-known-tokens", type=int, default=2000000)
    cost = evaluation.add_mutually_exclusive_group()
    cost.add_argument("--max-cost-usd", type=_usd_cents, help="冻结 DeepSeek Flash 费率下的发单上限，单位美元")
    cost.add_argument("--max-cost-credits", type=int, help="ECNU 官方对话模型的峰时估算上限，单位为正整数 credits")
    evaluation.add_argument("--max-consolidation-calls", type=int, default=4, help="每项目整理及结构修复的请求上限")
    evaluation.add_argument("--preflight", action="store_true", help="仅核验起点失败和参考解通过，不调用模型")
    evaluation.add_argument("--swe-python", type=Path, help="安装swebench==4.1.0的独立解释器；仓库题必填")
    evaluation.add_argument("--require-preflight", help="复核同记录目录中通过的零模型预检批次UUID")
    return parser


def _eval(args: argparse.Namespace) -> int:
    """按args冻结评测并运行；返回0仅表示预检或整批完成，任务失败保留在报告中。"""
    from agent_harness.composition import resolve
    from agent_harness.kernel import CompositionError
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.models import Experiment, Suite, preset_groups
    from agent_harness.evaluation.memory_cases import MEMORY_STRATEGIES
    try:
        kind = Suite.model_validate_json(args.suite.read_bytes()).kind
        # 只登记服务商的 TOML 同样可以启动；显式实验参数会覆盖这里的基础条件。
        defaults = {"memory": {"use": False, "capture": False}, "limits": {
            "max_model_turns": 6 if kind == "memory" else 8, "max_http_attempts_per_turn": 1},
            "tools": ["read_file", "search_files", "write_file", "edit_file"],
            "permission_policy": {"command": "allow", "verification": "allow"}}
        if kind != "memory":
            defaults["tools"].append("run_command")
        overrides = {"plugins": {"profile": args.profile}} if args.profile else {}
        if args.provider is not None:
            overrides["provider"] = args.provider
        if args.model is not None:
            overrides["requested_model"] = args.model
        config = load_config(args.config, overrides, defaults=defaults)
        if kind == "memory" and args.groups:
            raise ConfigurationError("记忆题集固定四组，请省略 --groups。")
        plan = resolve(config)
        default_groups = ["off", "hybrid"] if "read_context" in plan.contributions("tools") else ["off"]
        strategies = list(MEMORY_STRATEGIES) if kind == "memory" else args.groups or default_groups
        experiment = Experiment(kind=kind, split=args.split, groups=preset_groups(strategies), repeats=args.repeats,
                                max_model_calls=args.max_model_calls, max_known_tokens=args.max_known_tokens,
                                max_cost_cents=args.max_cost_usd, max_cost_credits=args.max_cost_credits,
                                max_consolidation_calls=args.max_consolidation_calls)
        key = os.environ.get(config.api_key_env or "", "")
        if not args.preflight and config.requires_model_key and not key:
            raise ConfigurationError("评测模型凭据未配置，请在配置指定的环境变量中设置；不要写入题集。")
        async def run_evaluation():
            """为本次 CLI 批次持有唯一宿主作用域，整批结束或取消后再释放插件资源。"""
            async with plan.scope("host", config):
                return await evaluate(args.suite, config, experiment, args.runs_dir, args.work_dir, key,
                                      preflight_only=args.preflight, swe_python=args.swe_python,
                                      required_preflight=args.require_preflight)

        report = asyncio.run(run_evaluation())
        print(json.dumps({"id": report["id"], "state": report["state"], "stop_reason": report["stop_reason"], "summary": report["summary"]}, ensure_ascii=False, indent=2))
        return 0 if report["state"] in {"completed", "preflight_passed"} else 1
    except CompositionError as error:
        raise ConfigurationError(f"评测插件组合无效：{error}") from None
    except (ValueError, OSError) as error:
        raise ConfigurationError("评测输入或资源无效：" + type(error).__name__) from None


def _prompt(args: argparse.Namespace) -> str:
    """取得直接输入或 UTF-8 文件中的任务文本；读取失败时返回受控配置错误。"""
    if args.task is not None:
        return args.task
    try:
        return args.task_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError("任务文件必须是可读取的 UTF-8 文件") from exc


def _print_result(data: dict, *, as_json: bool) -> None:
    """向标准输出展示 data 运行摘要，返回 None，不修改记录。

    as_json=True 输出完整JSON；False 输出中文状态、产物和可选验收预览。
    """
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(f"运行 ID：{data['run_id']}")
    print(f"执行状态：{data['execution_status']}")
    print(f"验收状态：{data['validation_status']}")
    print(f"清理状态：{data['cleanup_status']}")
    print(f"模型轮次：{data['model_turns']}；HTTP 尝试：{data['http_attempts']}；工具调用：{data['tool_calls']}")
    print(f"事件数量：{data['event_count']}")
    print(f"记录目录：{data['run_dir']}")
    if data.get("stop_reason"):
        print(f"结束原因：{data['stop_reason']}")
    if data.get("stop_reason") == "unexpected_cancellation":
        print("提示：执行收到内部取消异常，来源位置已写入 cancellation_received 事件。")
    elif data.get("stop_reason") == "task_cancelled":
        print("提示：任务收到了取消请求，未检测到用户 Ctrl+C；来源位置已记录。")
    for artifact in data.get("artifacts", []):
        print(f"产物：{artifact['location']} / {artifact['path']}")
    if data.get("artifact_status") == "incomplete":
        for warning in data.get("artifact_warnings", []):
            print(f"文件收集提示：{warning}")
    verification = data.get("verification")
    for attempt in data.get("verification_attempts", []):
        detail = attempt["result"]
        print(f"检查记录：修复{attempt['repair_attempt']}次后，{detail['status']}；原因：{detail['reason']}")
    if verification is not None:
        print(f"验收原因：{verification['reason']}；退出码：{verification['exit_code']}；耗时：{verification['elapsed_ms']} ms")
        if verification.get("stdout"):
            print("验收输出：\n" + verification["stdout"])
        if verification.get("stderr"):
            print("验收错误输出：\n" + verification["stderr"])
    if data.get("final_answer"):
        print("\n模型回答：")
        print(data["final_answer"])
    if data["execution_status"] == "waiting_input":
        print("提示：正在等待用户回答或批准，未完成开发；返回码为4。网页会话可在原会话处理请求。")
        planning = data.get("planning", {})
        if planning.get("plans"):
            plan = planning["plans"][-1]
            print(f"计划 v{plan['version']}：{plan['title']}\n{plan['summary']}")
        pending = data.get("permissions", {}).get("pending")
        if pending:
            print("待审批动作：" + pending["name"])
            print(json.dumps(pending["arguments"], ensure_ascii=False, indent=2))
            print("实际目标：" + json.dumps(pending["inputs"], ensure_ascii=False))
            print("提示：CLI仅保存等待记录；当前没有CLI动作审批恢复命令。请在桌面或Web创建会话使用完整审批。")
    if data["execution_status"] == "completed" and data["validation_status"] == "unverified":
        print("提示：执行已结束，尚未通过独立验收；本次执行命令返回码为 3。")
    if data.get("interrupted"):
        print("提示：记录包含开始事件但缺少结束事件，可能仍在运行或发生了中断。")
    for warning in data.get("warnings", []):
        print(f"记录警告：{warning}")


async def _execute_with_signals(manifest: RunManifest, runs_dir: Path, api_key: str) -> RunOutcome:
    """标记真实 SIGINT 并保留 asyncio.run 的标准取消行为，结束后恢复原处理器。"""
    state = CancellationState()
    previous = signal.getsignal(signal.SIGINT)

    def on_interrupt(signum, frame):
        """记下用户中断证据，再由 asyncio 原处理器取消主任务或处理第二次中断。"""
        state.user_requested = True
        previous(signum, frame)

    # asyncio.run 在主线程已安装自己的 SIGINT 处理器；工作线程和忽略信号时不接管。
    installed = threading.current_thread() is threading.main_thread() and callable(previous)
    if installed:
        signal.signal(signal.SIGINT, on_interrupt)
    try:
        from agent_harness.composition import resolve
        async with resolve(manifest.config).scope("host", manifest.config):
            return await run_task(manifest, runs_dir, api_key, cancellation_state=state)
    finally:
        if installed and signal.getsignal(signal.SIGINT) is on_interrupt:
            signal.signal(signal.SIGINT, previous)


def _run(args: argparse.Namespace) -> int:
    """校验 args 的任务、配置与目录后执行 Runner，返回真实执行退出码。

    启动预检失败时不创建记录；执行结束但未验收时返回 3。
    """
    overrides: dict = {"plugins": {"profile": args.profile}} if args.profile else {}
    if args.provider is not None:
        overrides["provider"] = args.provider
    if args.model is not None:
        overrides["requested_model"] = args.model
    if args.max_model_turns is not None:
        overrides["limits"] = {"max_model_turns": args.max_model_turns}
    if args.auto_repair is not None:
        overrides["auto_repair"] = args.auto_repair
    memory = {key: value for key, value in {"use": args.use_memory, "capture": args.capture_memory}.items() if value is not None}
    if memory:
        overrides["memory"] = memory
    config = load_config(args.config, overrides, bind_generation=True)
    task = prepare_task(_prompt(args), args.workspace, args.verifier, config.limits.verifier_timeout_seconds, python_executable=args.python_executable)
    manifest = RunManifest(run_id=uuid4(), task=task, config=config.freeze_models())
    validate_auto_repair(manifest)
    # 密钥值只交给请求适配器；配置快照与事件中仅记录环境变量名称。
    api_key = os.environ.get(config.api_key_env, "") if config.api_key_env else ""
    outcome = asyncio.run(_execute_with_signals(manifest, args.runs_dir, api_key))
    result = outcome.result
    run_dir, event_count = outcome.run_dir, outcome.event_count
    _print_result(
        result.model_dump(mode="json")
        | {"run_dir": str(run_dir), "event_count": event_count, "interrupted": False, "warnings": []},
        as_json=args.json,
    )
    return exit_code(result)


def _show(args: argparse.Namespace) -> int:
    """只读展示指定运行；返回 0 表示读取完成，不代表历史任务执行成功。"""
    history = RunStore.read(args.runs_dir, args.run_id)
    # 缺少终态时仅展示记录能够支持的状态，不推断旧进程是否还在运行。
    result = history.result or RunResult(
        run_id=history.manifest.run_id,
        execution_status="running" if history.interrupted else "created",
    )
    _print_result(
        result.model_dump(mode="json")
        | {
            "run_dir": str(args.runs_dir.resolve() / str(history.manifest.run_id)),
            "event_count": len(history.events),
            "interrupted": history.interrupted,
            "warnings": history.warnings,
            "task": history.manifest.task.model_dump(mode="json"),
            "config": history.manifest.config.model_dump(mode="json"),
        },
        as_json=args.json,
    )
    return 0


def _serve(args: argparse.Namespace) -> int:
    """按 args 启动本机单进程控制台，服务正常关闭时返回0。

    args 包含可选web_config/config、runs_dir和1至65535的port；配置路径默认None
    时由对应加载器使用默认值。只绑定127.0.0.1，不读取或打印密钥值；密钥在提交
    任务时由后端环境读取。会使用受控运行记录目录、监听端口并托管后台任务，关闭时
    等待任务取消收尾。配置错误抛ConfigurationError，服务内部错误沿用Uvicorn行为。
    """
    if not 1 <= args.port <= 65535:
        raise ConfigurationError("服务端口必须为1至65535之间的整数。")
    # 延迟导入：CLI运行/历史查看不初始化Web服务或静态资源。
    import uvicorn
    from agent_harness.web.api import create_app
    from agent_harness.web.config import load_web_config

    web_config = load_web_config(args.web_config)
    if args.command == "worker":
        from agent_harness.web.node import Worker
        config = load_config(args.config)
        worker = Worker.create(args.name, args.image, web_config, args.runs_dir)
        app = create_app(web_config, config, args.runs_dir, worker=worker)
    elif args.command == "connect":
        from agent_harness.web.gateway import Target, create_gateway
        app = create_gateway(web_config, Target.load(args.url, args.name, viewer=args.viewer))
    else:
        overrides = {"plugins": {"profile": args.profile}} if args.profile else {}
        app = create_app(web_config, load_config(args.config, overrides), args.runs_dir)
    # 单worker且不启用reload，Windows默认Proactor循环支持命令子进程。
    # 先给HTTP/SSE请求2秒结束宽限，随后lifespan才能取消后台运行并等待进程清理。
    # 否则长连接会阻止进入lifespan关闭流程，Ctrl+C可能一直等待任务自然结束。
    uvicorn.run(
        app, host="127.0.0.1", port=args.port, loop="asyncio", workers=1,
        timeout_graceful_shutdown=2, access_log=False, proxy_headers=False,
    )
    return 0


def _hooks(args: argparse.Namespace) -> int:
    """按 args 查看/审核固定项目规则；输出 JSON 并返回 0，非法路径或过期指纹抛配置错误。"""
    from agent_harness.hooks.catalog import HookStore, discover, review
    from agent_harness.hooks.models import HookReview
    try:
        workspace = args.workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("not directory")
    except (OSError, ValueError):
        raise ConfigurationError("Hook 工作区必须是已存在的目录。") from None
    store = HookStore(args.runs_dir)
    policy = load_config(args.config).hooks
    if args.action == "list":
        items = discover(workspace, policy, store)
    else:
        if not args.key or not args.fingerprint:
            raise ConfigurationError("审核和启停需要 --key 和 --fingerprint，请先 list 查看完整定义。")
        from pydantic import ValidationError
        try:
            request = HookReview(key=args.key, fingerprint=args.fingerprint, action=args.action)
        except ValidationError:
            raise ConfigurationError("Hook 标识或定义指纹无效。") from None
        items = review(workspace, policy, store, request)
    print(json.dumps({"items": items}, ensure_ascii=False, indent=2))
    return 0


def _inspect_plugins(args: argparse.Namespace) -> int:
    """按指定的宿主和 TOML 输出可复现的编译快照，返回零；不启动客户端和后台资源。"""
    from agent_harness.composition import resolve
    overrides = {"plugins": {"profile": args.profile}} if args.profile else {}
    config = load_config(args.config, overrides)
    print(json.dumps(resolve(config, host=args.host).snapshot(), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    """解析命令并分派操作，将配置、存储错误和用户中断转换为 CLI 退出码。"""
    # Windows 管道和不同终端编码下也保持中文 JSON 可读取。
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    try:
        from agent_harness.evaluation.replay import command
        handlers = {"replay": command, "run": _run, "show": _show, "serve": _serve, "worker": _serve, "connect": _serve,
                    "hooks": _hooks, "eval": _eval, "plugins": _inspect_plugins}
        return handlers[args.command](args)
    except (ConfigurationError, TaskError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except StorageError as exc:
        print(f"记录错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("操作已取消。", file=sys.stderr)
        return 130
