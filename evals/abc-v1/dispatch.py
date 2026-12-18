"""48 次单项筛选的签发、调度、计量和事后验真。共享原子工作进程，禁止重复调用。"""

from concurrent.futures import ThreadPoolExecutor, wait
from itertools import groupby
from pathlib import Path
import sys
import time
import traceback

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b

d = r.shared("dispatch")  # 仅在本模块实例中接入新日程，旧研究文件和网页保持不变。
r.require(d.b is b and d.r is r and d.receipts.r is r and d.PUBLIC.parent == r.HERE and
          d.materials.prepare_image is r.prepare_image and r.images.DATA.parent == r.HOME, "调度模块未隔离")


def check_records(data, plan):
    """用本次 plan 核验公告 data，解封前只接受计数，解封后校验精确顺序、分母、计量和评分关系。"""
    r.require(data.protocol == r.digest(r.PLAN) and plan["study"] == r.STUDY and data.requested == r.MODEL
              and data.max_trials == 48 and data.max_calls == 2880 and data.calls <= 2880
              and data.archives == r.read(r.HERE / "seal.json")["archives"]
              and data.active in (None, r.PHASE) and len(data.batches) == 1, "公告身份异常")
    detail, slots = r.design(r.PHASE, r.ARMS, plan["cases"])
    batch, = data.batches
    r.require(batch.model_dump(exclude={"started", "finished"}) == detail and
              batch.finished <= batch.started == data.started <= 48 and data.started <= data.calls <= data.started * 60,
              "公告计数异常")
    if not data.unsealed:
        r.require(not data.trials and data.state != "complete", "禁止提前解封")
        return
    r.require(data.state == "complete" and data.active is None and batch.finished == 48
              and len(data.trials) == len({t.report for t in data.trials}) == 48
              and sum(t.calls for t in data.trials) == data.calls, "解封结果不完整")
    for t, s in zip(data.trials, slots, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == (r.PHASE, s["case"], s["arm"], 1)
                  and t.calls <= 60 and t.tools <= 40 and t.verified is not None and (not t.verified or t.patch)
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid)
                  and sum(t.responses.values()) <= t.calls and (t.cached is None) == (t.uncached is None)
                  and (t.cached or 0) + (t.uncached or 0) <= t.tokens, "回执身份、计量或评分异常")


d.check_records = check_records
d.BLIND = {r.PHASE}  # 所有结果保留到同一个解封点，避免开发期根据部分成绩改机制。


def schedule():
    """从签发件重建唯一日程，验证归档、驱动、试次目录及所有未结束的发送记录。"""
    specs = d.schedule()
    r.require(tuple(specs) == r.PHASES and b.load_batch(r.PHASE) == specs[r.PHASE], "登记日程变化")
    spec = specs[r.PHASE]
    for stamp in spec["driver"].values():
        r.require(r.digest(r.HOME / "drivers" / stamp) == stamp, "驱动原件已变化")
    for arm, digest in spec["digests"].items():
        r.mount(arm, digest)
    runs = {s["run"] for s in spec["slots"]}
    r.require(len(runs) == 48 and all(p.name in runs for p in r.TRIALS.glob("*")), "试次目录不符")
    return specs


def verify_item(item, spec):
    """核验普通 item 在 spec 中的原件、真实发送、候选运行身份及官方判分，不进行额外评分。"""
    slot = r.TRIALS / item["run"]
    saved = r.read(slot / "result.json")
    worker = r.read(slot / "worker.json")
    protocol = r.read(slot / "r/.evaluations" / worker["id"] / "protocol.json")
    profile = protocol["context_profiles"][item["arm"]]
    r.require(worker["mode"] == "https_counted" and worker["snapshot"] == spec["digests"][item["arm"]]
              and profile["compression"] == "hybrid" and profile["root_handoff"] and profile["budget_projection"]
              and saved == d.receipts.collect(item, spec) and d.count_sent(slot) == saved["public"]["calls"],
              "原始执行、计量或评分无法重建")
    return saved["public"]


def verify_all(spec):
    """收齐单项 spec 的全部试次后核验原件，返回可与已发布结果逐条比较的脱敏列表。"""
    r.require(all((r.TRIALS / s["run"] / "result.json").is_file() for s in spec["slots"]), "尚未全部终结")
    return [verify_item(s, spec) for s in spec["slots"]]


def check_rate(spec, last):
    """按 spec 中真实日程相邻的两项复核限流，last 是刚结束的尾序号，排除并行结束顺序的影响。"""
    recent = spec["slots"][max(0, last - 1):last + 1]
    r.require(len(recent) < 2 or not all(
        r.read(r.TRIALS / item["run"] / "result.json")["net"]["statuses"][-1:] == [429] for item in recent
    ), "相邻两项限流")


