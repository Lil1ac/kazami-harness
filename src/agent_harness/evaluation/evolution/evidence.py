"""收集可见失败事实，隔离开发反馈与留出实验；生成模型不读取原始工单、题面或参考解。"""

from collections import Counter

from agent_harness.guidance import READ_TOOLS, replay
from agent_harness.issues.service import read_book
from ..datasets import issue_prompt
from ..diagnostics import issue_history
from ..engine import fingerprint
from ..library import content, get, require, rows
from .clustering import analyze, describe, select_samples
from .feedback import issue_keys, source_proof
from .models import Source


def record(run, reason, steps, *, family, signals=None, batch_id=None):
    """将 run 的 steps 投影成私有证据。reason 为空表示成功，family 防重复计题。

    signals 可补充独立评分和已结算用量，缺失时仅采用有回执的事实。batch_id 仅供页面回溯。
    """
    events = []
    facts = dict(signals or {})
    usage = []
    for step in steps:
        if step["event"] == "model_response":
            usage.append((step.get("usage") or {}).get("total_tokens"))
        if step["event"] == "run_finished" and step.get("status"):
            facts.setdefault("stop", step["status"])
        if step["event"].startswith("verification") and step.get("status"):
            facts["verification"] = step["status"]
            facts["wrote_after_verification"] = False
        if step["event"] not in {"tool_result", "model_request_started"}:
            continue
        row = {k: step[k] for k in ("event", "run", "seq", "purpose", "ok", "intervenable", "remaining_tools")
               if k in step}
        if row["event"] == "tool_result":
            name = step.get("name")
            row["name"] = name if name in READ_TOOLS | {"write_file", "edit_file"} else "other"
            if facts.get("verification") and row.get("ok") and name in {"write_file", "edit_file"}:
                facts["wrote_after_verification"] = True
        events.append(row)
    if usage and all(type(v) is int and v >= 0 for v in usage):
        facts.setdefault("tokens", sum(usage))
    return dict(run=run, reason=reason, events=events, trace=fingerprint(events), family=family,
                signals=facts, batch_id=batch_id)


def trial_record(db, batch, trial, family):
    """从 db 读取开发批次 batch 的 trial，按 family 绑定私有题族，留出数据一律拒绝。"""
    require(batch["protocol"]["split"] == "dev", "留出轨迹不得用于生成。")
    reason = "" if trial["delivery"] else "补丁正确但未交付" if trial["truth"] else "独立检查失败"
    steps = content(db, trial["detail"])["trace"]["events"]
    signals = dict(tokens=trial.get("tokens"), regression=trial.get("regression"),
                   triggered=trial.get("guidance_applied", False))
    if trial.get("stop"):
        signals["stop"] = trial["stop"]
    return record(trial["run_id"], reason, steps, family=family, batch_id=batch["id"], signals=signals)


def marker(value: str) -> str:
    """将公开要求 value 去掉空白、统一大小写后散列，拦截同题改标题后跨分区。"""
    return fingerprint("".join(value.casefold().split()))


