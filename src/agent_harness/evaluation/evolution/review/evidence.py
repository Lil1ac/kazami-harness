"""固定审阅题、历史评分报告和角色模型。模型生成、开发、独立验收共用同一份冻结协议。"""

from agent_harness.issues.service import read_book
from agent_harness.review.strategy import BASELINE, digest
from agent_harness.work.tasks import TaskError
from ...budget import validate_billing_config
from ...engine import fingerprint
from ...library import get, put, require, rows, save_content
from ...review_routes import load_material
from ..evidence import family_key, marker
from ..state import active_stamp, current, project_fingerprint
from .clustering import profile, record
from .models import ReviewPlan


def review_engine(lab, config):
    """按 lab 中独立审阅角色和 config 预算生成无工具单次请求配置，返回公开摘要、配置及可选费率。"""
    cfg = lab.config
    if role := cfg.role_models.get("review"):
        cfg = cfg.model_copy(update=role.model_dump()).inherit_generation(cfg)
    cfg = cfg.model_copy(update={"limits": cfg.limits.model_copy(update={"max_http_attempts_per_turn": 1})})
    require(cfg.requested_model and cfg.provider, "请先在模型服务中配置审阅模型。")
    tariff = None
    if config.max_cost_cents or config.max_cost_credits:
        tariff = validate_billing_config(cfg, credits=bool(config.max_cost_credits))
    identity = dict(provider=cfg.provider, model=cfg.requested_model, config=fingerprint(cfg.model_dump(mode="json")),
                    protocol=fingerprint(["review-v1", digest(BASELINE)]),
                    pricing=fingerprint([tariff.unit, tariff.model, tariff.rates, tariff.reserve,
                                         sorted(tariff.response_ids or [])]) if tariff else None)
    return identity, cfg, tariff


def sample_case(manager, db, key):
    """从 db 查验样本 key 的版本、标注与 manager 的可见范围，返回样本和不可变题目。"""
    sample = get(db, "review_sample", key)
    case = get(db, "case", sample["case_id"])
    require(not case["archived"] and sample["revision"] == case["revision"] and sample["reviewed"],
            "样本已归档或版本发生变化。")
    if issue := case["draft"]["issue"]:
        manager.issue_book.visible(db, read_book(db, issue))
    return sample, case


def binding(sample, case):
    """把 sample 和 case 绑定到项目、独立题族、候选及标签摘要，不在方案中放入题面和标准答案。"""
    return dict(case=case["id"], revision=case["revision"], family=family_key(case), split=case["split"],
                sample=fingerprint(sample), patch=sample["patch"], candidate=case["artifacts"]["candidate"], origin=case["origin"],
                prompt=marker(case["draft"]["prompt"]), lineage=case["lineage"], project=case["project"],
                builtin="builtin" in case["artifacts"], title=case["title"], positive=bool(sample["defects"]))


def seals(row):
    """对 row 的同源特征分别取摘要，防止通过改名、换标注或另一份候选绕过留出隔离。"""
    return {fingerprint([row["project"], field, row[field]]) for field in
            ("family", "origin", "lineage", "candidate", "prompt", "patch")}


def check_splits(db, bindings, *, register=False):
    """在 db 校验 bindings 跨任务的同源样本，register 为真时把本次实际授权的开发来源登记为不可留出。"""
    dev = {k for r in bindings.values() if r["split"] == "dev" for k in seals(r)}
    test = {k for r in bindings.values() if r["split"] == "test" for k in seals(r)}
    require(not dev & test, "开发或复盘来源与留出题同源。")
    require(not any(get(db, "review_holdout", k, False) for k in dev | test), "留出材料已使用，请换用独立样本。")
    require(not any(get(db, "review_dev", k, False) for k in test), "留出材料已用于其他任务的开发。")
    if register:
        for token in dev:
            if not get(db, "review_dev", token, False):
                put(db, "review_dev", dict(id=token))


def reserve_test(db, item):
    """首次进入独立验收时，在 db 单事务登记 item 所有留出来源，恢复只能继续同一任务。"""
    plan = item["plan"]
    tokens = {token for key in plan["config"]["test_cases"] for token in seals(plan["bindings"][key])}
    for token in tokens:
        require(not get(db, "review_dev", token, False), "独立样本已被用于开发，请重新建组。")
        old = get(db, "review_holdout", token, False)
        require(not old or old["owner"] == item["id"], "独立样本已被其他审阅进化任务使用。")
        if not old:
            put(db, "review_holdout", dict(id=token, owner=item["id"]))


def reliable(report):
    """仅 report 有完整且可解释的根因结论时允许复盘，位置不重叠时不需要额外裁判请求。"""
    m = report["metrics"]
    return not (report["judge_error"] or m["pending_findings"] or m["pending_defects"])


