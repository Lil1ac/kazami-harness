"""按时间和候选身份保留可重查的观察，不从单次失败推断因果。"""

import json
from collections import Counter

from .engine import fingerprint


def observed_conditions(issue, messages):
    """核对最终 messages 中工单 issue 的完整条件原文，缺少原文不等价于语义丢失。"""
    texts = [str(m.get("content") or "") for m in messages if m.get("role") in {"user", "system", "developer"}]
    return [
        dict(
            id=c.id,
            revision=issue.revision,
            digest=fingerprint(c.text),
            exact=any(c.text in s or json.dumps(c.text, ensure_ascii=False)[1:-1] in s for s in texts),
        )
        for c in issue.criteria
    ]


def trace(events):
    """按实际请求序号关联 events，输出可核验的输入、用量和工具节点，不记录模型正文。"""
    stages, pending, seen = [], {}, set()
    counts = Counter()
    for event in events:
        body = event.payload
        kind = event.type
        if kind == "context_checked":
            pending[event.seq] = body
            continue
        record = dict(seq=event.seq, event=kind, ms=event.elapsed_ms)
        if kind == "model_request_started":
            check = pending.get(body.get("input_check_seq"), {})
            conditions = check.get("conditions", [])
            found = {r["id"] for r in conditions if r["exact"]}
            record.update(
                stage="输入",
                conditions=conditions,
                missing=sorted((seen - found) & {r["id"] for r in conditions}),
                input_bytes=check.get("input_bytes"),
                purpose=body.get("purpose"),
                remaining_tools=body.get("remaining_tools"),
                intervenable=body.get("intervenable", True),
                guidance_applied=body.get("guidance_applied", False),
            )
            seen.update(found)
        elif kind == "issue_guidance":
            record.update(stage="策略", status=body["status"], name=body["action"],
                          step=body["step"], digest=body["digest"])
        elif kind == "model_response":
            record.update(
                stage="压缩" if body.get("purpose") == "summary" else "模型",
                usage=body.get("usage"),
                model=body.get("response_model"),
            )
        elif kind in {
            "tool_call_started",
            "tool_started",
            "tool_result",
            "tool_call_finished",
            "tool_finished",
        }:
            name = body.get("name") or body.get("tool_name") or body.get("tool")
            record.update(
                stage="定位"
                if name in {"read_file", "search_files"}
                else "修改"
                if name in {"write_file", "edit_file"}
                else "工具",
                name=name,
                ok=(body.get("result") or {}).get("ok", body.get("ok")),
            )
        elif kind.startswith(
            ("context_compaction", "context_action", "budget_handoff", "verification", "run_finished")
        ):
            record.update(
                stage="压缩" if kind.startswith("context") else "验收" if kind.startswith("verification") else "收尾",
                status=body.get("status")
                or body.get("kind")
                or body.get("stop_reason")
                or (body.get("result") or {}).get("execution_status"),
            )
        else:
            continue
        stages.append(record)
        counts[record["stage"]] += 1
    return dict(events=stages, counts=dict(counts))


def diagnose(row):
    """从 row 的有序投影和独立检查标注首个异常、其他问题与终止原因。"""
    deviations = []
    for step in row.get("trace", {}).get("events", []):
        if step.get("missing"):
            deviations.append(dict(stage="输入", reason="条件原文不再可见，语义待核对", seq=step["seq"], run=step.get("run")))
        if step.get("ok") is False:
            deviations.append(dict(stage="工具", reason="工具调用失败", seq=step["seq"], run=step.get("run")))
    if row.get("changed_check"):
        deviations.append(dict(stage="修改", reason="候选更改了受保护检查"))
    if not row.get("valid"):
        deviations.append(dict(stage="环境", reason=row.get("error") or "评分环境或检查异常"))
    elif "recall" in row:
        if row["recall"] < 1:
            deviations.append(dict(stage="定位", reason="前三个文件未覆盖全部标注"))
    else:
        if row.get("patch") is False:
            deviations.append(dict(stage="修改", reason="未形成代码变更"))
        if row.get("allowed") and not row.get("truth"):
            deviations.append(dict(stage="验收", reason="错误放行"))
        elif row.get("allowed") is False and row.get("truth"):
            deviations.append(dict(stage="验收", reason="错误拒绝"))
        if row.get("target") is False:
            deviations.append(dict(stage="独立评分", reason="目标行为失败"))
        if row.get("regression") is False:
            deviations.append(dict(stage="独立评分", reason="回归失败"))
    if row.get("stop"):
        deviations.append(dict(stage="收尾", reason=row["stop"]))
    return deviations


