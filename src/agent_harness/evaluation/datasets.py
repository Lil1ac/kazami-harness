"""将项目工单或指定提交封存为只读材料，禁止工作目录与评分目录互相包含。"""

import difflib
import platform
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from agent_harness.projects.integration_files import IntegrationFiles, safe_name
from agent_harness.projects.issue_checks import _read_snapshots
from agent_harness.projects import ProjectError
from agent_harness.execution.python import prepare_python_execution, python_command
from agent_harness.work.tasks import TaskError
from .engine import fingerprint
from .library import require


def environment():
    """返回当前评测代码和解释器的身份摘要，环境变化后已有证书不得沿用。"""
    root = Path(__file__).resolve().parents[1]
    code = {
        p.relative_to(root).as_posix(): fingerprint(p.read_bytes().hex())
        for p in sorted(root.rglob("*.py"))
        if p.is_file() and not p.is_symlink()
    }
    return fingerprint([sys.version, platform.platform(), sys.executable, code])


def validate_files(files):
    """校验 files 的大小、路径与内容，防止题集通过特殊路径覆盖宿主文件。"""
    require(0 < len(files) <= 10000, "源码为空或超过一万个文件。")
    size, seen = 0, set()
    for path, body in files.items():
        name = safe_name(path).casefold()
        require(name not in seen and isinstance(body, str) and "\0" not in body, "只接受路径唯一的文本源码。")
        seen.add(name)
        size += len(body.encode())
        require(size <= 8 * 1024 * 1024, "当前回放单份源码上限为 8 MiB。")
    return files


def diff(before, after):
    """从 before 与 after 的真实文本计算按文件排列的差异，允许新增与删除。"""
    return [
        {
            "file": f,
            "diff": "".join(
                difflib.unified_diff(
                    before.get(f, "").splitlines(True),
                    after.get(f, "").splitlines(True),
                    fromfile="a/" + f,
                    tofile="b/" + f,
                )
            ),
        }
        for f in sorted(before.keys() | after.keys())
        if before.get(f) != after.get(f)
    ]


def policy(manager, draft):
    """核对 manager 当前授权并返回 draft 绑定的命令及环境。条件与独立检查必须可区分。"""
    permit = manager.run_config.permission_policy
    require(permit.read == "allow" and "." in permit.read_roots, "需要允许读取完整项目。")
    preset = manager.issue_book.preset(draft.project)
    if draft.issue:
        book = manager.issue_book.get(draft.issue)
        require(book["project_id"] == preset.id, "工单项目已变化。")
    if draft.query:
        return {}
    require(permit.verification != "deny", "宿主不允许执行验收。")
    require(
        preset.test_argv and draft.checks and draft.hidden and draft.hidden not in draft.checks,
        "请配置项目回归、公开行为检查与不同的独立评分检查。",
    )
    execution = prepare_python_execution(
        preset.path, preset.python_paths, python_executable=preset.python_executable
    )
    result = {"regression": python_command(preset.test_argv, execution)}
    for name in [*draft.checks, draft.hidden]:
        require(name in preset.issue_argv, "登记的检查不存在，请重新核对。")
        result["hidden" if name == draft.hidden else "check/" + name] = python_command(
            preset.issue_argv[name], execution
        )
    for argv in result.values():
        require(
            all(not Path(arg).is_absolute() and ".." not in Path(arg).parts for arg in argv[1:]),
            "回放命令必须使用副本内的相对路径。",
        )
    require(result["hidden"] not in [v for k, v in result.items() if k != "hidden"], "独立评分不能复用公开命令。")
    return dict(
        commands=result,
        paths=preset.python_paths,
        timeout=preset.test_timeout_seconds,
        interpreter=str(execution.executable) if execution.executable else None,
    )


def issue_prompt(spec: dict) -> str:
    """由工单修订 spec 生成公开题面，制题和独立留出检查共享同一格式。"""
    return spec["actual"] + "\n预期：" + spec["expected"]


