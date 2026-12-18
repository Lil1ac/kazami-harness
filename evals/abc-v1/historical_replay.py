"""只读复核旧 H0 七条首试的可见信号。每次仅载入一个已封存候选，不访问新试次或执行工具。"""

import argparse
import asyncio
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from uuid import uuid5, NAMESPACE_URL


HERE = Path(__file__).resolve().parent  # 只取本次源码签发记录。
ROOT = HERE.parents[1]  # 旧公开分析和旧事件按固定相对位置定位。
# 复核时固定七条历史事件流的字节摘要。报告只展示结构化计数、风险、题号和事件序号。
TRACES = {
    "django__django-15930": "cd3dbd28d1b1909e43ca76b50e2fd6b7d01e1b3e415f4cac3eb47a4146b782d4",
    "django__django-11820": "1f9238f0c1e46eb5de37ac0985e3c168a1516175ad00751ba5a40e94731faf85",
    "django__django-14771": "5e392b8223df88fecbe156fc40578018e07fde30158ccb17fbb86a2ec42fd730",
    "sympy__sympy-15976": "c5b9ca933e7a4b67a84ad68b4e96d46bc404b5d3da71580f32a692761b6fca94",
    "django__django-16527": "3ec4b2e8a18be9ec3f8831dd3353d40708151d05f9752005b055b118eb5b1a3d",
    "sympy__sympy-22080": "b7273c46530ccaf485ae26bae59e141efca66c01f93c2e437a7f2dc58dc360c1",
    "pytest-dev__pytest-10051": "6d979dfb2f1c582240a40871d6d97572486710476a5a8f22fa5ca29ed94e2499",
}


def require(condition: bool, why: str) -> None:
    """核验 condition，不满足时用固定提示 why 中止，不把输入正文带入异常。"""
    if not condition:
        raise ValueError(why)


def selected(arm: str, base: str) -> list[dict]:
    """从旧公开分析按 arm 选择两类首试，核验 base 源码及固定题号，拒绝扩展到新试次。"""
    with (ROOT / "output/baseline-v1/formal/analysis.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r["batch"] == "formal" and r["arm"] == "H0"
                and r["repeat"] == "1" and "True" in {r["verified_failed"], r["passed_undelivered"]}]
    require(len(rows) == 7 and {r["case"] for r in rows} == set(TRACES)
            and all(r["source_sha256"] == base and r["valid"] == "True" for r in rows), "旧样本身份变化")
    flag = "verified_failed" if arm == "A" else "passed_undelivered"
    return [r for r in rows if r[flag] == "True"]


def history(row: dict):
    """核对 row 的旧回执与事件摘要，按顺序只向判断逻辑提供工具、预算和进度事件，拒绝跨题读取。"""
    key = row["case"]
    run = str(uuid5(NAMESPACE_URL, f"baseline-v1/formal/{key}/H0/1"))
    require(run == row["run"] and key in TRACES, "不属于预期首试")
    folder = ROOT / ".runtime/baseline-v1/trials" / run
    receipt = (folder / "result.json").read_bytes()
    require(sha256(receipt).hexdigest() == row["receipt_sha256"], "旧回执摘要不符")
    public = json.loads(receipt)["public"]
    require(public["patch"] == row["patch"] and not public["delivered"] and public["valid"]
            and public["resolved"] == (row["passed_undelivered"] == "True")
            and public["verified"] == (row["verified_failed"] == "True"), "旧质量判定不符")
    raw = (folder / "r" / run / "events.jsonl").read_bytes()
    require(sha256(raw).hexdigest() == TRACES[key], "旧事件内容变化")
    used = 0
    for seq, line in enumerate(raw.splitlines(), 1):
        event = json.loads(line)
        require(event["run_id"] == run and event["seq"] == seq, "旧事件错位")
        name, p = event["type"], event["payload"]
        if name == "tool_requested":
            used += 1
        if name in {"assistant_message", "agent_progress", "tool_result", "context_checked"}:
            yield seq, name, p, used
    require(used == public["tools"], "旧工具计数不匹配")


