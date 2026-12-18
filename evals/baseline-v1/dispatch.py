"""独立正式评测调度。共用单次发单与原始评分边界，结果全部终结并复核后才可解封。"""

from collections import defaultdict
from datetime import datetime
from itertools import groupby
from pathlib import Path
import sys
import traceback

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b

d = r.shared("dispatch")  # 复用原子账本、子进程、镜像生命周期和封存发布。
r.require(d.b is b and d.r is r and d.receipts.r is r and d.PUBLIC.parent == r.HERE
          and d.materials.DATA.parent == r.HOME and d.BLIND == set(r.PHASES), "宿主绑定不符")


def check_records(data, plan):
    """将 data 对照本次双臂加单臂 plan 核验。结果封存期只容许无逐题数据的公告。"""
    r.require(data.protocol == r.digest(r.PLAN) and plan["study"] == r.STUDY and
              data.archives == {"H0": r.BASE} and data.requested == r.MODEL and
              data.max_trials == 84 and data.max_calls == 5040 and
              data.started == sum(row.started for row in data.batches) <= 84 and data.calls <= 5040
              and tuple(row.id for row in data.batches) == r.PHASES and
              (data.active is None or data.active in r.PHASES), "协议或总量越界")
    grouped = defaultdict(list)
    for batch in data.batches:
        detail, slots = r.design(batch.id, r.ARMS[batch.id], plan["cases"])
        r.require(batch.model_dump(exclude={"started", "finished"}) == detail
                  and batch.finished <= batch.started <= len(slots), "批次计量异常")
    r.require(not data.batches[1].started or data.batches[0].finished == 72, "工单提前开始")
    if not data.unsealed:
        r.require(not data.trials and data.state != "complete", "禁止提前解封")
        return grouped
    r.require(data.state == "complete" and data.started == 84 and data.active is None
              and sum(row.finished for row in data.batches) == 84
              and len(data.trials) == len({x.report for x in data.trials}) == 84
              and sum(x.calls for x in data.trials) == data.calls, "不能解封未收齐的结果")
    expected = [(s["batch"], s["case"], s["arm"], s["repeat"]) for p in r.PHASES
                for s in r.design(p, r.ARMS[p], plan["cases"])[1]]
    for t, key in zip(data.trials, expected, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == key and 1 <= t.calls <= 60 and t.tools <= 40
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid)
                  and (t.verified is None) == (t.arm == "M" or t.batch == "tickets")
                  and (not t.verified or t.patch) and sum(t.responses.values()) <= t.calls
                  and (t.cached is None) == (t.uncached is None) and (t.cached or 0) + (t.uncached or 0) <= t.tokens,
                  "试次身份、用量或质量不一致")
        grouped[t.batch].append(t)
    return grouped


def blocked_request(item, spec, row, net):
    """核对并发鉴权中断时 item 的最后意图。仅当 spec 同题另一臂已有拒绝，且 row 与 net 严格相差一次时登记。"""
    r.require(item["batch"] == "formal" and item["arm"] == "H0" and row["stop_reason"] == "internal_error"
              and row["model_calls"] == row["http_attempts"] == net["calls"] + 1 and not row["usage_complete"]
              and net["statuses"] == [200] * net["calls"], "不可解释的发送数差异")
    mate, = [s for s in spec["slots"] if s["case"] == item["case"] and s["repeat"] == item["repeat"] and s["arm"] == "M"]
    other = r.TRIALS / mate["run"] / "requests.jsonl"
    headers = [x for x in d.receipts.events(other) if "status" in x]
    log = list(d.receipts.events(r.TRIALS / item["run"] / "r" / item["run"] / "events.jsonl"))
    attempts = [i for i, e in enumerate(log) if e["type"] == "model_http_attempt"]
    last, error = log[attempts[-1]:attempts[-1]+2]
    marker = r.HOME / ("blocked-" + item["run"] + ".json")
    if marker.exists():
        birth = r.read(marker)["safety_created"]
    else:
        birth = b.SAFETY.stat().st_birthtime
    r.require(headers[-1]["status"] in (401, 403) and len(attempts) == row["http_attempts"]
              and last["payload"]["model_turn"] == row["model_calls"] and error["type"] == "runtime_error"
              and error["payload"]["error_type"] == "ValueError"
              and headers[-1]["at"] <= birth <= datetime.fromisoformat(last["time_utc"]).timestamp(),
              "最后发送缺少同题停机证据")
    r.store(marker, dict(run=item["run"], peer=mate["run"], safety_created=birth, ledger=r.digest(other)))
    net["blocked_before_send"] = 1


