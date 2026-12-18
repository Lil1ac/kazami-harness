"""C 定版后对照固定基线 A 汇总同题留出试次，不向提议模型提供留出结果。"""

from collections import Counter
from math import comb
from random import Random

from agent_harness.evaluation.evolution.comparison import comparison
from agent_harness.evaluation.evolution.evidence import profile

DRAWS = 10000  # 协议固定的按题重采样次数，不按模型调用或工具记录采样。


def paired_service(entry: dict) -> str | None:
    """为有正式报告原件的 entry 核对固定入口、回执与计数，返回服务名；纯合成记录返回 None。"""
    if "recovery_sha256" in entry:
        import recover_trial

        return recover_trial.verify(entry)
    row = entry["trial"]
    if not ({"report", "report_sha256"} & entry.keys() or {"service", "response_models"} & row.keys()):
        return None
    # 不能只信 trial 上的服务名。只有本研究目录中已签发的 Django 试次能进入服务口径。
    import worker

    slot, key = entry["slot"], entry["slot"]["case_id"]
    phase = entry.get("phase")
    if (phase not in {"dev", "test"} or not worker.r.KEY.fullmatch(key)
            or row.get("service") != worker.prep.MODEL or not entry.get("report") or not entry.get("report_sha256")):
        raise ValueError("试次缺少真实服务的归属证据")
    path = worker.prep.report_folder(entry["report"]) / "report.json"
    if not path.is_file() or worker.r.digest(path) != entry["report_sha256"]:
        raise ValueError("试次报告原件缺失或已变化")
    report = worker.r.read(path)
    if report["id"] != entry["report"] or report["experiment"]["split"] != phase:
        raise ValueError("试次报告与阶段不符")
    raw = worker.service_trial(report, slot)
    checked = worker.receipts(raw, entry["ledger"])
    counts = row.get("response_models")
    if (not isinstance(counts, dict) or any(type(n) is not int or n < 1 for n in counts.values())
            or any(row.get(k) != value for k, value in checked.items())):
        raise ValueError("固定服务的试次与原始模型回执不一致")
    return checked["service"]


def paired(entries, first, second):
    """将同题 entries 中 first 与 second 的实际执行回执映射为产品配对，缺失、重复或不可比时拒绝。"""
    if (first, second) not in {("baseline", "candidate"), ("A", "C")}:
        raise ValueError("仅允许开发父策略与候选，或留出 A 与 C 配对")
    names = {first: "baseline", second: "candidate"}
    rows, schedule, ledger = [], [], []
    services = set()
    for entry in entries:
        if "disqualified" in entry:
            raise ValueError("被淘汰的开发试次不得配对计分")
        slot = entry["slot"]
        if slot["strategy"] not in names:
            raise ValueError("存在计划之外的实验组")
        row = entry["trial"]
        if any(row[k] != slot[k] for k in ("run_id", "case_id", "strategy", "repeat")):
            raise ValueError("试次归属与签发计划不符")
        service = paired_service(entry)
        services.add(service)
        if len(services) > 1:
            raise ValueError("服务口径与原始回执口径不能混合配对")
        arm = names[slot["strategy"]]
        schedule.append(dict(slot, strategy=arm))
        rows.append(dict(row, strategy=arm))
        for charge in entry["ledger"]:
            if charge["arm"] != slot["strategy"] or charge["slot"] != slot["run_id"]:
                raise ValueError("回执归属与试次不符")
            # 仅比较器的临时副本使用服务入口，持久化回执和试次原名分布始终保留。
            projected = dict(charge, arm=arm)
            if service is not None:
                projected["model"] = service
            ledger.append(projected)
    result = comparison(dict(status="completed", schedule=schedule, trials=rows, ledger=ledger))
    if not result["pairs"]:
        raise ValueError(" ".join(result["reasons"]))
    return result


