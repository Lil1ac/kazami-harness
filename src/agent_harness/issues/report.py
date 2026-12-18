"""从固定候选、模型说明和真实执行回执生成修复报告，结论不依赖模型自报的通过数。"""

import json
from pathlib import PurePosixPath
import re
from uuid import UUID

from agent_harness.issues.contract import checks_for, needs_ack, violations
from agent_harness.issues.discovery import public_command, test_path
from agent_harness.issues.materials import redact
from agent_harness.schemas import IssueCommandReceipt


def _analysis(answer: str | None) -> dict:
    """从 answer 提取有标题的根因、措施与风险；缺少标题时只保留摘要，不推断根因。"""
    text = redact(answer or "").strip()
    result = {"cause": "", "change": "", "risk": ""}
    labels = {"根因": "cause", "修复": "change", "修复内容": "change", "风险": "risk", "验证": ""}
    section = ""
    for line in text.splitlines():
        stripped = line.strip().lstrip("#- ").replace("**", "").strip()
        match = re.match(r"^(根因|修复内容|修复|风险|验证)(?:[：:]\s*(.*)|$)", stripped)
        if match:
            section, stripped = labels[match[1]], match[2] or ""
        if section and stripped:
            result[section] = (result[section] + "\n" + stripped).strip()[:2000]
    if not any(result.values()):
        result["change"] = text[:2000]
    return result


def _execution(detail) -> dict | None:
    """从进程回执 detail 提取脱敏关键证据，None 表示没有真实执行，完整输出仍以原 Run 为准。"""
    if detail is None:
        return None
    return {"status": detail.status, "reason": detail.reason, "exit_code": detail.exit_code,
            "elapsed_ms": detail.elapsed_ms, "output": redact(detail.stdout + "\n" + detail.stderr).strip()[-1800:],
            "truncated": detail.truncated or len(detail.stdout) + len(detail.stderr) > 1800}


def _tools(events) -> list[dict]:
    """将 events 中受控命令的开始与同步回执配对，后台进程以最终快照为准，最多展示最近十二条。"""
    calls, commands = {}, {}
    for event in events:
        value = event.payload
        if event.type == "tool_started" and value.get("name") == "run_command":
            try:
                command = json.loads(value["arguments_json"])["argv"]
                if isinstance(command, list) and all(isinstance(part, str) for part in command):
                    calls[value["call_id"]] = " ".join(public_command(command))[:300]
            except (KeyError, TypeError, ValueError):
                continue
        elif event.type == "tool_result" and value.get("name") == "run_command":
            name = calls.pop(value["call_id"], "")
            data = value["result"].get("data") or {}
            if name and not data.get("accepted") and "exit_code" in data:
                ok = (value["result"]["ok"] and data["exit_code"] == 0 and not data.get("error_code")
                      and data.get("cleanup_status", "not_needed") in {"complete", "not_needed"}
                      and not any(data.get(field) for field in ("timed_out", "cancelled", "output_limit_exceeded")))
                commands[value["call_id"]] = {"command": name, "exit_code": data["exit_code"], "ok": ok}
        elif event.type == "command_snapshot":
            row = value["command"]
            if row["status"] in {"completed", "failed", "cancelled"}:
                # 同步执行也会产生进程快照；消费配对键，随后到达的工具结果不再重复计入。
                calls.pop(row["call_id"], None)
                data = row.get("result") or {}
                code = data.get("exit_code")
                ok = (row["status"] == "completed" and code == 0 and not data.get("error_code")
                      and data.get("cleanup_status") in {"complete", "not_needed"}
                      and not any(data.get(field) for field in ("timed_out", "cancelled", "output_limit_exceeded")))
                commands[row["id"]] = {"command": (("临时自测 · " if row.get("probe_path") else "") + " ".join(public_command(row["argv"])))[:300],
                                       "exit_code": code, "ok": ok}
    return list(commands.values())[-12:]


