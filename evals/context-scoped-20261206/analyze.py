"""从三组原始运行事件生成分组、配对与分层统计，保留失败题和未计量输入的区别。"""

from collections import Counter, defaultdict
from itertools import product
from math import comb
from pathlib import Path
import runpy
from statistics import median

study = runpy.run_path(str(Path(__file__).with_name("run.py")))
OUT, BASE, old = study["OUT"], study["BASE"], study["old"]
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.storage.runs import RunStore


def valid(row: dict) -> bool:
    """盲评分正常且无服务/计量故障的试次进入主要交付比较；输入硬门禁、任务超时和轮次耗尽仍是有效失败。"""
    technical = {"model_transport", "model_tls_verification", "model_authentication", "model_bad_request",
                 "model_rate_limited", "model_unavailable", "model_stream_interrupted", "unknown_usage",
                 "batch_cost_limit", "batch_model_limit", "evaluation_model_changed", "evaluation_rate_mismatch"}
    return row["grade"] in {"passed", "failed"} and row.get("stop") not in technical and row.get("usage_complete", True)


def exact_pairs(wins: int, losses: int) -> float:
    """返回不一致配对的双侧精确符号检验概率；没有不一致时为 1。"""
    n = wins + losses
    return min(1., 2 * sum(comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n)


def compare(rows: list[dict], first: str, second: str, outcome: str = "delivered") -> dict:
    """以题号配对可评分记录；outcome 默认按完整交付，也可独立按补丁通过，返回得失与仓库敏感性。"""
    keyed = {(r["case"], r["arm"]): r for r in rows if valid(r)}
    pairs = []
    for case in sorted({r["case"] for r in rows}):
        if (case, first) in keyed and (case, second) in keyed:
            pairs.append((keyed[case, first], keyed[case, second]))
    wins = [b["case"] for a, b in pairs if b[outcome] and not a[outcome]]
    losses = [a["case"] for a, b in pairs if a[outcome] and not b[outcome]]
    delta = defaultdict(int)
    for a, b in pairs:
        delta[a["repository"]] += int(b[outcome]) - int(a[outcome])
    changes = list(delta.values())
    count = sum(abs(sum(d*s for d, s in zip(changes, signs))) >= abs(sum(changes))
                for signs in product((-1, 1), repeat=len(changes)))
    return {"pairs": len(pairs), "wins": wins, "losses": losses, "ties": len(pairs)-len(wins)-len(losses),
            "exact_mcnemar_p": exact_pairs(len(wins), len(losses)), "repository_delta": dict(delta),
            "cluster_signflip_p": count / 2**len(changes)}


def enrich(row: dict) -> dict:
    """从实际事件关联每个模型请求的输入检查和工具成功回执，禁止把超限拒绝当成发送。"""
    history = RunStore.read(OUT / "live/runs", row["run_id"])
    by_seq = {e.seq: e for e in history.events}
    requests = [e.payload for e in history.events if e.type == "model_request_started"]
    sizes = []
    for request in requests:
        checked = by_seq[request["input_check_seq"]]
        assert checked.type == "context_checked" and checked.payload["allowed"]
        sizes.append(checked.payload["input_bytes"])
    successful = Counter(e.payload["name"] for e in history.events if e.type == "tool_result" and e.payload["result"]["ok"])
    return {**row, "request_input_bytes": sum(sizes), "peak_request_input_bytes": max(sizes, default=0),
            "successful_tools": dict(successful)}


def summarize(rows: list[dict]) -> dict:
    """计数当前集合中的所有登记试次；评分器错误单列，token 与 credits 只汇总已回传部分。"""
    results = {}
    for arm in study["ARMS"]:
        group = [r for r in rows if r["arm"] == arm]
        usable = [r for r in group if valid(r)]
        actions, scopes, models = Counter(), Counter(), Counter()
        for row in group:
            actions.update(row["actions"])
            scopes.update(row["successful_tools"])
            models.update(row["response_models"])
        results[arm] = {"trials": len(group), "graded": len(usable), "technical_missing": len(group)-len(usable),
            "observed_deliveries": sum(r["delivered"] for r in group),
            "observed_patch_passes": sum(r["patch_passed"] for r in group),
            "delivered": sum(r["delivered"] for r in usable), "patch_pass": sum(r["patch_passed"] for r in usable),
            "stops": dict(Counter(r["stop"] for r in group)),
            "input_stops": sum(r["stop"] in {"max_model_input_bytes", "max_model_input_tokens"} for r in group),
            "request_input_bytes": sum(r["request_input_bytes"] for r in group),
            "median_input_bytes_per_task": median(r["request_input_bytes"] for r in group) if group else None,
            "max_request_bytes": max((r["peak_request_input_bytes"] for r in group), default=0),
            "http": sum(r["http"] for r in group), "tokens": sum(r["usage"]["total_tokens"] for r in group),
            "known_credits": sum(r["cost"].get("known_microcredits", 0) for r in group)/1e6,
            "incomplete_usage": sum(not r["usage_complete"] for r in group), "actions": dict(actions),
            "successful_tools": dict(scopes), "models": dict(models),
            "cases_per_action": {action: sum(bool(r["actions"].get(action)) for r in group)
                                 for action in ("offload", "mask", "summary", "scope_fold", "deduplicate")},
            "cases_opened": sum(bool(r["successful_tools"].get("open_scope")) for r in group),
            "cases_folded": sum(bool(r["actions"].get("scope_fold")) for r in group),
            "cases_read_archive": sum(bool(r["successful_tools"].get("read_context")) for r in group)}
    return results


def analyze() -> None:
    """汇总当前批次快照，历史对照另行按自己的模型和分母配对，不与 ECNU 合并。"""
    pre = old.read_json(OUT / "preflight.json")["trials"]
    initial = {}
    for band in ("all", "low", "near", "over"):
        initial[band] = {}
        for arm in study["ARMS"]:
            group = [r for r in pre if r["arm"] == arm and band in ("all", r["band"])]
            initial[band][arm] = {"n": len(group), "bytes": sum(r["checks"][0]["bytes"] for r in group),
                "limit_rejects": sum(not r["checks"][0]["allowed"] for r in group),
                "actions": dict(sum((Counter(r["actions"]) for r in group), Counter()))}
    previous = old.read_json(BASE / "results.json")
    past = [{"case": r["case_id"], "arm": r["arm"], "delivered": r["delivery"], "grade": r["grade_status"],
             "repository": r["category"]} for r in previous["trials"]]
    data = {"initial": initial, "historical_off_vs_hybrid": compare(past, "A", "B")}
    if (OUT / "live.json").exists():
        state = old.read_json(OUT / "live.json")
        rows = list(map(enrich, state["trials"]))
        comparable = {arm: {r["case"] for r in rows if r["arm"] == arm and valid(r)}
                      for arm in ("hybrid", "scoped")}
        matched = comparable["hybrid"] & comparable["scoped"]
        effort = {}
        for arm in ("hybrid", "scoped"):
            subset = [r for r in rows if r["arm"] == arm and r["case"] in matched]
            effort[arm] = {"cases": len(subset), "delivered": sum(r["delivered"] for r in subset),
                           "turns": sum(r["turns"] for r in subset),
                           "prompt_tokens": sum(r["usage"]["prompt_tokens"] for r in subset),
                           "bytes": sum(r["request_input_bytes"] for r in subset),
                           "credits": sum(r["cost"]["known_microcredits"] for r in subset) / 1e6}
        comparisons = (("off","hybrid"),("off","scoped"),("hybrid","scoped"))
        data.update(state=state["state"], live=summarize(rows), matched_effort=effort, paired={
            a+"_"+b: compare(rows,a,b) for a,b in comparisons},
            paired_patch={a+"_"+b: compare(rows,a,b,"patch_passed") for a,b in comparisons},
            by_band={b:summarize([r for r in rows if r["band"]==b]) for b in ("low","near","over")},
            by_repo={p:summarize([r for r in rows if r["repository"]==p]) for p in sorted({r["repository"] for r in rows})},
            known_credits=state["budget"]["known_microcredits"]/1e6, reserved_credits=state["budget"]["reserved_microcredits"]/1e6,
            trials=rows)
    atomic_json(OUT / "analysis.json", data)


if __name__ == "__main__":
    analyze()