def run_case(specs, group, secret):
    """为 specs 中一题的 group 按登记执行双进程批次，secret 仅经匿名管道发送，不写入文件。"""
    spec = specs[r.PHASE]
    key = group[0][1]["case"]
    todo = [(i, s) for i, s in group if not (r.TRIALS / s["run"] / "result.json").exists()]
    if not todo:
        return
    d.boundary(specs, r.PHASE)
    queued = time.time()
    r.prepare_image(key)
    prepared = time.time()
    # 下载可能临时增加宿主页文件。若此时触线，保留该题已登记镜像，释放下载占用后再继续。
    d.boundary(specs, r.PHASE)
    try:
        with ThreadPoolExecutor(max_workers=b.JOBS) as pool:
            for _, pair in groupby(todo, key=pair_number):
                d.boundary(specs, r.PHASE)
                jobs = []
                for index, item in pair:
                    slot = r.TRIALS / item["run"]
                    if not (slot / "worker.json").exists():
                        r.require(not (slot / "requests.jsonl").exists(), "已发单但未收齐原件，禁止重复发送")
                        r.store(slot / f"queue-{time.time_ns()}.json",
                                dict(queued=queued, image_ready=prepared, dispatched=time.time()))
                    jobs.append(pool.submit(d.run_worker, spec, index, secret))
                while wait(jobs, timeout=10).not_done:
                    d.publish(specs, "paused" if b.MANUAL.exists() else "running", r.PHASE)
                for job in jobs:
                    job.result()
                check_rate(spec, index // b.JOBS * b.JOBS + b.JOBS - 1)
                print("started/calls", *d.publish(specs, "running", r.PHASE), flush=True)
    finally:
        r.prepare_image(key, release=True)


def pair_number(indexed):
    """从 indexed 取原始日程序号计算双进程批次，恢复时不跨越既定搭档。"""
    return indexed[0] // b.JOBS


def case_id(indexed):
    """从编号后的 indexed 试次中获取题号，供同题共享单份镜像。"""
    return indexed[1]["case"]


def launch(specs):
    """核对 specs 的既有发送与暂停状态，按原顺序只启动未完成项。任何异常写安全锁并停止。"""
    b.check_health()
    spec = specs[r.PHASE]
    r.require(r.read(d.PUBLIC)["state"] != "complete", "本研究已结案")
    for item in spec["slots"]:
        slot = r.TRIALS / item["run"]
        if (slot / "result.json").exists():
            verify_item(item, spec)
        else:
            r.require(not (slot / "requests.jsonl").exists() or (slot / "worker.json").is_file(),
                      "存在未终结的已发单试次")
    secret = sys.stdin.buffer.read().strip()
    r.require(secret, "原连接不可用")
    try:
        print("start", *d.publish(specs, "running", r.PHASE), flush=True)
        for _, group in groupby(enumerate(spec["slots"]), key=case_id):
            run_case(specs, list(group), secret)
        print("ready", *d.publish(specs, "ready"), flush=True)
    except BaseException:
        b.SAFETY.touch()
        d.publish(specs, "stopped", r.PHASE)
        raise
    finally:
        del secret


def main(action):
    """action 仅允许签发、运行、终态解封与离线复核。同一日程操作受进程互斥锁保护。"""
    with FileLock(str(d.LOCK), timeout=0):
        if action == "seal":
            print("registered", b.seal())
            print("sealed", *d.publish(schedule(), "ready"))
        elif action == r.PHASE:
            launch(schedule())
        elif action in ("unseal", "verify"):
            specs = schedule()
            pub = d.Publication.model_validate(r.read(d.PUBLIC))
            check_records(pub, r.read(r.PLAN))
            r.require(not b.SAFETY.exists() and not b.MANUAL.exists() and pub.batches[0].finished == 48,
                      "暂停或尚未完整终结")
            rows = verify_all(specs[r.PHASE])
            if action == "unseal":
                r.require(not pub.unsealed and pub.state == "ready", "不可提前或重复发布")
                print("complete", *d.publish(specs, "complete", unseal=True))
            else:
                r.require(pub.unsealed and [t.model_dump() for t in pub.trials] == rows, "公告与原件不符")
                print("verified", pub.started, pub.calls)
        else:
            raise ValueError("未知指令")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except BaseException as exc:
        print("stopped", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-8:]], flush=True)
        raise SystemExit(2) from None

