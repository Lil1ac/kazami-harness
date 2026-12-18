"""从实际工单的终态、检查与审阅中整理本地反馈，不执行代码，不把正文送入策略模型。"""

import json
from typing import Any

from agent_harness.forge.store import rows as forge_rows
from agent_harness.issues.discovery import empty_suite
from agent_harness.issues.service import read_book
from agent_harness.projects.issue_checks import _environment_error, transient
from agent_harness.schemas import VerificationResult
from agent_harness.storage.runs import RunStore, StorageError
from agent_harness.work.tasks import TaskError
from ..engine import fingerprint
from ..library import get, require

# 人工标签只表示审阅者的判断，需求变化和未分类的退回不纳入策略样本。
REVIEW_FAILURES = {"验收遗漏", "交付越界", "回归问题", "实现质量"}
# 只采纳有明确工程信号的失败，依赖、凭据、网络和未知错误不参与推断。
CI_FAILURES = {"断言失败", "编译错误", "类型错误", "代码规范"}


def regression(result: dict) -> bool:
    """核对 result 中同一任务的修复前后回归。必须原版通过且候选失败，两侧均有稳定的源码证据。"""
    baseline, current = result.get("issue_baseline"), result.get("verification")
    if not baseline or not current or baseline.get("status") != "passed" or current.get("status") != "failed":
        return False
    candidate = VerificationResult.model_validate_json(json.dumps(current))
    return (not transient(candidate) and not _environment_error(candidate)
            and all(row.get("code_before") and row.get("code_before") == row.get("code_after")
                    and row.get("cleanup_status") in {"not_needed", "complete"}
                    and not any(row.get(k) for k in ("cancelled", "timed_out", "output_limit_exceeded"))
                    and not empty_suite(row.get("stdout", "") + "\n" + row.get("stderr", ""), row.get("exit_code"))
                    for row in (baseline, current)))


def observed_requests(events: list) -> list:
    """按同一运行的 events 顺序匹配主执行请求与发送尝试或响应，返回已证实的原请求，重试不重复计数。"""
    pending, observed = {}, []
    for event in events:
        payload = event.payload
        turn = payload.get("model_turn")
        if type(turn) is not int or turn < 1:
            continue
        if event.type == "model_request_started" and payload.get("purpose") == "execution":
            pending[turn] = event
        elif event.type == "model_http_attempt" or (
            event.type == "model_response" and payload.get("purpose") == "execution"
        ):
            # 请求准备事件落盘后仍可能被截止时间拦截。离线客户端没有 HTTP 尝试时只认正式响应。
            request = pending.pop(turn, None)
            if request is not None:
                observed.append(request)
    return observed


def diagnose_candidate(events: list, review: dict, ci: list[dict]) -> dict:
    """由严格关联本次运行的 events、review 与历史 ci 返回受控信号和纳入依据，不包含工具参数与反馈正文。

    人工意见和自动检查同时保留，模型只看到最优先的分类。检查未结束、没有可重放请求或没有明确结论时不制样。
    """
    result = next((e.payload["result"] for e in reversed(events) if e.type == "run_finished"), {})
    requests = observed_requests(events)
    triggered = sum(e.payload.get("guidance_applied") is True for e in requests)
    checks = review.get("checks", [])
    tags = []
    if any(r.get("status") == "failed" for r in checks):
        tags.append("行为检查失败")
    if regression(result):
        tags.append("项目回归失败")
    if any(r["state"] == "failure" and r.get("reason") in CI_FAILURES for r in ci):
        tags.append("历史 CI 失败")
    returned = review.get("decision") == "return"
    if returned and review.get("category") in REVIEW_FAILURES and review.get("note", "").strip():
        tags.append("人工退回·" + review["category"])
    complete = bool(checks) and all(r.get("status") == "passed" for r in checks)
    if not requests or not result or result.get("execution_status") not in {"completed", "failed"}:
        reason = "没有完整的执行和终态记录"
    elif review.get("checking"):
        reason = "正在验收"
    elif tags:
        reason = ""
    elif returned:
        reason = "需求变化或未分类的人工意见"
    elif any(r.get("state") in {"error", "failure"} for r in ci):
        reason = "CI 失败缺少可归因的工程信号"
    elif result.get("validation_status") in {"failed", "error"}:
        reason = "回归缺少可信的原版通过记录或执行环境异常"
    elif not complete:
        reason = "尚无完整的行为验收"
    else:
        reason = ""
    kind = "excluded" if reason else "failure" if tags else "success"
    return dict(kind=kind, tags=tags, reason=reason, category=review.get("category") if returned else None,
                calls=len(requests), triggered=triggered,
                tokens=(result.get("usage") or {}).get("total_tokens") if result.get("usage_complete") else None)