def command_receipts(run_id: UUID, events, previous: list[IssueCommandReceipt]) -> list[IssueCommandReceipt]:
    """为 run_id 中 events 的终态回执标记来源，和同一预算段的 previous 合并后仅返回最近十二条。"""
    current = [IssueCommandReceipt(run_id=run_id, **row) for row in _tools(events)]
    return [*previous, *current][-12:]


def report(view, state: dict, events, blocked: str) -> dict:
    """以 view 的固定补丁、审阅 state 及当前轮 events 构建只读报告；blocked 非空时给出批准阻塞原因。"""
    issue, result, flow = view.issue, view.result, view.issue_workflow
    standard = issue.verification_mode == "standard"
    files = [item.model_dump() for item in view.project.files] if view.project else []
    unverified = []
    for item in issue.criteria:
        passed = {row["check"] for row in state["checks"]
                  if row["criterion_id"] == item.id and row["status"] == "passed"}
        bound = checks_for(issue, item.id)
        if not bound or not set(bound) <= passed:
            unverified.append(item.text)
    gaps = []
    if standard:
        if not result.issue_baseline or result.issue_baseline.status != "failed":
            gaps.append("未在修复前取得可核对的失败断言。")
        else:
            gaps.append("修前存在失败，仍需核对断言与本次缺陷的关系。")
        if any(test_path(item["path"]) and item["status"] != "added" for item in files):
            gaps.append("已有测试发生变化，请核对断言是否仍覆盖原行为。")
        if any(PurePosixPath(item["path"]).name in {
            "package.json", "pom.xml", "build.gradle", "build.gradle.kts", "pyproject.toml", "pytest.ini",
            "conftest.py", "Cargo.toml", "go.mod", "setup.cfg",
        } for item in files):
            gaps.append("构建或测试配置发生变化，请核对执行入口和覆盖范围。")
        if flow and flow.unavailable:
            gaps.append("本机缺少可用的启动器，未执行 " + "、".join(flow.unavailable) + "。")
        if flow and flow.build and (not result.issue_build_attempts or result.issue_build_attempts[-1].result.status != "passed"):
            gaps.append("未取得当前候选的成功构建回执。")
    if not result.verification:
        gaps.append("未取得本轮项目回归结果。")
    elif result.verification.reason == "no_tests":
        gaps.append("项目测试未收集到用例，不能视为通过。")
    elif result.verification.status != "passed":
        gaps.append("当前候选的项目回归未通过。")
    return {
        "run_id": str(view.run_id), "version": state["version"], "mode": issue.verification_mode,
        "analysis": _analysis(result.final_answer), "files": files,
        "test_files": [item["path"] for item in files if test_path(item["path"])],
        "source": flow.source if flow else "registered" if view.verification_kind else "none",
        "command": redact(" ".join(flow.command))[:500] if flow else "",
        "build_command": " ".join(flow.build) if flow else "",
        "build_attempts": [{"attempt": item.repair_attempt, "result": _execution(item.result), "run_id": str(item.run_id)}
                           for item in result.issue_build_attempts],
        "baseline": _execution(result.issue_baseline), "baseline_run": result.issue_baseline_run_id,
        "attempts": [{"attempt": item.repair_attempt, "result": _execution(item.result),
                      "run_id": str(getattr(item, "run_id", view.run_id))}
                     for item in (*result.issue_prior_attempts, *result.verification_attempts)],
        "regression": _execution(result.verification),
        "commands": [item.model_dump(mode="json") for item in command_receipts(view.run_id, events, result.issue_prior_commands)],
        "repair_attempts": result.repair_attempts, "stop_reason": result.stop_reason,
        "unverified": unverified, "gaps": gaps, "requires_ack": needs_ack(issue), "can_approve": not blocked,
        "outside": violations(issue, view.project.files) if view.project else [],
        "blocked": blocked, "accepted": state.get("accept_unverified", False),
    }
