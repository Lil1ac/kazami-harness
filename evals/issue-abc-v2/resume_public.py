"""当修复和隐藏评分均已结束，独立恢复被中断的公开差分。绝不读取凭据或建立模型客户端。"""

import asyncio
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u
import seal
from protocol import r, tp


def retain(source, dest):
    """在同一个已核验评测目录内移动未完成的本地证据 source 到全新 dest，禁止跟随链接或覆盖。"""
    base = u.HOME / "trials"
    r.require(source.resolve()==source and dest.resolve()==dest and source.is_relative_to(base)
              and dest.is_relative_to(base) and not dest.exists(), "归档位置或原件不明确")
    source.rename(dest)


async def resume(index):
    """重核固定 index 的模型终态、计量和隐藏评分，使用同一镜像对同一候选重做公开检查，写入一次结果。"""
    plan = seal.load()
    item = plan["slots"][index]
    folder = u.HOME/"trials"/item["run"]
    run, data = folder/"r"/item["run"], folder/"artifacts"
    r.require(not (folder/"result.json").exists() and (data/"grade.json").is_file()
              and (run/"summary.json").is_file() and (folder/"execution.json").is_file(), "必须具有完整的执行及评分终态")
    u.mount(item["arm"],plan["current"])
    import adapter as a
    import experiment
    import ticket_receipts as tr
    import ticket_worker as tw
    cfg = tw.settings(u.p.config())
    fp = r.read(data/"submission.json")
    grade = r.read(data/"grade.json")
    certificate = r.read(tp.PLAN)
    catalog = tp.validate_plan(certificate)[item["case"]]
    candidate = json.loads(tr.check_files(data,fp,catalog))["files"]
    baseline = r.read(data/"baseline.json")
    valid,correct,_ = tr.evaluate_grade(grade,certificate,item["case"],fp)
    details = r.read(folder/"execution.json")
    info = r.read(folder/"intake.json")
    summary = r.read(run/"summary.json")
    manifest = r.read(run/"run.json")
    events = [json.loads(line) for line in (run/"events.jsonl").read_bytes().splitlines()]
    replies = [v["payload"] for v in events if v["type"]=="model_response"]
    network = experiment.receipt(folder,details["calls"])
    r.require(events[-1]["type"]=="run_finished" and summary["run_id"]==item["run"]
              and summary["cleanup_status"]==details["cleanup"] in ("complete","not_needed")
              and summary["execution_status"]==details["execution"] and summary["usage_complete"] and details["measured"]
              and details["tokens"]==summary["usage"]["total_tokens"]==sum(x["usage"]["total_tokens"] for x in replies)
              and network["ok"] and network["sha"]==details["ledger_sha"] and valid
              and summary["model_turns"]==network["wire"]==len(replies)==details["calls"]<=60
              and manifest["task"]["issue"]["revision"]==1
              and tp.r.sha(manifest["task"]["prompt"].encode())==catalog["issue_sha256"], "终态或输入变化")
    if item["arm"]=="B":
        r.require(experiment.receipt(folder/"intake",1)["ok"] and
                  r.digest(folder/"intake/requests.jsonl")==info["intake_sha"], "理解回执缺失")
    for recovered in (data/"commands").glob("ah-ticket-*.recovered.json"):
        retain(recovered,data/recovered.name)
    for path in (data/"commands").glob("ah-ticket-*.json"):
        if not path.name.endswith(".removed.json"):
            r.require(r.read(path.with_suffix(".removed.json"))=={"removed":path.stem}, "容器回收未确认")
    start = time.monotonic()
    if not (data/"public.json").exists():
        if (data/"public").exists():
            retain(data/"public",data/("unfinished-public-"+uuid4().hex))
        env = tw.TicketEnvironment(data/"commands",cfg,plan["image"])
        a.install(env,Path(manifest["task"]["workspace"]))
        delta = await a.differential(env,data/"public",item,cfg,baseline,candidate)
        r.put(data/"public.json",delta)
    delta = r.read(data/"public.json")
    changed = sorted(k for k in set(candidate)|set(baseline) if candidate.get(k)!=baseline.get(k))
    clean = details["execution"]=="completed"
    gate = clean and details["smoke"]=="passed" and (item["arm"]=="B" or delta["status"]=="passed")
    first = (run/"run.json").stat().st_mtime
    last = (run/"summary.json").stat().st_mtime
    # 恢复等待不并入修复耗时，用持久化运行起止时间近似原计时器。
    row = dict(**item, **info, **details, **fp, changed=changed, public=delta["status"], reason=grade["receipt"]["reason"],
               checks=grade["receipt"]["checks"],valid=valid,correct=correct,delivered=clean and correct,gate=gate,
               supported=gate and correct,automatic=not info["manual"] and clean and correct,simulation=False,
               grade_sha=r.digest(data/"grade.json"),public_sha=r.digest(data/"public.json"),public_recovered=True,
               elapsed=max(0,last-first),preparation=max(0,first-r.read(folder/"started.json")["at"]),
               grading=grade["seconds"]+time.monotonic()-start)
    r.put(folder/"result.json",row)
    print("public_recovered",index,details["wire"],row["ledger_sha"])


if __name__=="__main__":
    with FileLock(str(u.HOME/"dispatch.lock"),timeout=0):
        asyncio.run(resume(int(sys.argv[1])))

