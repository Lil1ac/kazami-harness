"""单次真实仓库执行。由固定调度器传入流水号，代码和语义先于读取凭据验证。"""

import asyncio
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import sys
import time
import traceback

from filelock import FileLock

sys.path.insert(0,str(Path(__file__).resolve().parent))
import roster as r
import freeze as f
import prepare as p


def ledger(path):
    """读取单试次 path 的脱敏事件；截断行应中断核验，不能判断为未收费。"""
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def finish(item, folder, rid, plan):
    """把报告 rid、工单 item 与 folder 的实际网络凭据摘要对账，返回可汇总结果。plan 是已签发的本阶段协议。"""
    report_dir = r.RUNS/".evaluations"/rid
    report = r.read(report_dir/"report.json")
    row, = report["trials"]
    proof = ledger(folder/"requests.jsonl")
    calls = [x for x in proof if x.get("started")]
    statuses = [x["status"] for x in proof if "status" in x]
    proofs = [x for x in proof if x.get("wire")]
    bound = plan["checks"][item["case"]]
    r.require(row["run_id"] == item["run"] and row["case_id"] == item["case"] and row["strategy"] == item["arm"]
              and row["repeat"] == item["repeat"] and report["preflight_source_id"] == bound["report"]
              and report["environments"][item["case"]]["image_id"] == bound["image"], "试次身份错位")
    r.require([c["n"] for c in calls] == list(range(1,len(calls)+1)) and 0 < len(calls) <= 60,
              "试次缺失或越界")
    markers = [c["n"] for c in calls if c["guidance"]]
    r.require(row.get("guidance_turns",[]) == markers and len(markers) <= 1, "提示轮次与传输不符")
    events = ledger(r.RUNS/item["run"]/"events.jsonl")
    timeline = [e["payload"] for e in events if e["type"] == "model_request_started"]
    answers = [e["payload"] for e in events if e["type"] == "model_response"]
    tools = [e["payload"] for e in events if e["type"] == "tool_result"]
    mark = markers[0] if markers else None
    remaining = next((x["remaining_tools"] for x in timeline if x["model_turn"]==mark), None)
    if mark and item["arm"] in {"C","E"}:
        r.require(1 <= remaining <= 5,"限额触发条件错误")
    after = False
    follow = Counter()
    for entry in events:
        payload = entry["payload"]
        if entry["type"] == "model_request_started" and payload["model_turn"] == mark:
            after = True
        if after and entry["type"] == "tool_result":
            follow.update([payload["name"]])
    costs = [x.get("usage") or {} for x in answers]
    total = sum(x.get("total_tokens",0) for x in costs)
    measured = (row.get("usage_complete",False) and total==row.get("known_tokens")
                and len(calls)==len(answers)==len(proofs)==len(statuses) and all(n==200 for n in statuses))
    grade = row.get("grade",{})
    official = grade.get("official",{})
    coverage = official.get("tests_status",{})
    regression = coverage.get("PASS_TO_PASS",{})
    target = coverage.get("FAIL_TO_PASS",{})
    correct = grade.get("status") == "passed"
    ok = row.get("execution_status") == "completed"
    valid = grade.get("status") in {"passed","failed"} and report.get("stop_reason") != "cleanup_unconfirmed"
    entry = row.get("entry") or {}
    # 入口证明、原生终态和隐藏评分分别保留，不能让公开脚本替代独立测试。
    patch = report_dir/(item["run"]+".patch")
    if row.get("patch_sha256") and patch.exists():
        r.require(r.digest(patch) == row["patch_sha256"], "补丁文件摘要不一致")
    return dict(**item, report=rid, report_sha=r.digest(report_dir/"report.json"), ledger_sha=r.digest(folder/"requests.jsonl"),
        grade=grade.get("status"),reason=grade.get("reason"),valid=valid,correct=correct,completed=ok,
        delivered=correct and ok and valid,verified=bool(row["success"]),entry=entry.get("status"),
        execution=row.get("execution_status"),stop=row.get("stop_reason"),batch_stop=report.get("stop_reason"),
        patch=row.get("patch_sha256"),target=[len(target.get("success",[])),len(target.get("failure",[]))],
        regression=[len(regression.get("success",[])),len(regression.get("failure",[]))],
        calls=len(calls),wire=len(proofs),https=len(statuses),codes=Counter(statuses),
        tokens=row.get("known_tokens"),measured=measured,inputs=sum(t.get("prompt_tokens",0) for t in costs),
        outputs=sum(t.get("completion_tokens",0) for t in costs),
        cached=sum((t.get("prompt_tokens_details") or {}).get("cached_tokens",0) for t in costs),
        models=Counter(x.get("response_model") or "unknown" for x in answers),
        tools=row.get("tool_calls"),elapsed=row.get("agent_seconds"),grade_seconds=row.get("grading_seconds"),
        first_write=row.get("first_write"),trigger=mark,remaining=remaining,after_tools=follow,
        writes=sum(t["name"] in {"write_file","edit_file"} and t["result"].get("ok") is True for t in tools))