def contrast(cases):
    """用 cases 各题的 C 减 A 交付差计算百分点、配对 Bootstrap 区间及精确双侧 McNemar。"""
    changes = [int(row["C"]) - int(row["A"]) for row in cases]
    wins, losses = changes.count(1), changes.count(-1)
    n, discordant = len(changes), wins + losses
    if not n:
        raise ValueError("缺少可比较的留出题")
    tail = sum(comb(discordant, k) for k in range(min(wins, losses) + 1))
    rng = Random(20261215)
    samples = sorted(100 * sum(rng.choices(changes, k=n)) / n for _ in range(DRAWS))
    return dict(name="C-A", wins=wins, losses=losses, delta=100 * (wins - losses) / n,
                low=samples[DRAWS // 40], high=samples[-1 - DRAWS // 40],
                p=min(1.0, 2 * tail / (2 ** discordant)))


def costs(ledger):
    """按已结算 ledger 汇总调用与用量。无计价或没有样本时金额保持空值。"""
    if any(row["status"] not in {"settled", "not_sent"} for row in ledger):
        raise ValueError("不能汇总有未决回执的实验")
    rows = [r for r in ledger if r["status"] == "settled"]
    units = {r["unit"] for r in rows}
    if len(units) > 1 or not units <= {None, "microcredits"}:
        raise ValueError("研究费用口径不一致")
    return dict(calls=len(rows), tokens=sum(r["tokens"] for r in rows),
                cost=sum(r["charge"] for r in rows) if "microcredits" in units else None)


def distribution(records):
    """仅对一批开发 records 统计同名模式，未归组样本单列，不在留出集重新学习。"""
    analysis = profile(records)
    counts = Counter()
    for cluster in analysis["clusters"]:
        counts[cluster["label"]] += cluster["count"]
    if analysis["unassigned"]:
        counts["未归组"] = analysis["unassigned"]
    return counts


def summarize(entries, tasks, signatures, initial, last):
    """核对 entries 在 tasks 上 A、C 的完整配对。signatures 为定版摘要，initial 和 last 是开发轨迹。"""
    test = [e for e in entries if e["phase"] == "test"]
    grid = {(e["slot"]["case_id"], e["slot"]["strategy"]): e["trial"] for e in test}
    if len(grid) != len(test) or len(grid) != 2 * len(tasks) or set(grid) != {(task, arm) for task in tasks for arm in "AC"}:
        raise ValueError("留出试次缺失或重复")
    if (set(signatures) != {"A", "C"} or signatures["A"] is not None or not signatures["C"]
            or any(e["arm"] != e["slot"]["strategy"] for e in test)
            or any(e["arm"] != {"baseline": "A", "generate": "C", "dev": "C"}.get(e["phase"])
                   for e in entries if e["phase"] != "test")):
        raise ValueError("实验组或定版策略与研究计划不符")
    result = paired(test, "A", "C")
    cases = [dict(id=key, A=grid[key, "A"]["delivery"], C=grid[key, "C"]["delivery"]) for key in tasks]
    groups = []
    for arm in "AC":
        trials = [grid[key, arm] for key in tasks]
        metrics = costs([r for e in test if e["arm"] == arm for r in e["ledger"]])
        dev = costs([r for e in entries if e["phase"] != "test" and e["arm"] == arm for r in e["ledger"]])
        if signatures[arm] is None and any(t["guidance_applied"] for t in trials):
            raise ValueError("无附加策略的组不能出现策略触发")
        reasons = list(result["reasons"]) if arm == "C" else []
        groups.append(dict(
            id=arm, n=len(tasks), delivered=sum(t["delivery"] for t in trials),
            correct=sum(t["truth"] for t in trials),
            undelivered=sum(t["truth"] and not t["delivery"] for t in trials),
            triggered=sum(t["guidance_applied"] for t in trials), seconds=sum(t["elapsed"] for t in trials),
            losses=sum(pair["loss"] for pair in result["pairs"]) if arm == "C" else 0,
            eligible=arm == "C" and not reasons and result["eligible"], reasons=reasons,
            policy=signatures[arm], **metrics, **{"development_" + k: v for k, v in dev.items()},
        ))
    before, after = distribution(initial), distribution(last)
    recovered = [e for e in test if "recovery_sha256" in e]
    if recovered and (len(recovered) != 1 or recovered[0]["arm"] != "A"
                      or recovered[0]["slot"]["case_id"] != tasks[0] or cases[0]["A"]):
        raise ValueError("中断恢复仅适用于未完成交付的首题 A")
    return dict(groups=groups, cases=cases, recovered_first_a=bool(recovered),
                contrasts=[contrast(cases)],
                patterns=[dict(label=k, before=before[k], after=after[k]) for k in sorted(before.keys() | after.keys())])