def evidence(manager, source: Source) -> tuple[str, list, dict]:
    """读出 source 的失败信号、触发时机与应排除的同源信息。manager 负责检查原仓库和工单可见性。"""
    excluded = dict(issues=[], families=[], prompts=[], origins=[])
    runs = []
    if source.issue_id:
        selection = source.model_dump(mode="json")
        with manager.lab.store.transaction() as db:
            check_source(manager, db, selection, for_evaluation=True)
            excluded["state"] = source_proof(db, selection)
        project = None
        for issue in issue_keys(selection):
            book = manager.issue_book.get(issue)
            project = project or book["project_id"]
            require(project == book["project_id"], "只能同时复盘同一项目的工单。")
            excluded["issues"].append(issue)
            for revision in book["revisions"]:
                excluded["prompts"].extend([marker(revision["description"]), marker(revision["actual"]),
                                            marker(revision["actual"] + revision["expected"]), marker(issue_prompt(revision))])
            history = issue_history(manager, issue)
            failed = False
            for entry in history["runs"]:
                signals = entry["feedback"]
                if signals["kind"] == "excluded":
                    continue
                reason = signals["tags"][0] if signals["kind"] == "failure" else ""
                failed = failed or bool(reason)
                row = record(entry["run"], reason, entry["trace"]["events"], family="issue/" + issue,
                             signals=dict(triggered=signals["triggered"] > 0, tags=signals["tags"]))
                row["issue_id"] = issue
                runs.append(row)
            require(failed, f"工单 {issue[:8]} 缺少可复盘的失败证据，请核对检查或人工退回类型。")
        excluded["proof"] = fingerprint([excluded["state"], runs])
        if source.proof:
            require(source.proof == excluded["proof"], "工单证据已变化，请重新核对复盘来源。")
    else:
        with manager.lab.store.transaction() as db:
            batch = get(db, "batch", source.batch_id)
            protocol = batch["protocol"]
            require(protocol["mode"] == "agent" and protocol["split"] == "dev"
                    and batch["status"] == "completed", "只能复盘已结束的开发集 Agent 批次。")
            cases = [get(db, "case", key) for key in protocol["cases"]]
            require(len({c["project"] for c in cases}) == 1, "请先按项目划分开发批次。")
            project = cases[0]["project"]
            exclude(cases, excluded)
            families = {c["id"]: family_key(c) for c in cases}
            for trial in batch["trials"]:
                if not trial.get("valid") or trial.get("changed_check"):
                    continue
                row = trial_record(db, batch, trial, families[trial["case_id"]])
                if row["events"]:
                    runs.append(row)
        for case in cases:
            manager.lab.load(case["id"])
    require(any(r["reason"] for r in runs), "缺少可核验的行为失败或未交付轨迹。")
    return project, runs, excluded


def family_key(case):
    """返回 case 的跨批次身份，同工单衍生的开发题与该工单原始轨迹合计一题。"""
    return "issue/" + case["draft"]["issue"] if case["draft"]["issue"] else "family/" + case["family"]


def available(case, project, exclusion) -> bool:
    """检查 case 是否为同项目独立留出题，exclusion 记录来源题族、工单、公开要求和固定材料身份。"""
    return (not case["archived"] and case["project"] == project and case["mode"] == "validation"
            and case["split"] == "test" and case["family"] not in exclusion["families"]
            and case["origin"] not in exclusion["origins"] and case["draft"]["issue"] not in exclusion["issues"]
            and marker(case["draft"]["prompt"]) not in exclusion["prompts"])


def holdout_issues(db) -> set[str]:
    """由 db 读取留出集使用过的工单编号，归档和修改标题不允许改变已使用事实。"""
    return {c["draft"]["issue"] for c in rows(db, "case") if c["split"] == "test" and c["draft"]["issue"]}


def check_source(manager, db, source: dict, *, for_evaluation: bool = False) -> None:
    """由 manager 在 db 核验 source 来源可见性。for_evaluation 为真时也检查新近加入留出集的工单。"""
    selected = issue_keys(source)
    held = holdout_issues(db) if selected and for_evaluation else set()
    for issue in selected:
        manager.issue_book.visible(db, read_book(db, issue))
        require(issue not in held, "不能使用留出工单提出或验证策略。")


def exclude(cases, known):
    """将开发 cases 的来源身份加入 known，防止同工单、同题族、同材料或同公开要求跨到留出集。"""
    for case in cases:
        known["origins"].append(case["origin"])
        known["families"].append(case["family"])
        known["prompts"].append(marker(case["draft"]["prompt"]))
        if case["draft"]["issue"]:
            known["issues"].append(case["draft"]["issue"])


def profile(records):
    """给 records 的聚类快照添加工作台回溯索引。仅在本地显示，禁止直接拼入提议请求。"""
    result = analyze(records)
    assigned = {key for group in result["clusters"] for key in group["members"]}
    singles = sorted(r["run"] for r in records if r["reason"] and r["run"] not in assigned)
    examples = set(singles) | {g["representative"] for g in result["clusters"]}
    return dict(result, singles=singles,
                origins={r["run"]: dict(batch_id=r.get("batch_id"), issue_id=r.get("issue_id")) for r in records},
                representatives={r["run"]: describe(r) for r in records if r["run"] in examples})


