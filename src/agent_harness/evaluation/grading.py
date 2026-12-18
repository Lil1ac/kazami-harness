"""可独立补评分的回放评分器。公开检查决定工作流是否放行，隐藏检查只判定实际行为。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from agent_harness.execution.python import prepare_python_execution
from agent_harness.issues.materials import redact
from agent_harness.projects.issue_checks import _changed_check, _environment_error
from agent_harness.runtime.verifier import Verifier
from agent_harness.schemas import VerifierSpec
from agent_harness.projects.integration_files import git
from .engine import materialize, fingerprint, files_at
from .datasets import validate_files


async def check(root, config, bundle, files, name, marker=""):
    """用 config 的进程限制在 root 临时副本中运行 name，marker 仅用于确认原始断言。"""
    settings = bundle["settings"]
    argv = settings["commands"][name]
    hidden = name == "hidden"
    changed = _changed_check(argv, bundle["source"], files)
    if hidden and set(files).intersection(bundle["hidden"]):
        changed = True
    if changed or any(
        arg in bundle["source"] and bundle["source"].get(arg) != files.get(arg) for arg in argv[1:]
    ):
        return dict(status="blocked", reason="检查脚本已变化", ms=0, candidate_changed_check=True)
    with TemporaryDirectory(dir=root, prefix="grade-") as directory:
        workspace = Path(directory) / "src"
        material = {**files, **(bundle["hidden"] if hidden else {})}
        await asyncio.to_thread(materialize, workspace, validate_files(material))
        # 给 Verifier 独立 Git 根，避免命令向上找到宿主仓库。另用全文核对覆盖被忽略文件。
        await asyncio.to_thread(git, workspace, "init", "--object-format=sha1", "-q")
        with (workspace / ".git" / "info" / "exclude").open("a", encoding="utf-8") as stream:
            stream.write("\n__pycache__/\n.pytest_cache/\n")
        before = await asyncio.to_thread(files_at, workspace)
        run = uuid4()
        spec = VerifierSpec(
            kind="project_tests",
            cwd=workspace,
            timeout_seconds=settings["timeout"],
            argv=[part.replace("{workspace}", str(workspace)) for part in argv],
        )
        execution = prepare_python_execution(
            workspace, settings["paths"], python_executable=settings["interpreter"]
        )
        start = time.monotonic()
        result = await Verifier(config.limits, Path(directory) / "logs").run(
            spec, workspace, run, python_execution=execution
        )
        elapsed = round((time.monotonic() - start) * 1000, 2)
        output = (result.stdout or "") + "\n" + (result.stderr or "")
        status, reason = result.status, ""
        if (
            _environment_error(result)
            or result.cancelled
            or result.timed_out
            or result.cleanup_status not in {"not_needed", "complete"}
        ):
            status, reason = "error", "超时" if result.timed_out else "环境或进程异常"
        elif (
            not result.code_before
            or result.code_before != result.code_after
            or before != await asyncio.to_thread(files_at, workspace)
        ):
            status, reason = "blocked", "检查修改了源码"
        elif (
            marker
            and status == "failed"
            and not any(marker in line and not line.startswith((" ", "\t")) for line in output.splitlines())
        ):
            status, reason = "blocked", "未出现预期断言"
        return dict(
            status=status,
            reason=reason,
            exit=result.exit_code,
            ms=elapsed,
            detail="" if hidden else redact(output.replace(str(workspace), ".")[-1400:]),
        )


async def preflight(root, config, item, bundle, env):
    """预检 item 原版及参考解；将检查结果和 env 绑定到当前版本，不调用模型。"""
    facts, problems = {}, []
    draft = item["draft"]
    if item["mode"] == "search":
        for target in draft["targets"]:
            path, _, number = target.partition(":")
            lines = bundle["source"].get(path, "").splitlines()
            if not lines or (
                number
                and (
                    not number.isdigit()
                    or not 1 <= int(number) <= len(lines)
                    or bundle["query"] not in lines[int(number) - 1]
                )
            ):
                problems.append("标注位置与原版不符")
        if not draft["targets"] or not bundle["query"].isidentifier():
            problems.append("缺少有效查询或定位标注")
    else:
        for side in ("source", "reference"):
            for name in bundle["settings"]["commands"]:
                expect = "failed" if side == "source" and name != "regression" else "passed"
                result = await check(
                    root, config, bundle, bundle[side], name, draft["marker"] if expect == "failed" else ""
                )
                label = ("原版" if side == "source" else "参考解") + "/" + name
                facts[label] = result
                if result["status"] != expect:
                    problems.append(
                        label + " · " + (result["reason"] or ("未复现" if expect == "failed" else "未通过"))
                    )
        for condition in bundle["criteria"]:
            if not condition["checks"] or any(name not in draft["checks"] for name in condition["checks"]):
                problems.append("验收条件缺少检查 · " + condition["id"])
    valid = not problems
    return dict(
        valid=valid,
        reasons=problems,
        facts=facts,
        environment=env,
        certificate=fingerprint([item["revision"], env, facts]) if valid else None,
    )


async def evaluate_candidate(root, config, bundle, files, arm):
    """用 arm 的放行条件检查 files，最后在独立副本评分，区分漏检、误拒和不可评分。"""
    names = [name for name in bundle["settings"]["commands"] if name != "hidden"]
    # 原始对照也执行相同的事后核查，但放行决策与耗时只计入实际选用的策略。
    checks = {}
    for name in [*names, "hidden"]:
        checks[name] = await check(root, config, bundle, files, name)
    # 候选破坏检查是可归因的任务失败。不能借修改测试把本试次从配对分母中移除。
    changed_check = any(x.get("candidate_changed_check") for x in checks.values())
    valid = changed_check or all(x["status"] in {"passed", "failed"} for x in checks.values())
    selected = names if arm.validation == "criteria" else ["regression"]
    allowed = not changed_check and all(checks[k]["status"] == "passed" for k in selected)
    truth = not changed_check and checks["hidden"]["status"] == checks["regression"]["status"] == "passed"
    conditions = [
        {
            "id": c["id"],
            "text": c["text"],
            "pass": all(checks["check/" + k]["status"] == "passed" for k in c["checks"]),
        }
        for c in bundle["criteria"]
    ]
    # 独立评分不回传隐藏测试源码、断言或内部文件路径。
    return dict(
        checks=checks,
        changed_check=changed_check,
        conditions=conditions,
        allowed=allowed if valid else None,
        truth=truth if valid else None,
        valid=valid,
        correct=allowed == truth if valid else None,
        regression=checks["regression"]["status"] == "passed",
        target=checks["hidden"]["status"] == "passed",
        policy_ms=sum(checks[n]["ms"] for n in selected),
        grading_ms=checks["hidden"]["ms"],
        coverage=sum(c["pass"] for c in conditions) / len(conditions) if conditions else None,
    )