def check_behavior(row: dict) -> dict:
    """在冻结 A 上复算 row 的登记、弱化风险和复查分支。无旧入口跟踪时只报告可证实风险。"""
    from agent_harness.evaluation.behavior import BehaviorReview, digest

    review = BehaviorReview("")  # 不做题面词分析及公开测试推荐。空主题不会参与判据。
    contract, output, failed = None, None, []
    for seq, name, p, used in history(row):
        if name != "tool_result" or p["name"] != "run_command":
            continue
        fact = p["result"].get("data") or {}
        old = fact.get("baseline")
        if not old:
            continue
        require(fact["entry_kind"] == "self", "需另行核对非自选入口")
        if not fact.get("candidate"):
            contract = review.register(old, old["script_sha256"], not fact.get("next_action"))
            continue
        new = fact["candidate"]
        require(contract and contract["script_sha256"] == old["script_sha256"]
                and "entries" not in old and "entries" not in new, "冻结脚本或观测边界变化")
        before, after = old["observations"], new["observations"]
        same = bool(before) and before.keys() == after.keys() and all(
            digest(v["expected"]) == digest(after[k]["expected"]) and v.get("role") == after[k].get("role")
            for k, v in before.items())
        verified = same and new["status"] == "passed"
        require(verified == (fact["status"] == "verified"), "新旧期望一致性判定不同，不能沿用旧复验状态")
        patch, preview = fact["patch_sha256"], fact["preview"]
        full = len(preview.encode()) == fact["patch_bytes"]
        # 截断只可用来证明已经可见的多改动块；不得因预览内只有一个块而断言全文只有一处。
        require((full and sha256(preview.encode()).hexdigest() == patch)
                or (not full and preview.count("\n@@ ") > 1), "补丁改动块证据不足")
        summary = review.assess(old, new, contract, "self", patch, verified, preview)
        if not verified:
            failed.append(seq)
            continue
        require(output is None and patch == row["patch"], "非唯一或非最终复验")
        # H0 没有新观察器的入口轨迹。不要把“没有测量”算成“测出未调用入口”。
        summary["risks"] = [risk for risk in summary["risks"] if risk != "entry_unobserved"]
        comparison = fact.get("comparison", {})
        requested = bool(review.review(summary, comparison))
        output = dict(seq=seq, earlier_failures=failed, checks=summary["checks"], preserved=summary["preserved"],
                      risks=summary["risks"], full_preview=full, comparison=comparison.get("status"),
                      request_branch=requested, tools_left=40-used)
    require(output is not None, "没有最终复验")
    return output


async def last_gate(progress, batch: list, budget) -> bool:
    """用冻结 C 的真实准入函数检查末批 batch。progress 和 budget 均为回放值，返回是否退回，绝不执行。"""
    from agent_harness.runtime.pipeline import Abort
    from agent_harness.runtime.tool_batch import execute_batch

    events = []

    def emit(name, payload):
        """只在内存收集模拟准入决定的名字 name 和触发原因，不持久化 payload 或构造运行记录。"""
        events.append((name, payload.get("reason")))

    def available(field):
        """对工具或生成计数字段 field 返回旧预算余量；其他账本项拒绝推断。"""
        return {"tool_calls": budget.tools, "model_turns": budget.turns}[field]

    async def stop(stage, session):
        """在首个 stage 无条件阻断 session，不创建工具执行器或运行任何历史命令。"""
        return Abort("failed", "offline_boundary", "skipped_stage")

    config = NS(context=NS(compression="hybrid"), limits=NS(max_tool_calls=40, run_timeout_seconds=1200))
    context = NS(manifest=NS(config=config, run_id="offline"), available=available, emit=emit,
                 deadline=asyncio.get_running_loop().time() + budget.seconds, result=NS(cleanup_status="not_needed"))
    turn = NS(handoff=False, delegated=False, input=NS(check=NS(input_bytes=budget.input_ratio, max_input_bytes=1,
                                                                max_input_tokens=None)))
    session = NS(context=context, messages=[], progress=progress, turn=turn, executor=NS(delivery=True))
    decision = await execute_batch(session, NS(run=stop), batch)
    require(getattr(decision, "reason", None) == "offline_boundary" or ("agent_progress", "delivery_replan") in events,
            "出现意外准入分支")
    return ("agent_progress", "delivery_replan") in events


