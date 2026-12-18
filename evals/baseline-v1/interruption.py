"""核验第 17 个题组的主机中断原件。独立旁路只读旧检查点，没有推理、补丁生成或评分功能。"""

from collections import Counter
from pathlib import Path
import sys

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch as host
from dispatch import r, b, d

INCIDENT = r.HOME / "interruption.json"  # 签发后不可改写，包含两份中断证据的摘要。
MANIFEST = r.HOME / "interrupted-containers.json"  # 仅记录经挂载和退出状态核实的三个新增容器。
SEAL = "609bcaeea6fcdfa2d9478c47b7eaa820431c2da30aa8a0e1ed33438599fff4c1"  # 原 84 项日程与驱动。
# 仅接受事发时已落盘的两个运行号、实发次数、请求账本、事件或轨迹、未终结检查点。
FIXED = {
    "ff9a9ac3-83e4-5b46-aec7-7180638f414c": ("M", 31,
        "c3dd65ec2a8a44d4e3e37cc9614e6c834155e2be6e6b9de2e97ea2587ecd4ee0",
        "cbf621bd327d9fa48d0ccf51ff67f2d04b87eafde5984ab7323324edebc6060b",
        "87b2c7f8cdafb8c3ecdae5a4854aba3d3ec07791aefe2da7552cdaaedf196db0"),
    "401f13b0-2a5a-5494-9e11-d940f586e30e": ("H0", 32,
        "5562bf60c6861d680c2762bc65a3cbfe5fe69582e9c9bd5fc15e1fb0540dbc0c",
        "05f54edb37688670aba2eec8f8d65f133ababfc98e8281396c702fe9e9df2116",
        "695a0193eff90d86c6436513836696f3d3c5c1ebe06bbebc94df5d3f1b28e3ab"),
}


def interrupted(item):
    """从已登记的中断项 item 重建只含有证下限的记录。若有最终产物、形态漂移或计数冲突则拒绝。"""
    run = item["run"]
    arm, calls, wire_sha, trace_sha, report_sha = FIXED[run]
    slot = r.TRIALS / run
    pointer = r.read(slot / "progress.json")
    directory = slot / "r/.evaluations" / pointer["id"]
    report = r.read(directory / "report.json")
    key = item["case"]
    env, _ = r.materials.material(key)
    config = r.read(directory / "protocol.json")["config"]
    pre, = report["preflight"]
    r.require(item["batch"] == "formal" and item["repeat"] == 1 and item["arm"] == arm
              and report["state"] == pointer["state"] == "incomplete" and not report["trials"]
              and report["id"] == pointer["id"] and report["environments"] == {key: env}
              and pre["baseline_valid"] and pre["workspace_verified"] and pre["reference"]["status"] == "passed"
              and pointer["certificate"] == r.digest(r.materials.preflight_folder(key) / "preflight-certificate.json")
              and config["requested_model"] == r.MODEL and config["provider"] == "custom-ecnu"
              and not config["memory"]["capture"] and not config["memory"]["use"]
              and all(config["limits"][k] == v for k, v in r.LIMITS.items()), "检查点身份或预检不符")
    r.require(not any(p.exists() for p in (slot / "worker.json", directory / (run + ".patch"),
              directory / "grades" / run / "official.json", slot / "r" / run / "summary.json")),
              "存在终态原件，禁止登记中断")
    net = d.receipts.network(slot)
    wire = list(d.receipts.events(slot / "requests.jsonl"))
    r.require(net["request_sha256"] == wire_sha and net["calls"] == calls and net["statuses"] == [200] * calls
              and r.digest(directory / "report.json") == report_sha, "传输或检查点变化")
    if arm == "M":
        trace = directory / (run + ".trajectory.json")
        log = r.read(trace)["messages"]
        responses = d.receipts.native_responses(log)
        name_key = "model"
        tools = sum(e["role"] == "tool" for e in log)
    else:
        trace = slot / "r" / run / "events.jsonl"
        log = list(d.receipts.events(trace))
        responses = [e["payload"] for e in log if e["type"] == "model_response"]
        name_key = "response_model"
        tools = sum(e["type"] == "tool_started" for e in log)
    r.require(r.digest(trace) == trace_sha and len(responses) == (30 if arm == "M" else 32)
              and tools == 35, "中断轨迹不符")
    models = dict(Counter(e[name_key] for e in responses if e.get(name_key)))
    usage = [e.get("usage") for e in responses]
    known = sum(u["total_tokens"] for u in usage if u and type(u.get("total_tokens")) is int)
    # 无终态计量交叉验证。时长仅从首个请求到末个响应头，工具数从落盘动作计，均按下限处理。
    lower = round(wire[-1]["at"] - wire[0]["at"], 3)
    public = d.receipts.Trial(batch="formal", case=key, arm=arm, repeat=1, report=pointer["id"],
        valid=False, resolved=False, delivered=False, verified=None if arm == "M" else False,
        stop="host_interrupted", calls=calls, reconnects=net["reconnects"], complete=False,
        tokens=known, tools=tools, seconds=lower, responses=models, patch=None)
    queue, = slot.glob("queue-*.json")
    stats = dict(grade="infrastructure_error", grade_reason="host_interrupted", status="incomplete",
                 source=r.BASE, trace_sha256=trace_sha, report_sha256=report_sha, tool_exhausted=False,
                 lower_bounds=["tokens", "tools", "seconds"], observed_responses=len(responses),
                 checkpoint_sha256=r.digest(slot / "progress.json"), protocol_sha256=r.digest(directory / "protocol.json"),
                 queue_sha256=r.digest(queue))
    return dict(run=run, public=public.model_dump(), stats=stats, net=net, raw_mode="host_interrupted")


