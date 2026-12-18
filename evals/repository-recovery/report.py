"""读取冻结题单、首次试次和官方评分，输出逐题及共同有效样本的对照结果。"""

import hashlib
import json
import os
from pathlib import Path

from run import ARMS, DATA, PLAN, ROOT, RUNS, WITHHELD, read


OUT = ROOT / "output/repository-recovery-20261119/正式对照"  # 正式成绩与离线夹具隔离。
NAMES = {"baseline": "旧版混合", "candidate": "新版混合", "mini": "mini-SWE-agent"}  # 表头与配对方向。
INFRA = {"tool_internal_error", "mini_adapter_error", "internal_error", "cleanup_unconfirmed",
         "process_cleanup_failed", "repository_environment_error", "budget_checkpoint_error"}  # 旧新一致的有效性口径。


def link(name: str, target: Path) -> str:
    """从报告位置链接 target 原件，name 为界面中的简短名称。"""
    return f"[{name}]({Path(os.path.relpath(target, OUT)).as_posix()})"


def collect(case: str, arm: str) -> dict:
    """读取 case、arm 的正式首次回执；未运行或缺证保留原因，绝不填成解题失败。"""
    folder = DATA / "slots" / case
    slot = folder / arm
    path = slot / "result.json"
    if not path.exists():
        checks = [read(p) for p in sorted(folder.glob("check-*.json"))]
        reason = WITHHELD.get(case) or next((c.get("reason") for c in checks if c["state"] != "preflight_passed"), None)
        return {"status": "已启动待核对" if (slot / "started.json").exists() else "未运行", "reason": reason}
    result = read(path)
    report_dir = RUNS / ".evaluations" / result["id"]
    report = read(report_dir / "report.json")
    if result.get("host_interruption"):
        marker = read(slot / "started.json")
        if marker["run_id"] != result["host_interruption"]["run_id"] or report["trials"]:
            raise ValueError("宿主中断记录与原始试次不符")
        requests = [r for r in read(DATA / "ledger.json")["requests"] if r["run_id"] == marker["run_id"]]
        return {"status": "宿主中断，未评分", "reason": result["reason"], "resolved": None, "valid": False,
                "calls": len(requests), "run_id": marker["run_id"], "report": str(report_dir / "report.json")}
    if not report["trials"]:
        return {"status": "无评分", "reason": report["stop_reason"], "report": str(report_dir / "report.json")}
    row, = report["trials"]
    assert row["run_id"] == read(slot / "started.json")["run_id"]
    patch = report_dir / (row["run_id"] + ".patch")
    if row["patch_available"]:
        assert hashlib.sha256(patch.read_bytes()).hexdigest() == row["patch_sha256"]
    resolved = row["grade"].get("official", {}).get("resolved")
    if resolved is None and row["grade"]["status"] == "failed" and row["grade"].get("reason") == "patch_apply_failed":
        resolved = False
    valid = (row["comparison_valid"] and isinstance(resolved, bool) and row["stop_reason"] not in INFRA)
    return {"status": "通过" if resolved is True else "失败" if resolved is False else "无评分", "valid": valid,
            "resolved": resolved, "delivery": row["success"], "execution": row["execution_status"],
            "reason": row["stop_reason"] or report["stop_reason"], "calls": row["model_calls"],
            "http_attempts": row["http_attempts"], "tool_calls": row["tool_calls"], "usage_complete": row["usage_complete"],
            "entry": (row.get("entry") or {}).get("status"), "seconds": row["agent_seconds"],
            "patch_bytes": row["patch_bytes"], "patch": str(patch) if row["patch_available"] else None,
            "report": str(report_dir / "report.json"), "run_id": row["run_id"]}


