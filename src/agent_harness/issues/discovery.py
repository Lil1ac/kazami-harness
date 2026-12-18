"""在受信任的 Git 隔离目录选择公开回归入口，不接受工单文本或模型提供的可执行参数。"""

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil

from agent_harness.execution.processes import windows_system_directory
from agent_harness.execution.python import python_command
from agent_harness.issues.materials import redact
from agent_harness.projects.integration_files import MAX_FILES, checked_path, git, read_file
from agent_harness.schemas import IssueWorkflow, RunConfig, TaskSpec, VerifierSpec
from agent_harness.work.tasks import TaskError


def public_command(argv: list[str]) -> list[str]:
    """返回 argv 的展示副本，隐藏程序路径、常见凭据和单独传参的密钥，绝不能将副本交回执行器。"""
    if not argv:
        return []
    values = [Path(argv[0]).name]
    hide = False
    for value in argv[1:]:
        values.append("[已隐藏]" if hide else redact(value))
        hide = not hide and bool(re.fullmatch(
            r"(?i)--?(?:password|passwd|token|secret|authorization|cookie|api[-_]?key|access[-_]?token|auth|user|u)",
            value,
        ))
    return values


def test_path(name: str) -> bool:
    """判断仓库相对路径 name 是否像常用框架的测试文件，仅用于导航和提示，不能证明用例已运行。"""
    path = PurePosixPath(name)
    return bool(re.search(
        r"^(?:test.*\.py|.*_test\.py|.*\.(?:test|spec)\.[cm]?[jt]sx?|.*Test\.(?:java|kt)|.*_test\.go)$",
        path.name, re.IGNORECASE,
    ) or ("tests" in path.parts and path.suffix == ".rs"))


def _snippet(root: Path, name: str) -> str:
    """从 root 内无链接的普通文件 name 读取最多 128 KiB 配置或用例，异常时放弃该条线索。"""
    try:
        path = checked_path(root, name)
        if path.is_file() and path.stat().st_size <= 128 * 1024:
            return read_file(path)[1].decode("utf-8-sig")
    except (TaskError, OSError, ValueError):
        pass
    return ""


def _select(root: Path, names: set[str], tests: list[str]) -> tuple[list[str], list[str]]:
    """按 root 中的跟踪文件 names 和测试样例 tests 选择回归与可选构建参数；无匹配返回两个空列表。"""
    # 只识别脚本名，绝不把配置正文拼接成宿主 Shell 指令。多语言仓库优先使用显式项目设置。
    for marker, command in (
        ("pom.xml", ["mvn", "test"]), ("build.gradle", ["gradle", "test"]),
        ("build.gradle.kts", ["gradle", "test"]), ("go.mod", ["go", "test", "./..."]),
        ("Cargo.toml", ["cargo", "test"]),
    ):
        if marker in names:
            return command, []
    build = []
    if "package.json" in names:
        try:
            scripts = json.loads(_snippet(root, "package.json")).get("scripts", {})
        except (ValueError, AttributeError, RecursionError):
            scripts = {}
        if isinstance(scripts, dict):
            if isinstance(scripts.get("build"), str):
                build = ["npm", "run", "build"]
            if isinstance(scripts.get("test"), str) and "no test specified" not in scripts["test"]:
                return ["npm", "test"], build
        if any(name.endswith((".test.js", ".test.cjs", ".test.mjs")) for name in tests):
            return ["node", "--test"], build
    if any(name.endswith(".py") for name in names) or "pyproject.toml" in names:
        samples = [_snippet(root, name) for name in tests if name.endswith(".py")]
        pytest = bool({"pytest.ini", "conftest.py", "tests/conftest.py"} & names) or any(
            "pytest" in _snippet(root, path) for path in ("pyproject.toml", "setup.cfg", "requirements.txt") if path in names
        ) or any("pytest" in sample or re.search(r"(?m)^(?:async )?def test_", sample) for sample in samples)
        if pytest:
            return ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"], build
        # 没有现成测试时也留出可运行标准库新增回归用例的入口。空套件单独标为未验证。
        start = ["-s", "tests"] if any(n.startswith("tests/") for n in tests) else []
        return ["python", "-m", "unittest", "discover", *start], build
    return [], build


def _program(task: TaskSpec, command: list[str]) -> VerifierSpec | None:
    """为 task 中已识别的固定 command 查找仓库外启动器；缺少可信入口时返回 None，不回退到执行任意脚本文本。"""
    if not command:
        return None
    root, python = task.workspace, task.python_execution
    program = (str(python.executable) if python and python.executable else None) if command[0] == "python" else shutil.which(command[0])
    if not program or not Path(program).is_absolute() or Path(program).resolve().is_relative_to(root):
        return None
    argv = python_command(command, python) if command[0] == "python" else [program, *command[1:]]
    if os.name == "nt" and Path(program).suffix.lower() in {".cmd", ".bat", ".ps1"}:
        # Windows 的 npm.cmd 不能作为原生进程启动。用同一安装目录的 Node 运行 npm CLI，不解析命令行文本。
        if command[0] == "npm":
            folder = Path(program).parent
            node, cli = folder / "node.exe", folder / "node_modules/npm/bin/npm-cli.js"
            if any(not p.is_file() or p.resolve().is_relative_to(root) for p in (node, cli)):
                return None
            argv = [str(node), str(cli), *command[1:]]
        elif (command in (["mvn", "test"], ["gradle", "test"]) and Path(program).suffix.lower() in {".cmd", ".bat"}
              and not re.search(r'[&|<>^%!"\r\n]', program)):
            # 只允许宿主 PATH 指向的这两种批处理和固定 test 参数。关闭 cmd 的 AutoRun 与延迟展开。
            shell = windows_system_directory() / "cmd.exe"
            if not shell.is_absolute() or not shell.is_file() or shell.resolve().is_relative_to(root):
                return None
            argv = [str(shell), "/d", "/v:off", "/c", program, "test"]
        else:
            return None
    return VerifierSpec(kind="project_tests", argv=argv, cwd=root, timeout_seconds=task.issue.timeout_seconds)


