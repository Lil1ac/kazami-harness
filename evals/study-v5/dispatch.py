"""研究调度。按封存次序启动子进程，已发出请求的槽位只能复核，不能再次推理。"""

from concurrent.futures import ThreadPoolExecutor, wait
from itertools import groupby
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from uuid import uuid4

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batches as b
import materials
import registry as r
import receipts
from agent_harness.evaluation.study_versions import BLIND, Publication, check_records

PUBLIC = r.HERE / "published.json"  # 工作台只可读取严格校验的脱敏公告。
LOCK = r.HOME / "dispatch.lock"  # 同一研究只能有一个调度器，进程崩溃后由系统释放文件锁。


def schedule():
    """从所有登记批次生成槽位索引；即使重启也检查所有已开始试次受硬上限约束。"""
    specs = {}
    runs = set()
    for phase in r.PHASES:
        if not b.spec_path(phase).exists():
            continue
        spec = r.read(b.spec_path(phase))
        details, slots = r.design(phase, spec["details"]["arms"], r.read(r.PLAN)["cases"])
        r.require(spec["details"] == details and spec["slots"] == slots
                  and spec["protocol"] == r.digest(r.PLAN), "批次日程漂移")
        specs[phase] = spec
        runs.update(x["run"] for x in slots)
    r.require(sum(len(s["slots"]) for s in specs.values()) == len(runs) <= sum(r.CAPS.values())
              and all(p.parent.name in runs for p in r.TRIALS.glob("*/requests.jsonl")), "未登记或重复的真实试次")
    return specs


def count_sent(slot):
    """返回 slot 持久化的生成请求数。仅允许忽略正在追加的末尾半行，收齐后由独立核验器复核。"""
    path = slot / "requests.jsonl"
    if not path.exists():
        return 0
    lines = path.read_bytes().split(b"\n")[:-1]
    starts = [row["n"] for row in map(json.loads, lines) if row.get("started")]
    r.require(starts == list(range(1, len(starts) + 1)) and len(starts) <= 60, "生成请求序号或上限无效")
    return len(starts)


def publish(specs, state, active=None, *, unseal=False):
    """由登记 specs 和真实回执发布 state、活动批次 active。unseal 仅允许所有盲测均已终结时显式指定。"""
    plan = r.read(r.PLAN)
    data = dict(protocol=r.digest(r.PLAN), requested=r.MODEL, state=state, unsealed=unseal, active=active,
                max_trials=plan["max_trials"], max_calls=plan["max_calls"], calls=0, started=0,
                archives={}, batches=[], trials=[])
    if unseal:
        r.require(BLIND <= specs.keys() and state == "complete", "盲测尚未全部提交")
    for phase, spec in specs.items():
        data["archives"].update(spec["digests"])
        batch = dict(spec["details"], started=0, finished=0)
        for item in spec["slots"]:
            slot = r.TRIALS / item["run"]
            path = slot / "result.json"
            done = path.is_file()
            if done:
                result = r.read(path)
                calls = result["net"]["calls"]
                row = result["public"]
                r.require(result["run"] == item["run"] and row["calls"] == calls
                          and all(row[k] == item[k] for k in ("case", "arm", "repeat", "batch")), "回执错位")
                if phase not in BLIND or unseal:
                    data["trials"].append(row)
                batch["finished"] += 1
            else:
                calls = count_sent(slot)
            batch["started"] += int(calls > 0)
            data["calls"] += calls
        if state == "complete":
            r.require(batch["finished"] == len(spec["slots"]), "仍有待处理槽位")
        data["started"] += batch["started"]
        data["batches"].append(batch)
    check_records(Publication.model_validate(data), plan)
    r.store(PUBLIC, data, replace=True)
    return data["started"], data["calls"]


def boundary(specs, phase):
    """每次发单前重验 phase，人工暂停只等待下一试次，安全停机直接返回异常。"""
    while b.MANUAL.exists() and not b.SAFETY.exists():
        publish(specs, "paused", phase)
        time.sleep(5)
    b.check_health()
    r.require(b.load_batch(phase) == specs[phase], "阶段登记被修改")