# 仅在本进程绑定新协议的发布校验与并发异常核验，不改变模型循环、提交和成绩定义。
d.check_records = check_records
d.receipts.check_interruption = blocked_request


def schedule():
    """重建日程并校验两个批次、共用执行器及原始驱动，返回全部已登记槽位。"""
    specs = d.schedule()
    r.require(tuple(specs) == r.PHASES and all(b.load_batch(p) == specs[p] for p in r.PHASES), "缺少正式登记")
    r.require(all(r.digest(r.HOME / "drivers" / stamp) == stamp for stamp in b.drivers().values()), "驱动归档漂移")
    r.mount("H0", r.BASE)
    return specs


def validate_all(specs):
    """核验全部 specs 的真实发单、执行器和评分原件，缺一个终态就禁止打印结果。"""
    r.require(all((r.TRIALS / s["run"] / "result.json").is_file() for sp in specs.values() for s in sp["slots"]),
              "尚有试次未收齐")
    for spec in specs.values():
        for item in spec["slots"]:
            slot = r.TRIALS / item["run"]
            saved = r.read(slot / "result.json")
            r.require(r.read(slot / "worker.json")["mode"] == "https_counted"
                      and saved == d.receipts.collect(item, spec) and d.count_sent(slot) == saved["public"]["calls"],
                      "逐次原始证据交叉校验失败")


def launch(phase, specs):
    """使用匿名管道向 phase 的预登记题组发单。specs 是经过复核的日程，重复执行时只跳过终结项。"""
    b.check_health()
    spec = specs[phase]
    todo = [(i, s) for i, s in enumerate(spec["slots"]) if not (r.TRIALS / s["run"] / "result.json").exists()]
    r.require(todo and r.read(d.PUBLIC)["state"] != "complete", "本阶段已完成")
    b.require_turn(phase, todo[0][0])
    secret = sys.stdin.buffer.read().strip()
    r.require(bool(secret), "原连接不可用")
    try:
        print(phase, "start", *d.publish(specs, "running", phase), flush=True)

        def group_key(pair):
            """从序号和试次 pair 提取题组键，保证同一题同轮使用同一镜像。"""
            return pair[1]["repeat"], pair[1]["case"]

        for _, group in groupby(todo, group_key):
            d.run_group(specs, phase, list(group), secret)
        r.require(all((r.TRIALS / s["run"] / "result.json").is_file() for s in spec["slots"]), "待核对终态")
        print(phase, "end", *d.publish(specs, "ready"), flush=True)
    except BaseException:
        b.SAFETY.touch()
        d.publish(specs, "stopped", phase)
        raise
    finally:
        del secret


def main(action):
    """处理 action 登记、指定阶段运行或统一解封，禁止自动改阶段及通过命令行传参设置模型。"""
    if action == "seal":
        print(b.seal())
        print("sealed", *d.publish(schedule(), "ready"))
    elif action in r.PHASES:
        launch(action, schedule())
    elif action in ("unseal", "verify"):
        specs = schedule()
        pub = d.Publication.model_validate(r.read(d.PUBLIC))
        check_records(pub, r.read(r.PLAN))
        r.require(not b.SAFETY.exists() and pub.started == 84 and sum(x.finished for x in pub.batches) == 84,
                  "安全锁或不完整日程")
        validate_all(specs)
        if action == "unseal":
            r.require(not pub.unsealed and pub.state == "ready", "不在可解封状态")
            print("complete", *d.publish(specs, "complete", unseal=True))
        else:
            r.require(pub.unsealed and [t.model_dump() for t in pub.trials] ==
                      [r.read(r.TRIALS / s["run"] / "result.json")["public"]
                       for sp in specs.values() for s in sp["slots"]], "公告与正式回执不同")
            print("verified", pub.started, pub.calls)
    else:
        raise ValueError("未知操作")


if __name__ == "__main__":
    with FileLock(str(d.LOCK), timeout=0):
        try:
            main(sys.argv[1])
        except BaseException as exc:
            print("stopped", type(exc).__name__,
                  [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-7:]], flush=True)
            raise SystemExit(2) from None

