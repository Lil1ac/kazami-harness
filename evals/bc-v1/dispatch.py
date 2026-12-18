"""先复验 C，再比较四组。沿用上批同题调度、镜像回收、连接计量与官方判分，不启用额外请求。"""

from pathlib import Path
import sys
import traceback
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b

pilot = r.previous("dispatch")  # 独立加载上批双进程调度，使用本次登记和安全锁。
d = pilot.d  # 固定单试次宿主和终态原件重建。
d.BLIND = set(r.PHASES)  # 两阶段分别封存，解封时缩小到当前阶段。


def check_records(data, plan):
    """按 plan 核对 data 的组别、额度与终态。完成之前只接受计数，禁止预先发布试次。"""
    phase = plan["phase"]
    count = r.CAPS[phase]
    seal = r.read(r.HERE / phase / "seal.json")
    r.require(data.protocol == seal["protocol"] == r.digest(r.HOME / phase / "plan.json")
              and plan["study"] == r.STUDY and data.requested == r.MODEL and data.archives == seal["archives"]
              and data.max_trials == count and data.max_calls == count * 60 and data.active in (None, phase),
              "公告身份或预算不符")
    batch, = data.batches
    detail, slots = r.design(phase, r.ARMS[phase], plan["cases"])
    r.require(batch.model_dump(exclude={"started", "finished"}) == detail and
              batch.finished <= batch.started == data.started <= count and data.started <= data.calls <= data.started * 60,
              "公告计数异常")
    if not data.unsealed:
        r.require(not data.trials and data.state != "complete", "禁止提前发布结果")
        return
    r.require(data.state == "complete" and data.active is None and batch.finished == count
              and len(data.trials) == len({t.report for t in data.trials}) == count
              and sum(t.calls for t in data.trials) == data.calls, "解封回执或计量不完整")
    for t, s in zip(data.trials, slots, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == (phase, s["case"], s["arm"], 1)
                  and t.calls <= 60 and t.tools <= 40 and t.verified is not None and (not t.verified or t.patch)
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid and t.patch)
                  and sum(t.responses.values()) <= t.calls and (t.cached is None) == (t.uncached is None)
                  and (t.cached or 0) + (t.uncached or 0) <= t.tokens, "回执身份、计量或评分异常")


d.check_records = check_records


def initial(phase):
    """为 phase 写入无任何结果的零计数公告，检查签发范围及发布模型。仅首次签发可用。"""
    spec = b.load_batch(phase)
    count = r.CAPS[phase]
    data = dict(protocol=spec["protocol"], requested=r.MODEL, state="ready", unsealed=False, active=None,
                max_trials=count, max_calls=count*60, calls=0, started=0, archives=spec["digests"],
                batches=[dict(spec["details"], started=0, finished=0)], trials=[])
    check_records(d.Publication.model_validate(data), r.read(r.HOME / phase / "plan.json"))
    r.store(r.HERE / phase / "published.json", data)


def schedule(phase):
    """校验两个日程注册及原件范围，返回仅含 phase 的当前日程，旧阶段无权启动新阶段进程。"""
    r.select_phase(phase)
    d.PUBLIC = r.HERE / phase / "published.json"
    d.BLIND = {phase}
    plans = {p: b.load_batch(p) for p in r.PHASES}
    runs = {t["run"] for spec in plans.values() for t in spec["slots"]}
    r.require(len(runs) == 72 and all(p.name in runs for p in r.TRIALS.glob("*")), "试次重复或越界")
    for stamp in plans[phase]["driver"].values():
        r.require(r.digest(r.HOME / "drivers" / stamp) == stamp, "驱动备份漂移")
    for name, stamp in plans[phase]["digests"].items():
        r.mount(name, stamp)
    return {phase: plans[phase]}


def verify(spec, pub):
    """从 spec 的原始记录核对解封公告 pub。第一阶段据此签发第二阶段前置证明，无额外模型调用。"""
    rows = pilot.verify_all(spec)
    r.require(pub.unsealed and [t.model_dump() for t in pub.trials] == rows, "公告与终态不符")
    r.store(r.HOME / r.PHASE / "verified.json", dict(publication=r.digest(d.PUBLIC), count=pub.started, calls=pub.calls))
    print("verified", r.PHASE, pub.started, pub.calls)


def main(action, phase=None):
    """仅接受一次 seal、指定阶段发单及阶段 unseal 或 verify。action 为发单时须由本地匿名管道传入凭据。"""
    with FileLock(str(r.HOME / "dispatch.lock"), timeout=0):
        if action == "seal":
            r.require(phase is None, "两段必须同时签发")
            print("registered", b.seal())
            for key in r.PHASES:
                initial(key)
            return
        run = action in r.PHASES and phase is None
        r.require(run or (action in ("unseal", "verify") and phase in r.PHASES), "未登记动作")
        phase = action if run else phase
        specs = schedule(phase)
        pub = d.Publication.model_validate_json(d.PUBLIC.read_bytes(), strict=True)
        check_records(pub, r.read(r.PLAN))
        if run:
            b.phase_gate(phase)
            if phase == "formal":
                r.require(not any((r.TRIALS / t["run"]).exists() for t in b.load_batch("combo")["slots"]),
                          "发现提前执行的组合试次")
            pilot.launch(specs)
            return
        r.require(not b.SAFETY.exists() and not b.MANUAL.exists() and pub.batches[0].finished == r.CAPS[phase],
                  "暂停中或尚未全部完成")
        if action == "unseal":
            r.require(not pub.unsealed and pub.state == "ready", "禁止重复或提前解封")
            pilot.verify_all(specs[phase])
            print("complete", phase, *d.publish(specs, "complete", unseal=True))
            pub = d.Publication.model_validate_json(d.PUBLIC.read_bytes(), strict=True)
            check_records(pub, r.read(r.PLAN))
        verify(specs[phase], pub)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except BaseException as exc:
        print("stopped", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-8:]], flush=True)
        raise SystemExit(2) from None

