"""冻结工单、候选和参考修复的审阅实验。审阅与根因判断分别创建无工具、无共享历史的请求。"""

import asyncio
from uuid import UUID

from pydantic import ValidationError

from agent_harness.issues.materials import redact
from agent_harness.review.analysis import ask
from agent_harness.review.strategy import BASELINE, ReviewStrategy, compile_review, project_stamp
from agent_harness.work.tasks import TaskError, encode

from .datasets import diff
from .engine import fingerprint
from .library import get, put, require, rows
from .review_scoring import Findings, Gold, Judgments, ScoreRequest, overlaps, score


def load_material(manager, key):
    """向 manager 重新核对 key 的题目权限及版本，返回元数据、受保护快照和脱敏候选差异。"""
    case, bundle = manager.lab.load(str(key))
    require(case["mode"] == "validation", "仅有固定候选的行为题可评审。")
    changes = diff(bundle["source"], bundle["candidate"])
    require(changes, "候选没有代码差异，请选用包含实际修改的题目。")
    require(len(encode(changes).encode()) <= 320000, "候选过大，请拆分为更小的审阅任务。")
    return case, bundle, [dict(file=c["file"], diff=redact(c["diff"])) for c in changes]


def file_info(bundle, changes):
    """从 bundle 给出 changes 中各文件在两侧的实际行数，新增或删除侧没有可标注行。"""
    return [
        dict(path=change["file"],
             before=len(bundle["source"].get(change["file"], "").splitlines()),
             after=len(bundle["candidate"].get(change["file"], "").splitlines()))
        for change in changes
    ]


def valid_position(row, available):
    """依据 available 中各文件两侧行数，核对 row 的闭区间；起点和跨度已由 Span 校验。"""
    return row["end"] <= available.get(row["path"], {}).get(row["side"], 0)


def verify_labels(labels, files):
    """核对 labels 是否属于 files 的有效行范围，拒绝重复标签，允许显式确认的无缺陷样本。"""
    available = {item["path"]: item for item in files}
    require(len(set(map(encode, labels))) == len(labels), "同一根因不能重复登记。")
    for label in labels:
        require(valid_position(label, available), "标注必须落在候选变更文件的对应版本内。")


def blind_request(case, changes, strategy):
    """只将 case 的脱敏题面和 changes 交给审阅者，返回 strategy 对应的指令、事实白名单。"""
    instruction = (compile_review(strategy) +
        '返回 {"findings":[{"path":"文件相对路径","side":"before或after","start":1,"end":1,"text":"根因与影响"}]}。'
        '行号以对应侧原文件为准，单条至多 80 行，共至多 30 条。没有问题时返回空数组。')
    return instruction, {"problem": redact(case["draft"]["prompt"]), "diff": changes}


async def review(manager, case, changes, strategy=BASELINE):
    """用 manager 的审阅角色按 strategy 检查 case 与 changes，返回结构化意见和独立回执。"""
    response = await ask(manager, manager.run_config, *blind_request(case, changes, strategy))
    try:
        parsed = Findings.model_validate(response.pop("data"))
    except ValidationError:
        raise TaskError("review_invalid", "审阅模型没有返回有效的意见列表，未记作零意见。") from None
    return parsed.model_dump()["findings"], response


def judge_request(labels, findings, bundle):
    """按 labels 与 findings 构造重叠对，仅从 bundle 读取局部片段，返回关系、固定指令和事实。"""
    edges = overlaps(labels, findings)
    if not edges or len(edges) > 64:
        return edges, "", {}
    pairs = []
    for index, (i, j) in enumerate(edges):
        label = labels[j]
        side = "source" if label["side"] == "before" else "candidate"
        lines = bundle[side][label["path"]].splitlines()
        excerpt = "\n".join(lines[max(0, label["start"] - 3):label["end"] + 2])[:1600]
        pairs.append(dict(pair=index, location=[label["path"], label["side"], label["start"], label["end"]],
                          defect=redact(label["text"]), finding=redact(findings[i]["text"]), excerpt=redact(excerpt)))
    instruction = (
        '你是独立根因复核者。逐对比较意见与人工标注描述的触发条件、机制和后果。'
        '位置重叠、词语相似不足以认定同一根因。相同为 same，明确不同为 different，证据不足为 unknown。'
        '按给定编号各答一次，格式 {"verdicts":[{"pair":0,"verdict":"same","reason":"判断依据"}]}。'
    )
    return edges, instruction, {"pairs": pairs}


def decisions_for(edges, data):
    """解析一次 Judge 的 data，要求 edges 的每对关系恰好判定一次，缺项或重复时抛出 ValueError。"""
    results = Judgments.model_validate(data).verdicts
    if sorted(v.pair for v in results) != list(range(len(edges))) or any(not v.reason.strip() for v in results):
        raise ValueError
    return [dict(finding=edges[v.pair][0], defect=edges[v.pair][1],
                 verdict=v.verdict, reason=redact(v.reason)) for v in results]


async def adjudicate(manager, labels, findings, bundle):
    """用 manager 独立复核 labels 与 findings 的重叠关系，只提供 bundle 的局部片段并保留异常回执。"""
    edges, instruction, facts = judge_request(labels, findings, bundle)
    if not edges:
        return [], None, None
    if len(edges) > 64:
        return [], None, "待判定关系超过 64 对，请拆分样本后复核。"
    response = None
    try:
        response = await ask(manager, manager.run_config, instruction, facts)
        return decisions_for(edges, response.pop("data")), response, None
    except (TaskError, ValueError):
        return [], response, "独立复核未返回完整且唯一的配对结论，相关项保留待核对。"


