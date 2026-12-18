"""按签发槽位复算真实请求、提示时机、执行终态、用量和评分。除开发题外，整批完成前不进行效果分析。"""

from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import freeze as f
import isolated
import roster as r
import worker
from paired_results import serialize, totals


def check_turns(path, row, rule, plan):
    """由 path 原始事件重放 row 的 rule 首个合法触发点，交叉核对 plan、HTTPS 及用量，返回计量状态。"""
    from agent_harness.guidance import replay, digest
    events = worker.ledger(path)
    requests = worker.ledger(r.HOME/"trials"/row["run"]/"requests.jsonl")
    sent = [x for x in requests if x.get("started")]
    observed = [x["payload"] for x in events if x["type"] == "model_request_started"]
    declared = [x["payload"] for x in events if x["type"] == "issue_guidance" and x["payload"]["status"] == "applied"]
    trace = []
    for event in events:
        data = event["payload"]
        if event["type"] in ("model_request_started", "tool_result"):
            trace.append(dict(event=event["type"], seq=data.get("model_turn"), purpose=data.get("purpose"),
                              remaining_tools=data.get("remaining_tools"), name=data.get("name"),
                              ok=(data.get("result") or {}).get("ok")))
    expected = replay(trace).get(rule)
    r.require([x["model_turn"] for x in observed if x["guidance_applied"]] == ([expected] if expected else [])
              and row["trigger"] == expected and all(x["guidance"] == ([rule] if x["n"] == expected else []) for x in sent)
              and len(declared) == int(bool(expected))
              and all(x["key"] == rule and x["digest"] == digest(rule) for x in declared), "提示时点与真实发单不一致")
    r.require(len(sent) <= len(observed) <= plan["limits"]["max_model_turns"] and
              all(x["model"] == plan["model"] and x["stream"] and len(x["request_sha"]) == 64 for x in sent)
              and all(x["requested_model"] == plan["model"] for x in observed)
              and 0 <= row["tools"] <= plan["limits"]["max_tool_calls"], "调用模型或预算异常")
    ids = list(range(1,len(sent)+1))
    return (all([x["n"] for x in requests if kind in x] == ids for kind in ("started","wire","status","body_sha"))
            and all(x["status"] == 200 and x["peer"] for x in requests if "status" in x))


def verify_slot(stage, index, plan):
    """对 stage 的 index 重读 plan 指定的原始报告，返回净化后的统计行，不输出模型正文或隐测。"""
    item = plan["slots"][index]
    folder = r.HOME/"trials"/item["run"]
    path = folder/"result.json"
    row = r.read(path)
    root = isolated.run_root(stage,index)
    previous = r.RUNS
    try:
        r.RUNS = root
        original = worker.finish(item, folder, row["report"], plan)
    finally:
        r.RUNS = previous
    # JSON 对象的数字键会变成字符串，先按写入时的结构做规范化。
    r.require(json.loads(serialize(original)) == row, "汇总与原件不符 " + item["run"])
    report = r.read(root/".evaluations"/row["report"]/"report.json")
    trial, = report["trials"]
    summary = r.read(root/item["run"]/"summary.json")
    r.require(summary["run_id"] == item["run"] and summary["execution_status"] == row["execution"]
              and summary["cleanup_status"] in ("complete","not_needed") and row["batch_stop"] != "cleanup_unconfirmed",
              "执行结果归属或清理异常 " + item["run"])
    events = root/item["run"]/"events.jsonl"
    https = check_turns(events, row, plan["groups"][item["arm"]], plan)
    r.require(not row["measured"] or https, "计量完整但传输缺失")
    record = r.read(r.ORDER)["catalog"][item["case"]]
    first = row.pop("first_write")
    row.update(events_sha=r.digest(events), source_sha=r.digest(path), first_write_turn=first and first.get("model_turn"),
               repo=record["repo"], tier=record["tier"], cleanup=summary["cleanup_status"],
               cost=trial.get("cost"), supported=row["delivered"] and row["entry"] == "verified",
               regression_failed=row["regression"][1] > 0, target_failed=row["target"][1] > 0,
               grading_time=trial.get("grading_seconds"), issued=bool(row["wire"]))
    return row


def audit(stage, *, partial=False):
    """检查 stage 的整个签发日程，返回试次及核验摘要。partial 仅允许对已完成的开发题做中间验证。"""
    r.require(not partial or stage == "dev", "正式结果须待全部完成")
    plan = f.load(stage)
    f.mount(r.HOME, plan["snapshot"])
    from agent_harness.guidance import RULES
    if stage == "ablation":
        RULES["reserve"] = replace(RULES["reserve"],text=RULES["after_write"].text)
    if not partial:
        finish = r.read(r.HOME/(stage+"-finished.json"))
        r.require(finish == dict(stage=stage, slots=f.STAGES[stage], sha=r.digest(r.HOME/(stage+".json")))
                  and not (r.HOME/"safety.pause").exists(), "调度未结束或有待核验试次")
    for case, decision in plan["checks"].items():
        r.require(decision == f.check(case), "原始双向预检证书变化")
    cases = list(dict.fromkeys(item["case"] for item in plan["slots"]))
    r.require(f.schedule(stage, cases, plan["repeats"]) == plan["slots"]
              and set(cases) == set(plan["checks"]), "试次排序或题目发生变化")
    rows = []
    for i,item in enumerate(plan["slots"]):
        if partial and not (r.HOME/"trials"/item["run"]/"result.json").exists():
            continue
        rows.append(verify_slot(stage, i, plan))
    r.require(len({x["report"] for x in rows}) == len(rows), "报告被重复使用")
    triggers = Counter(row["arm"] for row in rows if row["trigger"])
    bill = totals(rows)
    audit_result = dict(stage=stage, schedule=r.digest(r.HOME/(stage+".json")), slots=len(rows),
                        checked=len(cases), triggers=triggers, usage=bill, valid=sum(row["valid"] for row in rows),
                        evidence=sha256(serialize(rows)).hexdigest())
    if not partial and stage == "dev":
        r.require(bill["unknown"] == 0 and audit_result["valid"] == 18 and set(triggers) == {"B","C"}
                  and all(v["issued"] for v in rows), "开发题的受信调用、触发或计量条件未齐")
        r.put(r.HOME/"pilot-verified.json", audit_result)
    return rows, audit_result


if __name__ == "__main__":
    print(audit(sys.argv[1], partial="--partial" in sys.argv)[1])