def build() -> None:
    """从本轮原始账本和评分报告重建 Markdown 与 JSON；检查单次及整批上限。"""
    rows = {r["instance_id"]: {a: collect(r["instance_id"], a) for a in ARMS} for r in read(PLAN)["cases"]}
    ledger = read(DATA / "ledger.json") if (DATA / "ledger.json").exists() else {}
    requests = ledger.get("requests", [])
    assert len({(r["run_id"], r["turn"]) for r in requests}) == len(requests)
    for run in {r["run_id"] for r in requests}:
        subset = [r for r in requests if r["run_id"] == run]
        assert len(subset) <= 60 and sum(r.get("known_usd_picos", 0) if r["status"] == "settled" else
            r["reserved_usd_picos"] if r["status"] in {"unknown", "reserved"} else 0 for r in subset) <= 10**12
    known, reserved = ledger.get("known_usd_picos", 0), ledger.get("reserved_usd_picos", 0)
    assert known + reserved <= 6 * 10**12
    lines = ["# 冻结题单三组首次试次对照", "", f"账本接纳 {len(requests)} 次请求，峰时价估算 {known/10**12:.6f} 美元，"
             f"未结算预留 {reserved/10**12:.6f} 美元，上限 6 美元。"]
    if (DATA / "pause.json").exists():
        pause = read(DATA / "pause.json")
        lines += ["", f"本轮已暂停。原始停止原因为 `{pause['reason']}`。", "", link("暂停记录", DATA / "pause.json")]
        if pause["reason"] == "worker_event_loop_connection_reset_10054":
            lines += ["", "SymPy 第二题的新版在代理预检通过后出现 Windows 本机事件循环连接重置。"
                      "该试次的发单数可从账本按 Run ID 核对。新进程的免费探测仅证明新进程此刻可用。"]
    elif ledger.get("stop_reason"):
        lines += ["", f"账本停止原因为 `{ledger['stop_reason']}`。"]
    decision = DATA / "proxy-resume/decision.json"
    if decision.exists():
        lines += ["", "首题旧、新两组首轮直连失败，均保留原始记录和费用预留。"
                  "后续试次统一使用经证书验证的本机代理。冻结引擎将外部传入的传输统称为 scripted，"
                  "本轮传入真实 HTTP 传输，依据逐请求用量和评分原件核对。", "",
                  link("续跑授权", decision) + " · " + link("逐请求账本", DATA / "ledger.json")]
    interrupted = DATA / "operator-resume/decision.json"
    if interrupted.exists():
        hold = read(interrupted)["hold_picos"] / 10**12
        lines += ["", f"Django-15382 新版第 39 次请求在宿主中断时缺少用量回执，继续保留 {hold:.2f} 美元。"
                  "该试次跳过重跑，官方分数留空。", "", link("中断请求与预留记录", interrupted)]
    lines += ["", "| 组别 | 已登记试次 | 有效官方评分 | 其中修对 |", "|---|---:|---:|---:|"]
    for arm in ARMS:
        started = sum((DATA / "slots" / case / arm / "started.json").exists() for case in rows)
        valid = [arms[arm] for arms in rows.values() if arms[arm].get("valid")]
        lines.append(f"| {NAMES[arm]} | {started} | {len(valid)} | {sum(r['resolved'] for r in valid)} |")
    lines += ["", "| 冻结题号 | 旧版混合 | 新版混合 | mini-SWE-agent |", "|---|---|---|---|"]
    for case, arms in rows.items():
        cells = []
        for a in ARMS:
            trial = arms[a]
            cell = trial["status"]
            if "report" in trial:
                cell = link(cell, Path(trial["report"]))
            if "valid" in trial and not trial["valid"]:
                cell += "（配对无效）"
            cells.append(cell)
        lines.append("| " + " | ".join([case, *cells]) + " |")
    for case, reason in WITHHELD.items():
        lines += ["", f"`{case}` 保留在冻结题单。{reason}。"]
    comparisons = {}
    for other in ("baseline", "mini"):
        pairs = [c for c, a in rows.items() if a[other].get("valid") and a["candidate"].get("valid")]
        wins = [c for c in pairs if rows[c]["candidate"]["resolved"] and not rows[c][other]["resolved"]]
        losses = [c for c in pairs if rows[c][other]["resolved"] and not rows[c]["candidate"]["resolved"]]
        comparisons[other] = {"valid_pairs": pairs, "wins": wins, "losses": losses}
        lines += ["", f"## 新版与{NAMES[other]}", ""]
        if not pairs:
            lines.append("共同有效配对为 0 题，无法估计两组通过数差异或列出独有通过题。")
            continue
        lines.append(f"共同有效 {len(pairs)} 题。新版独有 {len(wins)} 题，对方独有 {len(losses)} 题，净差 {len(wins)-len(losses):+d} 题。")
        lines += ["", "| 同一批有效题目 | 官方通过 | 模型请求 | 执行耗时合计（分钟） |",
                  "|---|---:|---:|---:|"]
        for arm in ("candidate", other):
            trials = [rows[c][arm] for c in pairs]
            counts = {"resolved": sum(t["resolved"] for t in trials), "calls": sum(t["calls"] for t in trials),
                      "agent_seconds": sum(t["seconds"] for t in trials)}
            comparisons[other].setdefault("paired_totals", {})[arm] = counts
            lines.append(f"| {NAMES[arm]} | {counts['resolved']}/{len(pairs)} | {counts['calls']} | {counts['agent_seconds']/60:.1f} |")
        if other == "baseline":
            # 两个 Harness 有共同的入口与交付判定，mini 的独立适配器没有同一入口字段。
            for arm in ("candidate", other):
                totals = comparisons[other]["paired_totals"][arm]
                totals["delivered"] = sum(bool(rows[c][arm]["delivery"]) for c in pairs)
                totals["entry_verified"] = sum(rows[c][arm]["entry"] == "verified" for c in pairs)
                lines += ["", f"{NAMES[arm]}在这 {len(pairs)} 题中完成交付 {totals['delivered']} 题，"
                          f"记录到入口验证通过 {totals['entry_verified']} 题。"]
        lines.append("")
        for label, cases in (("新版独有", wins), ("对方独有", losses)):
            for c in cases:
                links = [link(NAMES[a] + "补丁", Path(rows[c][a]["patch"])) for a in ("candidate", other) if rows[c][a]["patch"]]
                lines.append(f"- {label} · {c} · " + " · ".join(links))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "逐题.json").write_text(json.dumps({"cases": rows, "comparisons": comparisons, "calls": len(requests),
        "known_usd_picos": known, "reserved_usd_picos": reserved}, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "结果.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    build()
