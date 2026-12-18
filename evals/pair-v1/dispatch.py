"""单一 32 次试验的签发、进度、终态核对与解封。除 pair 动作外均无真实模型调用。"""

from pathlib import Path
import sys
import time
import traceback

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b

pilot = r.previous("dispatch")  # 保留单项对照的凭据、证据重建、同题镜像回收和暂停处理。
d = pilot.d  # 此进程独占的调度器模块实例。
d.BLIND = {r.PHASE}
run_original = d.run_worker  # 已封存的单次执行和官方评分。
check_item = pilot.verify_item  # 已封存的单试次原件校验。


def check_records(data, plan):
    """校验公告 data 与签发 plan 的身份、硬上限、启动数及解封顺序，异常立即停止。"""
    seal = r.read(r.HERE / "seal.json")
    detail, slots = r.design(r.PHASE, r.ARMS, plan["cases"])
    batch, = data.batches
    r.require(data.protocol == seal["protocol"] == r.digest(r.PLAN) and data.archives == r.ARCHIVES
              and plan["study"] == r.STUDY and data.active in (None, r.PHASE) and data.requested == r.MODEL
              and batch.model_dump(exclude={"started", "finished"}) == detail
              and data.max_trials == 32 and data.max_calls == 1920
              and batch.finished <= batch.started == data.started <= 32
              and data.started <= data.calls <= 60 * data.started, "公告或计量越界")
    if not data.unsealed:
        r.require(not data.trials and data.state != "complete", "禁止提前发布")
        return
    r.require(data.state == "complete" and data.active is None and batch.finished == 32
              and len(data.trials) == len({t.report for t in data.trials}) == 32
              and sum(t.calls for t in data.trials) == data.calls, "终态回执不完整")
    for t, s in zip(data.trials, slots, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == (r.PHASE, s["case"], s["arm"], s["repeat"])
                  and t.calls <= 60 and t.tools <= 40 and t.verified is not None and (not t.verified or t.patch)
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid and t.patch)
                  and sum(t.responses.values()) <= t.calls and (t.cached is None) == (t.uncached is None)
                  and (t.cached or 0) + (t.uncached or 0) <= t.tokens, "回执身份或计量不符")


def checked(item, spec):
    """按日程 spec 复核 item 执行原件、证书及提示摘要，返回脱敏试次结果。"""
    row = check_item(item, spec)
    slot = r.TRIALS / item["run"]
    hints = slot / "feedback.jsonl"
    r.require(r.read(slot / "worker.json")["feedback_sha256"] == (r.digest(hints) if hints.exists() else None)
              and r.read(slot / "progress.json")["certificate"] == r.read(r.HERE / "seal.json")["certificates"][item["case"]],
              "证书或提示计量变化")
    return row


def ordered(spec, index, secret):
    """按 spec 使偶数序号先进入真实请求，再准入同对的下一项。secret 始终只走匿名管道。"""
    try:
        if index % b.JOBS:
            previous = r.TRIALS / spec["slots"][index-1]["run"]
            deadline = time.monotonic() + 1200
            while not d.count_sent(previous):
                b.check_health()
                r.require(time.monotonic() < deadline, "前项未发单")
                time.sleep(0.25)
        return run_original(spec, index, secret)
    except BaseException:
        b.SAFETY.touch()
        raise


d.check_records = check_records
d.run_worker = ordered
pilot.verify_item = checked


def schedule():
    """重验单一批次及全部执行依赖，返回已签发日程，额外目录不能进入重启逻辑。"""
    specs = d.schedule()
    spec = b.load_batch(r.PHASE)
    runs = {s["run"] for s in spec["slots"]}
    r.require(specs == {r.PHASE: spec} and len(runs) == 32 and all(p.name in runs for p in r.TRIALS.glob("*")),
              "日程或目录越界")
    for stamp in spec["driver"].values():
        r.require(r.digest(r.HOME / "drivers" / stamp) == stamp, "驱动备份漂移")
    for arm, stamp in r.ARCHIVES.items():
        r.mount(arm, stamp)
    for key, expected in r.read(r.HERE / "seal.json")["certificates"].items():
        r.require(r.digest(r.materials.preflight_folder(key) / "preflight-certificate.json") == expected, "证书变化")
    return specs


def main(action):
    """按 action 签发、运行、显式解封或核验，互斥执行，未完成时不读出质量分数。"""
    with FileLock(str(r.HOME / "dispatch.lock"), timeout=0):
        if action == "seal":
            print("registered", b.seal())
            print("ready", *d.publish(schedule(), "ready"))
            return
        specs = schedule()
        spec = specs[r.PHASE]
        pub = d.Publication.model_validate(r.read(d.PUBLIC))
        check_records(pub, r.read(r.PLAN))
        if action == r.PHASE:
            pilot.launch(specs)
            return
        r.require(action in ("unseal", "verify") and not b.SAFETY.exists() and not b.MANUAL.exists()
                  and pub.batches[0].finished == 32, "未全部完成或暂停")
        rows = pilot.verify_all(spec)
        starts = [next(x["at"] for x in d.receipts.events(r.TRIALS / s["run"] / "requests.jsonl")
                       if x.get("started")) for s in spec["slots"]]
        r.require(starts == sorted(starts), "实际首请求顺序不符")
        if action == "unseal":
            r.require(not pub.unsealed and pub.state == "ready", "不得重复解封")
            d.publish(specs, "complete", unseal=True)
            pub = d.Publication.model_validate(r.read(d.PUBLIC))
        r.require(pub.unsealed and [t.model_dump() for t in pub.trials] == rows, "公布与原始回执不符")
        r.store(r.HOME / "verified.json", dict(publication=r.digest(d.PUBLIC), count=pub.started, calls=pub.calls))
        print("verified", pub.started, pub.calls)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except BaseException as exc:
        print("stopped", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-8:]], flush=True)
        raise SystemExit(2) from None