def evidence(specs):
    """校验 specs 中两项的原始位置与容器清单，返回私有证据及独立中断回执。"""
    pair = specs["formal"]["slots"][32:34]
    r.require(r.digest(r.HERE / "seal.json") == SEAL and [t["run"] for t in pair] == list(FIXED)
              and pair[0]["case"] == pair[1]["case"] and r.digest(MANIFEST) ==
              "cba3b663017b60994b802d61434db9315b192e43c91284cd28d696807cdbcde6", "事故范围不符")
    records = {t["run"]: interrupted(t) for t in pair}
    incident = dict(approval="resume_50_only", seal=SEAL, protocol=r.digest(r.PLAN), driver=r.digest(Path(__file__)),
                    resources=r.digest(MANIFEST), started=34, calls=1007, records=records)
    return incident


def verify_normal(item, spec):
    """依据原核验器重建普通 item、核对所属 spec 和 HTTPS 计数。任何差异均阻止发布。"""
    folder = r.TRIALS / item["run"]
    saved = r.read(folder / "result.json")
    r.require(r.read(folder / "worker.json")["mode"] == "https_counted"
              and saved == d.receipts.collect(item, spec) and d.count_sent(folder) == saved["public"]["calls"],
              "非中断试次回执或真实发单不符")


def register(specs, incident):
    """在剩余 50 项尚未发送时验证 specs 的前 32 条，单独签发 incident 后登记两条不可评分终态。"""
    slots = [s for spec in specs.values() for s in spec["slots"]]
    sent = [s for s in slots if d.count_sent(r.TRIALS / s["run"])]
    r.require(sent == slots[:34] and sum(d.count_sent(r.TRIALS / s["run"]) for s in sent) == 1007
              and not any((r.TRIALS / s["run"]).exists() for s in slots[34:]), "不在事发边界")
    for item in slots[:32]:
        verify_normal(item, specs["formal"])
    r.store(INCIDENT, incident)
    for run, result in incident["records"].items():
        r.store(r.TRIALS / run / "result.json", result)
    print("registered", *d.publish(specs, "ready"), "remaining", len(slots) - len(sent))


def validate_all(specs):
    """用原核验流程检查 82 份普通回执，仅对获批两项重建无评分证据。全部收齐后才允许解封。"""
    incident = evidence(specs)
    r.require(incident == r.read(INCIDENT), "中断证据或核验器已变化")
    r.require(all((r.TRIALS / s["run"] / "result.json").is_file() for sp in specs.values() for s in sp["slots"]),
              "未全部收齐")
    normal = 0
    for spec in specs.values():
        for item in spec["slots"]:
            run = item["run"]
            if run in FIXED:
                r.require(r.read(r.TRIALS / run / "result.json") == incident["records"][run], "中断原件变化")
            else:
                verify_normal(item, spec)
                normal += 1
    r.require(normal == 82, "正常核验项数量异常")


def main(action):
    """执行 action 离线预检、中断登记、最终解封或复核。没有发单接口，共用原调度互斥锁。"""
    with FileLock(str(d.LOCK), timeout=0):
        specs = host.schedule()
        public = d.Publication.model_validate(r.read(d.PUBLIC))
        host.check_records(public, r.read(r.PLAN))
        r.require(not b.SAFETY.exists() and not b.MANUAL.exists(), "仍有暂停标记")
        if action in ("check", "register"):
            r.require(not public.unsealed and public.started == 34 and public.state in ("running", "ready"),
                      "不在登记窗口")
            incident = evidence(specs)
            if action == "register":
                register(specs, incident)
            else:
                print("attested", len(incident["records"]), "interrupted")
        elif action in ("unseal", "verify"):
            r.require(public.started == sum(x.finished for x in public.batches) == 84, "日程仍有未执行项")
            validate_all(specs)
            if action == "unseal":
                r.require(not public.unsealed and public.state == "ready", "不可重复解封")
                print("complete", *d.publish(specs, "complete", unseal=True))
            else:
                r.require(public.unsealed and [t.model_dump() for t in public.trials] ==
                          [r.read(r.TRIALS / s["run"] / "result.json")["public"]
                           for sp in specs.values() for s in sp["slots"]], "公告与全部回执不一致")
                print("verified", public.started, public.calls)
        else:
            raise ValueError("不支持的离线操作")


if __name__ == "__main__":
    main(sys.argv[1])