def _sample(row):
    """从开发轨迹 row 提取匿名工具分布和最近 12 个干预机会，禁止带出原始事件和运行标识。"""
    sample = describe(row)
    counts, remaining = Counter(), []
    previous, streak, longest = None, 0, 0
    for event in row["events"]:
        if previous != event.get("run"):
            previous, streak = event.get("run"), 0
        if event["event"] == "tool_result" and type(event.get("ok")) is bool:
            name = event.get("name")
            counts[name if name in READ_TOOLS | {"write_file", "edit_file"} else "other"] += 1
            streak = streak + 1 if name in READ_TOOLS else 0
            longest = max(longest, streak)
        elif (event["event"] == "model_request_started" and event.get("purpose") == "execution"
              and event.get("intervenable", True)):
            value = event.get("remaining_tools")
            remaining.append(value if type(value) is int and value >= 0 else None)
    sample.update(tool_counts=dict(counts), longest_lookup_streak=longest, remaining_at_requests=remaining[-12:],
                  tool_limit_reached=row.get("signals", {}).get("stop") == "max_tool_calls")
    return sample


def examples(records, analysis):
    """将 records 投影为匿名摘要。analysis 缺失或无跨题簇时按原顺序抽样，最多 10 个失败和 4 个成功。"""
    kinds = Counter(describe(row)["result"] for row in records)
    if not analysis or not analysis["clusters"]:
        selected = [r for r in records if r["reason"]][:10] + [r for r in records if not r["reason"]][:4]
        return dict(counts=dict(kinds), samples=[_sample(r) for r in selected])
    selected = select_samples(records, analysis)
    # 模型只能看到样本对应的局部序号与行为描述，看不到题号、原始事件、成员或摘要指纹。
    groups = {key: g for g in analysis["clusters"] for key in g["members"]}
    samples = []
    for row in selected:
        sample = _sample(row)
        if group := groups.get(row["run"]):
            sample["pattern"] = dict(label=group["label"], families=group["families"],
                                     count=group["count"], target=group["id"] == analysis["target"],
                                     representative=row["run"] == group["representative"],
                                     loss_families=group["loss_families"], triggered=group["triggered"])
        samples.append(sample)
    return dict(counts=dict(kinds), samples=samples)


def replay_report(records, strategy, analysis):
    """回放 records 上的 strategy，额外统计 analysis 中目标簇命中数。回放不作为实测收益。"""
    target = set(next((g["members"] for g in analysis["clusters"] if g["id"] == analysis["target"]), ()))
    details, failed, hits, others = [], 0, 0, 0
    for row in records:
        points = replay(row["events"], strategy)
        failed += int(bool(row["reason"]))
        if points:
            if row["reason"]:
                hits += 1
            else:
                others += 1
        details.append(dict(run=row["run"], failure=row["reason"], points=points, trace=row["trace"]))
    return dict(runs=len(records), failed=failed, failed_hits=hits, other_hits=others, details=details,
                target_runs=len(target), target_hits=sum(bool(d["points"]) and d["run"] in target for d in details))


def development_records(db, batch):
    """读取开发配对 batch 的候选轨迹。即使调用方传错批次也拒绝在 db 提取留出反馈。"""
    require(batch["protocol"]["split"] == "dev", "独立验收不参与后续生成。")
    result = []
    families = {key: family_key(get(db, "case", key)) for key in batch["protocol"]["cases"]}
    for trial in batch["trials"]:
        if trial["strategy"] != "candidate" or not trial.get("valid") or trial.get("changed_check"):
            continue
        result.append(trial_record(db, batch, trial, families[trial["case_id"]]))
    return result


def feedback(result, records):
    """组合开发配对 result 与候选轨迹 records，优先返回匿名退化样本，保留同题改动前后的差异。"""
    pairs = {p["candidate"]["run_id"]: p for p in result["pairs"]}
    losses, other_failures, passed = [], [], []
    for row in records:
        pair = pairs[row["run"]]
        row.setdefault("signals", {}).update(loss=pair["loss"], triggered=pair["triggered"])
        if pair["loss"]:
            losses.append(row)
        elif row["reason"]:
            other_failures.append(row)
        else:
            passed.append(row)
    # 只附上可核对的变化，避免逐题原文、批次号和运行号流进模型。优先呈现失败而不是随机截断。
    samples = []
    for row in (losses + other_failures)[:10] + passed[:4]:
        pair = pairs[row["run"]]
        metrics = ("delivery", "truth", "regression", "calls", "tokens")
        changes = {k: [pair["baseline"][k], pair["candidate"][k]] for k in metrics
                   if pair["baseline"][k] != pair["candidate"][k]}
        samples.append(dict(describe(row), triggered=pair["triggered"], loss=pair["loss"], changes=changes))
    return dict(totals=result["totals"], triggered=result["triggered"], improved=result["improved"],
                losses=len(losses), samples=samples)