def recovery_matches(task: TaskSpec, registered: VerifierSpec | None) -> bool:
    """比较 task 的冻结入口和当前登记 registered，恢复时仅重新定位相同程序，不从已修改的工作树重新选测。"""
    flow = task.issue_workflow
    if not flow or flow.source == "registered":
        return task.verifier == registered and task.issue_build is None
    if registered or not task.issue or task.issue.verification_mode != "standard":
        return False
    if (flow.source == "discovered") != bool(flow.command) or bool(flow.command) != bool(task.verifier):
        return False
    if bool(flow.build) != bool(task.issue_build) or (flow.build and flow.build != ["npm", "run", "build"]):
        return False
    return task.verifier == _program(task, flow.command) and task.issue_build == _program(task, flow.build)


def discover(task: TaskSpec, config: RunConfig, repeat_limit: int) -> TaskSpec:
    """为已就绪的 task 固定选测结果；按 config 限制读取，repeat_limit 为同一失败的停止次数。

    只处理普通工单。已有登记命令始终优先，自动选测只解析宿主可执行文件，找不到时保留缺口。
    """
    issue, root = task.issue, task.workspace
    if not issue or issue.verification_mode != "standard":
        return task
    tests, command, build = [], [], []
    policy = config.permission_policy
    if policy.read == "allow" and "." in policy.read_roots:
        try:
            files = git(root, "ls-files", "--cached", "-z").decode("utf-8").split("\0")
            names = {name for name in files if name and len(name) <= 400} if len(files) <= MAX_FILES + 1 else set()
            tests = sorted(name for name in names if test_path(name))[:12]
            command, build = _select(root, names, tests)
        except (TaskError, OSError, ValueError):
            # 发现失败不能给模型增加读取权限，也不改变已登记命令。
            pass
    spec, build_spec = task.verifier, None
    unavailable = []
    if spec:
        # 项目显式登记的验证流程优先，不额外启动仓库脚本。
        command, source = public_command(spec.argv), "registered"
    else:
        spec, build_spec = _program(task, command), _program(task, build)
        source = "discovered" if spec else "none"
        unavailable = [" ".join(args) for args, selected in ((command, spec), (build, build_spec)) if args and not selected]
    flow = IssueWorkflow(source=source, tests=tests, command=command if spec else [], build=build if build_spec else [],
                         unavailable=unavailable, repeat_limit=repeat_limit)
    return task.model_copy(update={"verifier": spec, "issue_workflow": flow, "issue_build": build_spec})


def empty_suite(text: str, code: int | None) -> bool:
    """根据完整的公开输出 text 和退出码 code 识别未运行用例的常见摘要；部分模块为空时保留其他实测结果。"""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    # 非零退出仅在框架有明确的“无用例”语义时才分类，不能以空模块覆盖实际失败。
    if code not in {0, 1, 5} or re.search(
        r"(?im)^(?:FAIL(?:ED)?\b|ERROR\b|not ok\b)|\b[1-9]\d* (?:failed|errors?)\b", plain,
    ):
        return False
    if re.search(r"(?m)^(?:ok\s+\S+\s+|# tests [1-9]\d*\s*$)|\b[1-9]\d* passed\b", plain):
        return False
    if code == 1:
        return bool(re.search(r"(?im)^No tests found, exiting with code 1\s*$", plain))
    # Python unittest 摘要可能分模块打印，多次执行中任何一条有效测试都不能被空模块覆盖。
    suites = re.findall(r"(?im)^Ran (\d+) tests? in [^\n]*\n\s*OK(?: \(skipped=(\d+)\))?", plain)
    if suites:
        return all(int(total) <= int(skipped or 0) for total, skipped in suites)
    java = re.findall(r"(?im)^(?:\[INFO\]\s+)?Tests run: (\d+),([^\n]*)", plain)
    if java:
        return all(int(total) == 0 or bool(re.search(r"\bSkipped: " + total + r"\b", summary))
                   for total, summary in java)
    return bool(re.search(
        r"(?im)^(?:Ran 0 tests? in |(?:=+\s+)?no tests ran|collected 0 items[ \r]*$|# tests 0\s*$"
        r"|\?\s+\S+\s+\[no test files\]|\[INFO\]\s+No tests to run\.?"
        r"|(?:=+\s+)?\d+ skipped in [\d.]+s|test result: ok\. 0 passed; 0 failed"
        r"|No test files found\b|No tests found\b|:test NO-SOURCE\b)", plain,
    ))