def issue_keys(source: dict) -> list[str]:
    """从已校验的 source 返回主工单及共同复盘的其他工单，开发批次为空列表。"""
    return [source["issue_id"], *source.get("related", [])] if source["issue_id"] else []


def source_proof(db, source: dict) -> str | None:
    """在事务 db 为 source 冻结需求、运行归属、审阅版号和 CI 结论。重复同步时间不影响证据。"""
    facts = []
    for key in issue_keys(source):
        book = read_book(db, key)
        runs = []
        for run in book["runs"]:
            review = db.execute("SELECT MAX(version) FROM issue_reviews WHERE run_id=?", (run["run_id"],)).fetchone()
            job = db.execute("SELECT json_extract(body,'$.status') FROM jobs WHERE id=?", (run["job"],)).fetchone()
            runs.append([run["run_id"], run["revision"], review[0], job[0] if job else None])
        ci = sorted((row["id"], row.get("run"), row["state"], row.get("reason")) for row in
                    forge_rows(db, "ci_checks", issue=key, limit=-1))
        facts.append([key, book["project_id"], book["base_commit"], fingerprint(book["revisions"]), runs, ci])
    return fingerprint(facts) if facts else None


def inspect_adoption(manager, db, project: str, key: str, digest: str, excluded: set[str], offset: int, limit: int) -> list:
    """在 db 选出 project 内已固定 key 和 digest 的真实工单运行，按 offset 和 limit 分页并多取一条。

    manager 检查整个工单的可见性；excluded 排除留出题。先按作业快照筛选，避免扫描其他项目运行日志。
    """
    picked = []
    for (body,) in db.execute("SELECT body FROM issues WHERE project=? ORDER BY json_extract(body,'$.updated_at') DESC", (project,)):
        book = json.loads(body)
        if book["id"] in excluded:
            continue
        try:
            manager.issue_book.visible(db, book)
        except TaskError as error:
            if error.code != "issue_hidden":
                raise
            continue
        for run in reversed(book["runs"]):
            row = db.execute("SELECT json_extract(body,'$.guidance.epoch'), json_extract(body,'$.status') FROM jobs "
                             "WHERE id=? AND json_extract(body,'$.guidance.evolution')=? "
                             "AND json_extract(body,'$.guidance.digest')=?", (run["job"], key, digest)).fetchone()
            if not row:
                continue
            if offset:
                offset -= 1
                continue
            review = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                                (run["run_id"],)).fetchone()
            adopted = db.execute("SELECT 1 FROM integrations WHERE json_extract(body,'$.run_id')=? "
                                 "AND json_extract(body,'$.kind')='apply' AND json_extract(body,'$.status')='applied' LIMIT 1",
                                 (run["run_id"],)).fetchone()
            picked.append((book["id"], run["run_id"], row[0], row[1], json.loads(review[0]) if review else {},
                           bool(adopted), [r for r in forge_rows(db, "ci_checks", issue=book["id"], limit=-1)
                                           if r.get("run") == run["run_id"]]))
            if len(picked) > limit:
                return picked
    return picked


def impact(manager, key, offset: int, limit: int) -> dict[str, Any]:
    """读取 manager 中指定进化任务 key 的已签发工单，按 offset 和 limit 展示真实触发与审阅，不作因果估计。"""
    from .evidence import check_source, holdout_issues
    with manager.lab.store.transaction() as db:
        item = get(db, "evolution", key)
        plan = item["plan"]
        if plan["target"] == "review":
            from .review.evidence import adoption
            return adoption(manager, db, item, offset, limit)
        check_source(manager, db, plan["config"]["source"])
        require(item["active_digest"], "此策略从未签发给实际工单。")
        samples = inspect_adoption(manager, db, plan["project"], str(key), item["active_digest"],
                                   holdout_issues(db), offset, limit)
    items = []
    for issue, run, epoch, status, review, adopted, ci in samples[:limit]:
        events = []
        try:
            saved = RunStore.read(manager.runs_root, run)
            stamp = saved.manifest.task.guidance
            if (stamp and stamp.evolution == str(key) and stamp.epoch == epoch
                    and stamp.digest == item["active_digest"] and saved.manifest.task.issue
                    and str(saved.manifest.task.issue.id) == issue):
                events = saved.events
        except (StorageError, OSError, ValueError, RuntimeError):
            # 未开始或记录不可读时，保留已签发的事实，不能把缺失当成零触发。
            pass
        feedback = diagnose_candidate(events, review, ci)
        items.append(dict(issue=issue, run=run, epoch=epoch, status=status, decision=review.get("decision"),
                          adopted=adopted, feedback=feedback if feedback["calls"] else None))
    return dict(items=items, more=len(samples) > limit, offset=offset)