def verify_sources(manager, db, plan):
    """在 db 核对 plan 中每份报告和样本，manager 失去来源权限、题目归档或标注变化均拒绝。"""
    for key, proof in plan["reports"].items():
        require(fingerprint(get(db, "review_report", key)) == proof, "历史审阅证据发生变化。")
    for key, expected in plan["bindings"].items():
        require(binding(*sample_case(manager, db, key)) == expected, "题目或标注已变化。")


def check_conditions(lab, plan):
    """重新核验 plan 的固定模型、插件和 lab 的本机材料读取权限，不执行检查脚本。"""
    require(review_engine(lab, ReviewPlan.model_validate(plan["config"]))[0] == plan["engine"]
            and lab.plan.snapshot()["services"] == plan["services"], "审阅模型、插件或计价配置已更改。")
    for row in plan["bindings"].values():
        case, _, changes = load_material(lab.manager, row["case"])
        require(case["revision"] == row["revision"] and fingerprint(changes) == row["patch"], "样本材料发生变化。")


def options(manager):
    """按 manager 可见范围列出可冻结的审阅样本和已判定的开发报告，不含源码与根因原文。"""
    selected, reports = {}, []
    with manager.lab.store.transaction() as db:
        used = {r["id"] for r in rows(db, "review_holdout")}
        dev = {r["id"] for r in rows(db, "review_dev")}
        blocked_test = used | dev
        for sample in rows(db, "review_sample"):
            try:
                bound = binding(*sample_case(manager, db, sample["id"]))
            except TaskError:
                continue
            conflicts = blocked_test if bound["split"] == "test" else used
            selected[sample["id"]] = dict(id=sample["id"], used=bool(seals(bound) & conflicts), **bound)
        for report in rows(db, "review_report"):
            entry = selected.get(report["sample_id"])
            if entry and not entry["used"] and entry["split"] == "dev" and reliable(report):
                reports.append(dict(id=report["id"], title=entry["title"], project=entry["project"],
                                    sample=entry["id"], updated=report["updated"], metrics=report["metrics"]))
        epochs = {r["id"]: r["epoch"] for r in rows(db, "review_strategy")}
        items = []
        for row in rows(db, "evolution"):
            plan = row["plan"]
            if plan["target"] != "review":
                continue
            if set(plan["bindings"]) <= selected.keys() or row["status"] == "active":
                items.append(dict(id=row["id"], project=plan["project"], status=row["status"], best=row["best"],
                                  updated=row["updated"], count=len(row["rounds"]), epoch=epochs.get(plan["project"], 0)))
    return dict(samples=list(selected.values()), reports=reports, items=items)


def prepare(manager, config: ReviewPlan):
    """为 manager 按 config 创建仅预览的审阅方案；同一候选的多个标注版本不能重复计题。"""
    from ..service import register_plan, detail

    lab = manager.lab
    params = config.model_dump(mode="json")
    reports, bindings, records = {}, {}, []
    with lab.store.transaction() as db:
        for key in params["reports"]:
            report = get(db, "review_report", key)
            sample, case = sample_case(manager, db, report["sample_id"])
            require(case["split"] == "dev" and reliable(report) and report["revision"] == case["revision"]
                    and report["case_id"] == case["id"], "复盘只接受已判定的开发集审阅报告。")
            reports[key] = fingerprint(report)
            bindings[sample["id"]] = binding(sample, case)
            records.append(record(report, family_key(case)))
        require(any(r["signals"] for r in records), "选择的报告没有可复盘的失败。")
        seen = set()
        for split in ("dev", "test"):
            for key in params[split + "_cases"]:
                sample, case = sample_case(manager, db, key)
                row = bindings[key] = binding(sample, case)
                require(row["split"] == split and not {row["candidate"], row["patch"]} & seen, "样本分区不符，或候选材料重复。")
                seen.update([row["candidate"], row["patch"]])
        projects = {(r["project"], r["builtin"]) for r in bindings.values()}
        require(len(projects) == 1, "审阅来源和题目须属于同一项目，不能混合演示题。")
        project, builtin = projects.pop()
        check_splits(db, bindings)
        state = current(db, project, "review")
        path = None if builtin else manager.issue_book.preset(project).path
        stamp = active_stamp(db, project, path, "review") if path else None
        require(stamp or not state["stack"], "项目目录变化，请先回滚原策略。")
        plan = dict(target="review", config=params, project=project, epoch=state["epoch"],
                    workspace=project_fingerprint(path) if path else None,
                    baseline=stamp["strategy"] if stamp else BASELINE.model_dump(), engine=review_engine(lab, config)[0],
                    bindings=bindings, reports=reports, services=lab.plan.snapshot()["services"],
                    analysis=profile(records), evidence=save_content(db, records))
    check_conditions(lab, plan)
    with lab.store.transaction() as db:
        verify_sources(manager, db, plan)
        item = register_plan(db, plan)
    return detail(manager, item["id"])