def run_worker(spec, index, secret):
    """按 spec 从索引 index 执行一次。仅向子进程匿名管道写 secret，重启时允许复核已有原件。"""
    item = spec["slots"][index]
    slot = r.TRIALS / item["run"]
    slot.mkdir(exist_ok=True, parents=True)
    result = slot / "result.json"
    if result.exists():
        return
    if not (slot / "worker.json").is_file():
        b.check_health()
        r.require(not (slot / "requests.jsonl").exists(), "已进入推理，需恢复原件")
        env = {k: os.environ[k] for k in ("SystemRoot", "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC",
                                        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "ProgramFiles",
                                        "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS") if k in os.environ}
        temp = slot / "tmp"
        temp.mkdir(exist_ok=True)
        env.update(TMP=str(temp), TEMP=str(temp), MSWEA_SILENT_STARTUP="1",
                   MSWEA_GLOBAL_CONFIG_DIR=str(slot / "mini"), PYTHONDONTWRITEBYTECODE="1")
        start = time.time()
        with (slot / ("driver-" + uuid4().hex + ".log")).open("xb") as log:
            proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-u", str(r.HERE / "worker.py"),
                                   item["batch"], str(index)], cwd=r.ROOT, env=env, input=secret, stdout=log,
                                  stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        r.store(slot / ("process-" + uuid4().hex + ".json"),
                dict(start=start, end=time.time(), exit=proc.returncode))
        r.require(proc.returncode == 0, "试次执行异常")
    saved = receipts.collect(item, spec)
    r.store(result, saved)
    statuses = saved["net"]["statuses"]
    r.require(not set(statuses) & {401, 403} and [429, 429] != statuses[-2:], "鉴权或持续限流")
    if statuses[-1:] == [429]:
        # 一次限流可能直接终止该试次。并发线程间也要识别两个连续以限流结束的已启动试次。
        for earlier in reversed(spec["slots"][:index]):
            previous = r.TRIALS / earlier["run"] / "result.json"
            if previous.is_file():
                r.require(r.read(previous)["net"]["statuses"][-1:] != [429], "连续试次限流")
                break
    r.require(saved["public"]["stop"] not in ("mini_adapter_error", "internal_error", "tool_internal_error",
              "cleanup_unconfirmed", "repository_environment_error", "budget_checkpoint_error"),
              "执行器或环境异常")
    r.require(saved["stats"].get("grade") not in ("error", "unavailable", "infrastructure_error"),
              "需复核独立评分环境")


def run_group(specs, phase, group, secret):
    """按相同题目、相同轮次的 group 共用一个镜像，最多同时执行已登记并发数，全部退出再回收。"""
    spec = specs[phase]
    todo = [(i, x) for i, x in group if not (r.TRIALS / x["run"] / "result.json").exists()]
    if not todo:
        return
    key = todo[0][1]["case"]
    boundary(specs, phase)
    queued = time.time()
    if phase != "tickets":
        materials.prepare_image(key)
    prepared = time.time()
    try:
        with ThreadPoolExecutor(max_workers=spec["jobs"]) as pool:
            for first in range(0, len(todo), spec["jobs"]):
                boundary(specs, phase)
                futures = []
                for index, item in todo[first:first + spec["jobs"]]:
                    slot = r.TRIALS / item["run"]
                    r.store(slot / ("queue-" + uuid4().hex + ".json"),
                            dict(queued=queued, image_ready=prepared, dispatched=time.time()))
                    futures.append(pool.submit(run_worker, spec, index, secret))
                while wait(futures, timeout=10).not_done:
                    publish(specs, "paused" if b.MANUAL.exists() else "running", phase)
                for future in futures:
                    future.result()
                print(phase, "started/calls", *publish(specs, "running", phase), flush=True)
    finally:
        if phase != "tickets":
            materials.prepare_image(key, release=True)


def dispatch(phase):
    """执行已登记的 phase 或只发布收尾公告。安全异常保留现场并锁定派发，无隐式重试。"""
    b.validate_plan()
    specs = schedule()
    if phase in ("unseal", "finish"):
        r.require(phase == "unseal" or not BLIND.intersection(specs), "必须按盲测条件解封")
        print("complete", *publish(specs, "complete", unseal=phase == "unseal"))
        return
    r.require(phase in specs and phase == list(specs)[-1] and not b.SAFETY.exists(), "当前批次不可启动")
    r.require(not PUBLIC.exists() or r.read(PUBLIC)["state"] != "complete", "研究已结案")
    secret = sys.stdin.buffer.read().strip()
    r.require(bool(secret), "未绑定模型")
    try:
        print(phase, "start", *publish(specs, "running", phase), flush=True)
        slots = specs[phase]["slots"]
        # 轮次先于题目分组，保证正式首试全部完成后才进入重复阶段。
        def identity(pair):
            """从枚举的 pair 取重复序号和题号作为并发边界。"""
            return pair[1]["repeat"], pair[1]["case"]

        for _, group in groupby(enumerate(slots), identity):
            run_group(specs, phase, list(group), secret)
        print(phase, "end", *publish(specs, "ready"), flush=True)
    except BaseException as exc:
        b.SAFETY.touch()
        publish(specs, "stopped", phase)
        print(phase, type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-6:]], flush=True)
        raise SystemExit(2) from None


if __name__ == "__main__":
    with FileLock(str(LOCK), timeout=0):
        dispatch(sys.argv[1])