def check_delivery(row: dict) -> dict:
    """从 row 的真实进度及复验记录计算 C 的建议留位和末批条件分支，不补造未记录的差异采样。"""
    from agent_harness.providers.base import ToolCall
    from agent_harness.runtime.progress import Progress, Remaining

    fact, milestones, hints, edits = {}, [], [], []
    cutoff = last = input_ratio = None
    actions = {}
    progress = Progress()
    for seq, name, p, used in history(row):
        if name == "context_checked":
            input_ratio = p["input_bytes"] / p["max_input_bytes"]
        elif name == "assistant_message":
            actions = {c["id"]: c["function"] for c in p["message"].get("tool_calls") or []}
            if used == 39:
                last = [ToolCall(c["id"], c["function"]["name"], c["function"]["arguments"])
                        for c in p["message"]["tool_calls"]]
                require(len(last) == 1 and last[0].name == "run_command", "末批形态改变")
                cutoff = (seq, p["model_turn"], input_ratio)
        elif name == "tool_result":
            data = p["result"].get("data") or {}
            if 36 < used < 40 and p["name"] == "run_command":
                # 仅取命令类型及补丁身份，命令正文和输出均不交给模拟的进度器。
                action = json.loads(actions[p["call_id"]]["arguments"])["argv"][0]
                if action not in {"harness-deliver", "harness-reproduce", "harness-compare"}:
                    action = "other"
                progress.calls = used - 1
                compact = {k: {"status": data[k]["status"]} for k in ("baseline", "comparison") if data.get(k)}
                if data.get("patch_sha256"):
                    compact["patch_sha256"] = data["patch_sha256"]
                progress.observe(ToolCall(p["call_id"], "run_command", json.dumps({"argv": [action]})),
                                 {"ok": p["result"]["ok"], "data": compact})
            if data.get("baseline"):
                fact = data
                stage = fact.get("candidate") or fact["baseline"]
                milestones.append((seq, used, stage["status"], stage.get("reason")))
                if fact.get("candidate"):
                    progress.refresh_delivery(fact, None)
            elif p["name"] == "edit_file" and p["result"]["ok"] and used == 39:
                require(data.get("path") in fact.get("selected", ()), "重写目标无法绑定")
                edits.append(seq)
                progress.calls = used - 1
                # 调用体不进入回放。只把真实写入路径和结果摘要交给状态机，校验能否恢复待验状态。
                progress.observe(ToolCall(p["call_id"], "edit_file", "{}"),
                                 {"ok": True, "data": {"path": data["path"], "sha256": data.get("sha256")}})
        elif name == "agent_progress" and used < 40 and p["candidate_state"] == "source":
            require(p["remaining_tool_calls"] == 40-used, "事件与账本工具余量不同")
            progress = Progress(phase=p["phase"], candidate="source", entry=p["entry_status"], calls=used, scanned_at=used)
            snapshot = Remaining(40-used, p["remaining_model_turns"], p["remaining_seconds"], p["input_ratio"], 40, 1200)
            # 只验证状态门槛。旧事件未存 scanned_at，按当次差异采样成功与否分别看末批。
            signal = progress.refresh_delivery(fact, None)
            hints.append((seq, used, progress.delivery.state, progress.reserved_tools(snapshot), signal))
    require(last and cutoff and hints and int(row["tools"]) == 40 and row["stop"] == "max_tool_calls", "末批预算证据缺失")
    seq, turn, ratio = cutoff
    # 以整次历史执行耗时作为已花时间的保守估计，只判断是否仍高于收尾线。
    budget = Remaining(1, 60-turn, 1200-int(float(row["seconds"]))-1, ratio, 40, 1200)
    require(not budget.close_reason, "已进入强制收尾，不能据此计算预留")
    progress.calls = 39
    progress.entry = fact["status"]
    progress.refresh_delivery(fact, None)
    eligible = progress.should_scan(budget)
    require(eligible, "最后一次写入或命令不能触发采样")
    progress.scanned_at = 39
    source = asyncio.run(last_gate(progress, last, budget))
    # 未确认仍有源码时，无论上一分支如何，单独测试无候选情况下能否退回。
    progress.candidate, progress.delivery_replanned = "unknown", False
    progress.refresh_delivery(fact, None)
    unknown = asyncio.run(last_gate(progress, last, budget))
    return dict(attempts=milestones, source_probes=hints, last_seq=seq, last_turn=turn, rewrites=edits,
                scan_gate=eligible, replan_if_source=source, replan_if_unknown=unknown)


def main(arm: str) -> None:
    """核验 arm 为 A 或 C，绑定签发 ZIP 后逐条输出脱敏结果，缺证据则中止，绝不访问本批试次。"""
    require(arm in {"A", "C"} and "agent_harness" not in sys.modules, "请在全新解释器中一次检查一个候选")
    seals = json.loads((HERE / "seal.json").read_bytes())["archives"]
    archive = ROOT / ".runtime/abc-v1" / (arm + ".zip")
    require(sha256(archive.read_bytes()).hexdigest() == seals[arm], "候选源码摘要不符")
    source = archive / "src"
    sys.path.insert(0, str(source))
    import agent_harness

    require(Path(agent_harness.__file__).is_relative_to(source), "候选源码加载越界")
    chosen = selected(arm, seals["H0"])
    require(len(chosen) == (5 if arm == "A" else 2), "子集数量变化")
    for row in chosen:
        result = check_behavior(row) if arm == "A" else check_delivery(row)
        print(row["case"], json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=["A", "C"])
    main(parser.parse_args().arm)