def display(manager, db, item, epoch):
    """按 manager 的可见权限返回 db 中 item 的进度与判据，epoch 改变后旧实验不能启用。"""
    from ..state import pending_activation, usage
    from .experiment import schedule

    plan = item["plan"]
    try:
        verify_sources(manager, db, plan)
    except TaskError:
        # 原材料被移除后仍可回滚已生效的版本，不能从历史记录恢复受限内容。
        return dict(target="review", id=item["id"], status=item["status"], version=item["version"], digest=item["digest"],
                    project=plan["project"], current_epoch=epoch, eligible=False, hidden=True, plan=None, rounds=[])
    ref = (item["final"] or {}) if item["stage"] == "test" else (item["rounds"][-1] if item["rounds"] else {})
    progress = None
    if item["stage"] in {"dev", "test"}:
        progress = dict(done=len(ref.get("trials", [])), judging=bool(ref.get("partial")),
                        total=len(schedule(item, item["stage"], ref.get("number", item["best"]))))
    spent = usage(db, item)
    ready = pending_activation(item, epoch) and not spent["pending"]
    # 不把未完成的留出意见、内容地址和逐笔预留随轮询下发；所有费用仍按真实账本计算。
    public = {k: v for k, v in item.items() if k not in {"ledger", "draft", "recent", "rounds", "final"}}
    spent["reviewed"] = sum(r["purpose"] == "review" for r in item["ledger"])
    spent["judged"] = sum(r["purpose"] == "judge" for r in item["ledger"])

    def summary(row):
        """仅为完整的 row 展示配对结果；部分产物继续保留在后台供恢复。"""
        return {k: v for k, v in row.items() if k not in {"trials", "partial", "request"}}

    return dict(public, target="review", project=plan["project"], current_epoch=epoch, progress=progress, usage=spent,
                eligible=bool(ready), rounds=[summary(row) for row in item["rounds"]],
                final=summary(item["final"]) if item["final"] else None)


def adoption(manager, db, item, offset, limit):
    """从 db 中 manager 可见的工单汇总 item 的实际审阅回执，按 offset 返回至多 limit 条，排除留出题。"""
    import json
    from ..evidence import holdout_issues

    plan = item["plan"]
    verify_sources(manager, db, plan)
    require(item["active_digest"], "尚未启用此策略。")
    excluded = holdout_issues(db)
    results = []
    for row in db.execute("SELECT body FROM issues WHERE json_extract(body,'$.project_id')=?", (plan["project"],)):
        issue = json.loads(row[0])
        if issue["id"] in excluded:
            continue
        try:
            manager.issue_book.visible(db, issue)
        except TaskError:
            continue
        for review in issue["reviews"]:
            stamp = review.get("strategy")
            if not stamp or stamp["evolution"] != item["id"] or stamp["digest"] != item["active_digest"]:
                continue
            threads = [t for t in issue["threads"] if t.get("review_id") == review["review_id"]]
            results.append(dict(issue=issue["id"], run=review["run_id"], at=review["at"], epoch=stamp["epoch"],
                                model=review["model"], usage=review["usage"], elapsed_ms=review["elapsed_ms"],
                                findings=sum(f["source"] == "模型" for f in review["findings"]),
                                resolved=sum(t["state"] == "resolved" for t in threads),
                                dismissed=sum(t["state"] == "dismissed" for t in threads)))
    # 以请求时间倒序分页，便于核查刚签发的审阅。
    results.sort(key=lambda r: r["at"], reverse=True)
    return dict(items=results[offset:offset + limit], offset=offset, more=len(results) > offset + limit)


def trial_detail(manager, key, slot):
    """按 manager 可见范围读取 key 内 slot 对应的原始配对结果，拒绝跨任务访问和未完成的留出配对。"""
    from ...library import content
    with manager.lab.store.transaction() as db:
        item = get(db, "evolution", key)
        require(item["plan"]["target"] == "review", "只允许读取审阅任务。")
        verify_sources(manager, db, item["plan"])
        for ref in [*item["rounds"], item["final"]]:
            if ref and ref.get("result_digest"):
                for trial in ref["trials"]:
                    if trial["slot"] == str(slot):
                        return content(db, trial["artifact"])
    raise TaskError("review_trial", "此任务没有该试次的完整结果。")
