"""独立核对 PR 试次的组别、真实发送、盲审输入、判定与原始计量。"""

from collections import Counter
from pathlib import Path
import json
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
import plan as a
from plan import HOME, r
from agent_harness.evaluation.review_scoring import overlaps,score


def network(folder,phase,may_lack):
    """从 folder 按 phase 复核单请求流水；may_lack 只标记允许缺失用量的异常样本。"""
    path = folder/"requests.jsonl"
    bill = phase["account"]
    r.require(r.read(folder/"result.json")==phase and r.digest(path)==bill["ledger"],"账本失配")
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    starts = [x for x in events if x.get("started")]
    wires = [x for x in events if x.get("wire")]
    headers = [x for x in events if "status" in x]
    r.require(len(starts)==1 and all(x["n"]==1 for x in events) and len(wires)==bill["wire"]<=1
              and starts[0]["model"]==a.prep.MODEL and not starts[0]["guidance"]
              and starts[0]["request_sha"]==bill["sha"],"发送身份不符")
    r.require([x["status"] for x in headers]==bill["status"] and all(len(x["peer"])==64 for x in headers),
              "HTTPS 状态不符")
    if bill["complete"]:
        r.require(len(wires)==len(headers)==1 and headers[0]["status"]==200 and
                  starts[0]["at"]<=wires[0]["at"]<=headers[0]["at"] and bill["model"],"请求时序或模型标识异常")
        usage = bill["usage"]
        r.require(usage["total_tokens"]>0 and usage["total_tokens"]==usage["prompt_tokens"]+usage["completion_tokens"],
                  "用量矛盾")
        accounts = [x["account"] for x in events if x.get("account")]
        if accounts:
            r.require(accounts[-1]["usage"]==usage and accounts[-1]["model"]==bill["model"],"传输与模型计量不符")
    else:
        r.require(may_lack,"存在未经说明的缺失计量")
    return bill


def verify(stage):
    """按 stage 完全复算评分和请求计数，冻结实际发生的失配与缺失，返回核验摘要。"""
    plan = a.load(stage)
    end = r.read(HOME/(stage+"-finished.json"))
    r.require(end==dict(count=len(plan["slots"]),sha=r.digest(HOME/(stage+".json"))),"签发数量不符")
    stats,models=Counter(),Counter()
    traces,origins={},{}
    expected = set()
    for i,slot in enumerate(plan["slots"]):
        location = HOME/"trials"/slot["run"]
        result = r.read(location/"result.json")
        traces[slot["run"]]=r.digest(location/"result.json")
        ref=plan["refs"][slot["key"]]
        item=a.get(ref)
        r.require(result["slot"]==slot,"任务标识不一致")
        review,judge=result["review"],result["judge"]
        r.require((review is None)==(stage=="calibrate"),"审阅路由不符")
        for phase,record in (("review",review),("judge",judge)):
            if record is None:
                continue
            folder=location/phase
            expected.add(folder/"requests.jsonl")
            bill=network(folder,record,stage=="dev" and i<2 or stage!="dev" and (folder/"exception.json").is_file())
            models[bill["model"] or "unavailable"]+=1
            stats[phase]+=1
            stats["wire"]+=bill["wire"]
            stats["https"]+=int(bill["status"]==[200])
            stats["tokens"]+=bill["usage"].get("total_tokens",0)
            stats["missing"]+=int(not bill["complete"])
            stats[phase+"_errors"]+=int(bool(record["error"]))
            if phase=="review":
                r.require(record["arm"]==slot["arm"],"审阅分组错位")
                key=(slot["key"],slot["arm"])
                r.require(origins.setdefault(key,bill["sha"])==bill["sha"],"重复轮次输入不同")
        findings=review["data"] if review else [x["finding"] for x in item["calibration"]]
        if findings is None:
            r.require(review["error"] and result["metrics"] is None and not judge,"未解析成功不得按空意见计分")
            continue
        labels=item["defects"]
        edges=overlaps(labels,findings)
        r.require(bool(edges)==bool(judge),"未按交集复核")
        stats["edges"]+=len(edges)
        conclusions=(judge or {}).get("data") or []
        verdicts={(v["finding"],v["defect"]):v["verdict"] for v in conclusions}
        if conclusions:
            r.require(set(verdicts)==set(edges) and len(conclusions)==len(edges),"复核关系缺失或重复")
        if stage!="calibrate":
            metrics=score(labels,findings,verdicts)["metrics"]
            metrics["duplicate"]=len({k for (k,_),v in verdicts.items() if v=="same"})-metrics["root_hits"]
            r.require(metrics==result["metrics"],"评分不可重建")
    if stage!="calibrate":
        for key in plan["refs"]:
            r.require(origins[key,"A"]!=origins[key,"B"],"组间指令完全相同")
    actual = {p for slot in plan["slots"] for p in (HOME/"trials"/slot["run"]).rglob("requests.jsonl")}
    r.require(expected==actual,"孤立发单")
    summary = dict(stage=stage,model_counts=models,stats=stats,sha=end["sha"],results=traces)
    r.put(HOME/(stage+"-verified.json"),summary)
    print(stage,dict(stats),dict(models))
    return summary


if __name__=="__main__":
    verify(sys.argv[1])