async def evaluate(manager, key, body: ScoreRequest):
    """为样本 key 按 body 创建可回读的报告；manager 的事务只用于短时登记，调用模型期间不占锁。"""
    store = manager.lab.store
    require(body.confirmed or (body.findings is not None and not body.judge), "请确认独立模型调用与费用。")
    digest = fingerprint([str(key), body.model_dump(mode="json")])
    token = str(body.request_id)
    with store.transaction() as db:
        sample = get(db, "review_sample", key)
    case, bundle, changes = await asyncio.to_thread(load_material, manager, sample["case_id"])
    require(case["revision"] == sample["revision"], "题目版本已变化。")
    with store.transaction() as db:
        old = get(db, "review_request", token, required=False)
        if old:
            require(old["digest"] == digest, "请求编号已用于其他审阅参数。")
            require(old["state"] == "done", "该请求尚未完成或已中断，请核对后再发起新评测。")
            return get(db, "review_report", token)
        put(db, "review_request", dict(id=token, state="running", digest=digest))
    try:
        stamp = None
        if body.findings is None:
            stamp = project_stamp(manager, case["project"], baseline=body.policy == "baseline")
            findings, reviewer = await review(manager, case, changes, ReviewStrategy.model_validate(stamp["strategy"]))
        else:
            findings, reviewer = [item.model_dump() for item in body.findings], None
        # 位置错误依旧是审阅者给出的意见，必须计入误报，不能整条舍弃。
        available = {item["path"]: item for item in file_info(bundle, changes)}
        findings = [dict(row, valid_position=valid_position(row, available)) for row in findings]
        labels = sample["defects"]
        decisions, judge, error = [], None, None
        if body.judge:
            decisions, judge, error = await adjudicate(manager, labels, findings, bundle)
        grades = {(r["finding"], r["defect"]): r["verdict"] for r in decisions}
        result = score(labels, findings, grades)
        with store.transaction() as db:
            from .evolution.review.clustering import signals
            saved = put(db, "review_report", dict(
                signals=signals(dict(**result, decisions=decisions)),
                id=token, sample_id=sample["id"], case_id=case["id"], title=case["title"],
                revision=case["revision"], project=case["project"], split=case["split"], issue=case["draft"]["issue"],
                base=bundle["base"], reference=case["draft"]["reference"], run=case["draft"]["run"],
                candidate=case["draft"]["candidate"], candidate_hash=case["artifacts"]["candidate"],
                reference_hash=case["artifacts"]["reference"], reviewer=reviewer, judge=judge,
                strategy=stamp, judge_requested=body.judge, judge_error=error, decisions=decisions, **result))
            put(db, "review_request", dict(id=token, state="done", digest=digest))
            return saved
    except (Exception, asyncio.CancelledError):
        with store.transaction() as db:
            put(db, "review_request", dict(id=token, state="failed", digest=digest))
        raise


def read_report(manager, key: UUID) -> dict:
    """为网页和桌面读取 key 的同一份原始报告，manager 每次都检查题目和关联材料的访问条件。"""
    with manager.lab.store.transaction() as db:
        result = get(db, "review_report", key)
    manager.lab.load(result["case_id"])
    return result


def install(app, manager):
    """为 app 注册 manager 的审阅评测路由；样本与报告分别按版本保留，绝不改变补丁批准状态。"""
    store = manager.lab.store

    @app.get("/api/lab/review-cases/{key}")
    def material(key: UUID):
        """返回题目 key 的候选侧和参考侧差异供人工标注，不返回独立脚本。"""
        case, bundle, changes = load_material(manager, key)
        reference = diff(bundle["candidate"], bundle["reference"])
        require(len(encode(reference).encode()) <= 320000, "参考差异过大，请先拆分任务。")
        return dict(title=case["title"], revision=case["revision"], prompt=redact(case["draft"]["prompt"]),
                    files=file_info(bundle, changes), diff=changes,
                    reference=[dict(file=c["file"], diff=redact(c["diff"])) for c in reference])

    @app.get("/api/lab/review-samples")
    def index():
        """列出已确认的样本与结果摘要，不在目录中泄漏根因标注或代码。"""
        with store.transaction() as db:
            return dict(
                samples=[dict(id=s["id"], case_id=s["case_id"], title=s["title"], count=len(s["defects"]),
                              updated=s["updated"]) for s in rows(db, "review_sample")],
                reports=[{k: r[k] for k in ("id", "sample_id", "title", "metrics", "updated")}
                         for r in rows(db, "review_report")],
            )

    @app.post("/api/lab/review-samples")
    def freeze(body: Gold):
        """把 body 中完整标注绑定到当前不可变题目，重复保存相同标签返回同一份样本。"""
        case, bundle, changes = load_material(manager, body.case_id)
        require(body.reviewed and not case["archived"] and case["revision"] == body.revision,
                "请打开当前题目并确认标注已完整核对。")
        data = body.model_dump(mode="json")
        verify_labels(data["defects"], file_info(bundle, changes))
        data["patch"] = fingerprint(changes)  # 独立于其他文件和题目名称，按审阅者实际可见的差异隔离来源。
        key = str(UUID(fingerprint(data)[:32]))
        with store.transaction() as db:
            require(not get(db, "case", body.case_id)["archived"], "题目已归档。")
            return get(db, "review_sample", key, required=False) or put(
                db, "review_sample", dict(id=key, title=case["title"], **data))

    @app.post("/api/lab/review-samples/{key}/score")
    async def grade(key: UUID, body: ScoreRequest):
        """对已确认的样本 key 进行一次 body 指定的审阅与复核，返回保存的报告。"""
        return await evaluate(manager, key, body)

    @app.get("/api/lab/review-reports/{key}")
    def report(key: UUID):
        """按 key 读回原始意见、配对和根因判断，保留当时版本，不再次调用任何模型。"""
        return read_report(manager, key)