def capture(manager, draft):
    """从 manager 已登记仓库提取 draft 指定的历史树；仅保存固定版本，不复制 .git 或用户工作区。"""
    preset = manager.issue_book.preset(draft.project)
    book = manager.issue_book.get(draft.issue) if draft.issue else None
    spec = book["revisions"][-1] if book else None
    if draft.run:
        require(book and any(r["run_id"] == str(draft.run) for r in book["runs"]), "候选与工单不一致。")
        view = manager.get_run(draft.run)
        require(view.issue, "候选没有绑定工单。")
        spec = view.issue.model_dump(mode="json")
    if spec:
        draft.base = book["base_commit"]
        draft.prompt = draft.prompt.strip() or issue_prompt(spec)
        if not draft.checks:
            draft.checks = list(dict.fromkeys(name for c in spec["criteria"] for name in c["checks"]))
    require(draft.base and draft.prompt.strip(), "请选择修复前提交并填写公开题面。")
    settings = policy(manager, draft)
    try:
        path, base, _ = manager.projects._inspect_base(preset, draft.base)
        with TemporaryDirectory(dir=manager.runs_root, prefix=".snapshot-") as temp:
            storage = IntegrationFiles(Path(temp))

            def load(tree):
                """从 tree 的文件清单读取受限 UTF-8 源码字典。"""
                return validate_files({k: storage.read(v).decode("utf-8") for k, v in tree.items()})

            trial = None
            if draft.run:
                require(view.project and view.project.base_commit == base, "候选基线不符。")
                _, source, candidate, _ = _read_snapshots(manager.projects, view.project, preset, storage)
                original, trial = load(source), load(candidate)
            else:
                original = load(storage.git_tree(path, base))
            if draft.query:
                require(draft.query.isidentifier() and draft.targets, "请输入 Python 标识符和标注位置。")
                return dict(base=base, source=original, query=draft.query, settings=settings)
            require(draft.reference or trial, "需要参考修复提交或已核对的候选。")
            reference = trial.copy() if trial else {}
            if draft.reference:
                _, target, _ = manager.projects._inspect_base(preset, draft.reference)
                reference = load(storage.git_tree(path, target))
            if draft.candidate:
                require(not draft.run, "待检提交与运行二选一。")
                _, target, _ = manager.projects._inspect_base(preset, draft.candidate)
                trial = load(storage.git_tree(path, target))
            # 独立脚本从实际执行树中剥离，评分时仅注入一次性评分副本。
            hidden = {}
            for arg in settings["commands"]["hidden"][1:]:
                name = arg.split("::")[0].replace("\\", "/").removeprefix("{workspace}/")
                if name in reference and name.endswith((".py", ".js", ".mjs", ".cjs")):
                    hidden[name] = reference.pop(name)
                    original.pop(name, None)
                    if trial is not None:
                        trial.pop(name, None)
            require(hidden, "独立评分需要登记相对路径的独立测试脚本。")
            require(
                all(
                    not set(hidden).intersection(
                        a.partition("::")[0].replace("\\", "/").removeprefix("{workspace}/") for a in args[1:]
                    )
                    for key, args in settings["commands"].items()
                    if key != "hidden"
                ),
                "公开检查和隐藏评分不可共用脚本。",
            )
            criteria = (
                spec["criteria"]
                if spec
                else [dict(id=f"c{i}", text=name, checks=[name]) for i, name in enumerate(draft.checks)]
            )
            changes = diff(original, trial if trial is not None else reference)
            groups = [
                {"name": title, "files": [b["file"] for b in changes if ("test" in b["file"].lower()) == tests]}
                for title, tests in (("实现", False), ("测试", True))
            ]
            if draft.run:
                from agent_harness.review.patches import compare

                # 只带回分组名称，不带回审阅意见、正确标签和历史评分。
                labels = {}
                for block in compare(manager, book, draft.run)["blocks"]:
                    if block["group"] != "未归组":
                        labels.setdefault(block["group"], []).append(block["path"])
                groups = [dict(name=label, files=paths) for label, paths in labels.items()] + groups
            return dict(
                base=base,
                source=original,
                reference=reference,
                groups=groups,
                candidate=trial if trial is not None else reference,
                settings=settings,
                hidden=hidden,
                criteria=criteria,
                revision=spec["revision"] if spec else 1,
                expected=spec["expected"] if spec else draft.prompt,
                constraints=spec["constraints"] if spec else "",
            )
    except (ProjectError, UnicodeError, ValueError, OSError) as exc:
        raise TaskError("evaluation_source", "无法冻结仓库，请核对提交、解释器与文本文件范围。") from exc