def issue_history(manager, issue):
    """沿 manager 的持久记录读取 issue 每个候选的完整运行与 CI 事实，不触发远端查询。"""
    from agent_harness.forge.store import rows
    from agent_harness.issues.service import attempt_status
    from agent_harness.storage.runs import RunStore, StorageError

    book = manager.issue_book.get(issue)
    history = []
    unavailable = []  # 保留作业入口和原轮次，防止把准备中的作业计入执行失败。
    with manager.management.store.transaction() as db:
        for item in book["runs"]:
            item.update(attempt_status(manager, db, item))
        remote = rows(db, "ci_checks", issue=issue, limit=-1)
        transfers = rows(db, "forge_actions", issue=issue, limit=-1)
        releases = rows(db, "publication_steps", issue=issue, limit=-1)
        applied = {
            r[0]
            for r in db.execute(
                "SELECT json_extract(body,'$.run_id') FROM integrations "
                "WHERE json_extract(body,'$.kind')='apply' AND json_extract(body,'$.status')='applied'"
            )
        }
        states = {
            r["run_id"]: db.execute(
                "SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1", (r["run_id"],)
            ).fetchone()
            for r in book["runs"]
        }
    for ordinal, run in enumerate(book["runs"], 1):
        if not run["available"]:
            unavailable.append(dict(ordinal=ordinal, job=run["job"], status=run["status"], error=run["error"]))
            continue
        key = run["run_id"]
        state = json.loads(states[key][0]) if states[key] else {}
        try:
            saved = RunStore.read(manager.runs_root, key)
            events = saved.events
            execution = trace(events)
            stamp = saved.manifest.task.guidance
            revision = dict(epoch=stamp.epoch, digest=stamp.digest, evolution=str(stamp.evolution)) if stamp else None
        except (OSError, ValueError, RuntimeError, StorageError):
            events, execution, revision = [], {"events": [], "counts": {}}, None
        ci = [
            dict(
                name=r["name"],
                state=r["state"],
                target=r["target"],
                head=r["head"],
                attempt=r["attempt"],
                reason=r.get("reason"),
            )
            for r in remote
            if r.get("run") == key
        ]
        failed = [r["criterion_id"] for r in state.get("checks", []) if r["status"] != "passed"]
        nodes = diagnose(dict(trace=execution, valid=bool(events), error="运行记录缺失或无法读取"))
        from .evolution.feedback import diagnose_candidate, observed_requests
        feedback = diagnose_candidate(events, state, ci)
        observed = {request.seq for request in observed_requests(events)}
        for step in execution["events"]:
            if step["event"] == "model_request_started" and step["seq"] not in observed:
                # 保留准备阶段供追溯，但不向后续复盘提供虚假的策略干预机会。
                step.update(intervenable=False, guidance_applied=False)
        if state.get("decision") == "return":
            nodes.append(dict(stage="人工审阅", reason=state.get("category") or "退回返修"))
        if failed:
            nodes.append(dict(stage="本地验收", reason="未通过 · " + "、".join(failed)))
        for r in ci:
            if r["state"] in {"failure", "error"}:
                nodes.append(dict(stage="历史 CI", reason=r["target"][:9] + " · " + (r["reason"] or "待核对")))
        history.append(
            dict(
                run=key,
                ordinal=ordinal,
                revision=run["revision"],
                trace=execution,
                ci=ci,
                deviations=nodes,
                adopted=key in applied,
                questions=sum(
                    e.type == "run_finished"
                    and (e.payload.get("result") or {}).get("stop_reason") == "user_question"
                    for e in events
                ),
                repair=run["repair"],
                decision=state.get("decision"), feedback=feedback, strategy=revision,
                patch=state.get("patch_sha256"),
            )
        )
    return dict(
        runs=history,
        unavailable=unavailable,
        releases=releases,
        repairs=sum(int(r["repair"]) for r in history),
        questions=sum(r["questions"] for r in history),
        approvals=sum(r["decision"] == "approve" for r in history),
        takeovers=sum(r["kind"] == "handoff" and r.get("action") == "take" for r in transfers),
        comments=len(book["threads"]),
    )
