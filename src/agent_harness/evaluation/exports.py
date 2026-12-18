"""基于白名单的导出，避免把源码、题面、执行日志、路径及自由文本带进可分享文件。"""

import csv
import io
import json

METRICS = {"search": "文件 Recall@3", "validation": "判定正确率", "agent": "独立解决率"}  # 各模式主指标。
FIELDS = (
    "case_id",
    "strategy",
    "repeat",
    "valid",
    "ms",
    "tool_ms",
    "policy_ms",
    "grading_ms",
    "calls",
    "tokens",
    "cost",
    "hit1",
    "recall",
    "precision",
    "line_recall",
    "line_iou",
    "symbol_precision",
    "symbol_recall",
    "truncated",
    "patch",
    "target",
    "regression",
    "coverage",
    "allowed",
    "truth",
    "changed_check",
    "correct",
    "delivery",
    "patch_sha256",
    "detail",
)  # CSV 和 JSON 的逐试次字段。


def safe_report(batch):
    """从 batch 选取可分享数据，移除模型标识、任意标题及内部失败正文。"""
    cfg = batch["protocol"]
    groups = [{k: v for k, v in g.items() if k != "model"} for g in cfg["groups"]]
    trials = [{k: r.get(k) for k in FIELDS} for r in batch["trials"]]
    return dict(
        digest=batch["digest"],
        environment=batch["environment"],
        status=batch["status"],
        mode=cfg["mode"],
        split=cfg["split"],
        repeats=cfg["repeats"],
        seed=cfg["seed"],
        limits={
            key: cfg[key]
            for key in (
                "max_seconds",
                "max_model_calls",
                "max_known_tokens",
                "max_cost_cents",
                "max_cost_credits",
            )
        },
        cost_unit=next((r["unit"] for r in batch["ledger"] if r.get("unit")), None),
        unaccounted=sum(r["status"] in {"reserved", "unknown"} for r in batch["ledger"]),
        composition={k: dict(plugins=v["plugins"], config=v["config"]) for k, v in batch["plans"].items()},
        policies=groups,
        versions={
            k: dict(revision=v["revision"], certificate=v["certificate"]) for k, v in batch["bindings"].items()
        },
        groups=batch["summary"]["groups"],
        pairs=batch["summary"]["pairs"],
        trials=trials,
    )


def export(batch, fmt):
    """按 fmt 将 batch 转为 JSON、CSV 或 Markdown。缺失结果保留为空。"""
    data = safe_report(batch)
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    if fmt == "csv":
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        for trial in data["trials"]:
            writer.writerow(
                {
                    k: ("'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v)
                    for k, v in trial.items()
                }
            )
        return "\ufeff" + stream.getvalue()
    metric = METRICS[data["mode"]]
    primary = data["pairs"][0]["metric"]
    lines = [
        f"# 工单回放 · {metric}",
        "",
        f"分区 {data['split']} · {len(data['versions'])} 个题族 · 每组每题 {data['repeats']} 次 · 种子 {data['seed']}",
        "",
        f"协议 {data['digest']}  ",
        f"环境 {data['environment']}  ",
        f"状态 {data['status']}",
        "",
        f"|组别|有效 / 计划|{metric}|误放|误拒|P50 / P95 毫秒|模型请求|",
        "|---|---|---|---|---|---|---|",
    ]
    for g in data["groups"]:
        score = "—" if g[primary] is None else f"{g[primary]:.1%}"
        errors = f"{g['missed']}|{g['rejected']}" if data["mode"] != "search" else "—|—"
        lines.append(
            f"|{g['id']}|{g['valid']} / {g['planned']}|{score}|{errors}|{g['p50']} / {g['p95']}|{g['calls']}|"
        )
    if data["mode"] == "agent":
        lines += ["", "独立解决要求隐藏目标与回归同时通过。完整交付还要求正常结束并获放行。比率按有效试次计算。",
                  "", "|组别|已解决 / 计划|完整交付 / 计划|候选更改检查|不可评分|未出结果|", "|---|---|---|---|---|---|"]
        for g in data["groups"]:
            lines.append(f"|{g['id']}|{g['solved']}/{g['planned']}|{g['delivered']}/{g['planned']}|"
                         f"{g['changed_checks']}|{g['invalid']}|{g['pending']}|")
    for pair in data["pairs"]:
        wins = list(pair["outcomes"].values())
        lines += [
            "",
            f"{pair['b']} 相对 {pair['a']}，{wins.count('win')} 胜、{wins.count('tie')} 平、"
            f"{wins.count('loss')} 负。完整配对 {pair['valid']}/{pair['planned']}，"
            f"差值 {pair['delta']}，题级重采样 95% 区间 {pair['ci'] or '不报告'}。",
        ]
    lines += ["", "仅统计完整配对，重复运行先在题内取平均。小样本区间仅供描述。"]
    if data["mode"] == "search":
        lines += ["查询使用已知标识符，仅衡量定位，不能推断自然语言理解或修复能力。"]
    if data["mode"] == "validation":
        lines += ["每组检查同一候选，按独立行为检查与回归结果判定。策略耗时不含事后评分。"]
    if any(v["builtin"] for v in batch["bindings"].values()):
        lines += ["内置样本属于受控实验，不代表独立线上工单、模型效果或人工效率。"]
    return "\n".join(lines) + "\n"
