"""事务内核对项目版本、批次归属、总消耗和启用证据，避免恢复或人工操作串到另一代。"""

from agent_harness.guidance import Strategy, digest
from agent_harness.work.tasks import TaskError
from ..engine import fingerprint
from ..library import get, require
from .comparison import comparison
from .evidence import check_source
from .feedback import source_proof


def registry(target):
    """按 target 选择项目版本栈，保持修复和审阅各自的回滚代次。"""
    return {"repair": "project_strategy", "review": "review_strategy"}[target]


def policy_digest(target, data):
    """按 target 校验 data，返回该类型的有效策略指纹。"""
    if target == "review":
        from agent_harness.review.strategy import ReviewStrategy, digest as review_digest
        return review_digest(ReviewStrategy.model_validate(data))
    return digest(Strategy.model_validate(data))


def current(db, project: str, target="repair") -> dict:
    """在事务 db 读取 project 的 target（默认修复）启用代次和可回退栈；首次使用从原始配置开始。"""
    return get(db, registry(target), project, required=False) or dict(id=project, epoch=0, stack=[])


def project_fingerprint(path) -> str:
    """将已登记项目 path 的绝对路径和文件系统身份绑定，替换同名目录不能继承历史策略。"""
    try:
        stat = path.stat()
    except OSError:
        raise TaskError("workspace_changed", "策略对应的项目不可访问。") from None
    return fingerprint([str(path), stat.st_dev, stat.st_ino])


def winner(item, target="repair"):
    """按 target 的指纹规则核对 item 并返回胜出策略，无保留代时返回原始基线。独立修复实验默认使用修复规则。"""
    if not item["best"]:
        return item["plan"]["baseline"]
    best = item["rounds"][item["best"] - 1]
    require(best["status"] == "kept" and best["digest"] == policy_digest(target, best["proposal"]["strategy"]),
            "入选策略与已验证的内容不同。")
    return best["proposal"]["strategy"]


def active_stamp(db, project: str, path, target="repair") -> dict | None:
    """在事务 db 按 project 和工作区 path 固定 target 策略（默认修复），项目未启用或目录已替换时返回 None。"""
    state = current(db, project, target)
    if not state["stack"]:
        return None
    item = get(db, "evolution", state["stack"][-1])
    require(item["status"] == "active" and item["plan"]["project"] == project
            and item["plan"]["target"] == target, "项目策略状态冲突。")
    if item["plan"]["workspace"] != project_fingerprint(path):
        return None
    policy = winner(item, target)
    require(item["active_digest"] == policy_digest(target, policy), "启用内容与签发记录不同。")
    return dict(strategy=policy, digest=item["active_digest"], evolution=item["id"], epoch=state["epoch"])


def verify(manager, db, item):
    """核验 item 的授权、来源可见性和基线代次，冲突时在 db 事务中拒绝继续或启用。"""
    plan = item["plan"]
    require(item["digest"] == fingerprint(plan), "进化方案已变化，请重新创建。")
    if plan["target"] == "review":
        from .review.evidence import verify_sources
        verify_sources(manager, db, plan)
    else:
        check_source(manager, db, plan["config"]["source"], for_evaluation=True)
        require(source_proof(db, plan["config"]["source"]) == plan.get("source_state"),
                "复盘来源的运行、验收或审阅结论发生变化，请重新生成方案。")
    state = current(db, plan["project"], plan["target"])
    require(state["epoch"] == plan["epoch"], "项目基线已更新，请重新发起进化。")
    if plan["workspace"] is not None:
        path = manager.issue_book.preset(plan["project"]).path
        require(plan["workspace"] == project_fingerprint(path), "项目目录已变化，请重新评估。")


def linked(db, item, ref):
    """在 db 核验 item 指向的配对引用 ref 与冻结协议、完整结果指纹，返回对应批次。"""
    batch = get(db, "batch", ref["batch_id"])
    fixed = {k: batch[k] for k in ("protocol", "environment", "bindings", "plans", "services", "schedule")}
    require(batch["evolution_id"] == item["id"] and batch["digest"] == ref["batch_digest"] == fingerprint(fixed),
            "实验协议或策略归属发生变化。")
    if ref.get("result_digest"):
        require(ref["result_digest"] == result_digest(batch), "实验回执已变化，不能使用旧结论。")
    return batch


def result_digest(batch):
    """绑定 batch 的评分、回执、最终状态与时间，防止实验完成后覆盖结论。"""
    return fingerprint([batch[k] for k in ("digest", "status", "trials", "ledger", "seconds", "prior")])


def pairs(item):
    """返回 item 已建立的全部配对引用，开发在前，独立验收最后。"""
    return [r for r in [*item["rounds"], item["final"]] if r and r.get("batch_id")]


def usage(db, item):
    """从 db 汇总 item 的生成和试次账本。返回已知用量、待结算数和可选费用，未知金额不补零。"""
    records = list(item["ledger"])
    seconds = item["seconds"]
    for ref in pairs(item):
        batch = linked(db, item, ref)
        seconds += batch["seconds"]
        records.extend(batch["ledger"])
    settled = [r for r in records if r["status"] == "settled"]
    units = {r["unit"] for r in settled}
    require(len(units) <= 1, "总账费用单位发生变化。")
    unit = next(iter(units), None)
    return dict(calls=len(records), generated=sum(r["arm"] == "generator" for r in item["ledger"]), seconds=seconds,
                pending=sum(r["status"] in {"reserved", "unknown"} for r in records),
                tokens=sum(r["tokens"] for r in settled), unit=unit,
                cost=sum(r["charge"] for r in settled) if unit else None)


def prior(db, item):
    """把 db 中 item 已完成的用量转为下一阶段的扣减基数；存在未知请求时禁止继续。"""
    spent = usage(db, item)
    require(not spent["pending"], "存在未结算请求，禁止重发。")
    return dict(calls=spent["calls"], seconds=spent["seconds"], tokens=spent["tokens"], charge=spent["cost"] or 0)


def pending_activation(item, epoch: int) -> bool:
    """根据 item 的独立验收结论和项目当前代次 epoch 判断是否待确认，启用时仍需重验回执。"""
    plan = item["plan"]
    return bool(item["status"] == "completed" and plan["workspace"] is not None
                and plan["epoch"] == epoch and item["best"] and item["final"]
                and item["final"]["status"] == "accepted")


def verdict(db, item):
    """对 item 最终候选与原始基线在 db 中的留出结果重新计分，没有最终实验时返回 None。"""
    final, plan = item["final"], item["plan"]
    if not final:
        return None
    if plan["target"] == "review":
        from .review.experiment import audit
        return audit(db, item)
    batch = linked(db, item, final)
    protocol = batch["protocol"]
    require(protocol["split"] == "test" and batch["environment"] == plan["environment"]
            and batch["bindings"] == plan["bindings"]["test"] and final["parent"] == item["best"]
            and [g["guidance"] for g in protocol["groups"]] == [plan["baseline"], winner(item)],
            "独立验收的题目、基线或最终候选不匹配。")
    return comparison(batch)