async def run(stage,index):
    """按已登记的 stage 和 index 执行单个独立试次；异常不重置已写入的发单证据。"""
    plan = f.load(stage)
    item = plan["slots"][index]
    key, arm, run_id = item["case"],item["arm"],item["run"]
    folder = r.HOME/"trials"/run_id
    folder.mkdir(parents=True,exist_ok=True)
    r.require(not (folder/"requests.jsonl").exists() and not (folder/"result.json").exists(),"禁止重复发单")
    p.healthy()
    f.mount(r.HOME,plan["snapshot"])
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.models import Experiment,EvaluationGroup
    from agent_harness.guidance import RULES
    from meter import Meter
    if stage == "ablation":
        # 独立子进程内替换为中性同文，保留各自的真实触发条件，退出即还原。
        RULES["reserve"] = replace(RULES["reserve"],text=RULES["after_write"].text)
    decision = f.check(key)
    r.require(decision == plan["checks"][key] and p.image_id(p.tag(key)) == decision["image"],"题目环境漂移")
    from isolated import attach
    attach(stage,index,decision)
    cfg = p.config()
    order = r.registry()
    suite = p.material(order,key)
    exp = Experiment(split=order["catalog"][key]["split"],seed=20261214,max_model_calls=60,
                     max_known_tokens=6_000_000,repeat_offset=item["repeat"],
                     groups=[EvaluationGroup(id=arm,context_policy="hybrid_budgeted")])
    scheduled = [dict(case_id=key,strategy=arm,repeat=item["repeat"],run_id=run_id)]
    rule = plan["groups"][arm]
    metered = Meter(folder,60,r.HOME/"safety.pause",guidance=rule)

    def checkpoint(report):
        """仅将 report 的身份和状态写入进度页，评分在收齐后公开。"""
        r.put(folder/"progress.json",dict(report=report["id"],state=report["state"],at=time.time()),update=True)

    secret = sys.stdin.buffer.read().decode().strip()
    r.require(secret and secret.isascii(),"未获 ECNU 凭据")
    with p.workspace() as work:
        result = await evaluate(suite,cfg,exp,r.RUNS,work,secret,transport=metered,swe_python=r.SWE,
            frozen_schedule=scheduled,required_preflight=decision["report"],progress=checkpoint,
            repository_guidance={arm:rule})
        del secret
        if not metered.count:
            raise RuntimeError("未触发推理")
        rid = result["id"]
        record = finish(item,folder,rid,plan)
        r.put(folder/"result.json",record)
        p.trim(r.RUNS/".evaluations"/rid,key)
        if not record["measured"] or not record["valid"]:
            (r.HOME/"safety.pause").touch()
            raise RuntimeError("计量或评分需复核")


if __name__ == "__main__":
    try:
        phase, i = sys.argv[1],int(sys.argv[2])
        trial = f.load(phase)["slots"][i]["run"]
        with FileLock(str(r.HOME/(trial+".lock")),timeout=0):
            asyncio.run(run(phase,i))
    except Exception as error:
        print("试次中断",type(error).__name__,[(Path(x.filename).name,x.lineno)
              for x in traceback.extract_tb(error.__traceback__)[-7:]],flush=True)
        raise SystemExit(2) from None
