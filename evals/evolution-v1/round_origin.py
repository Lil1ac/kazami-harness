"""只读核验首代九次正常开发执行和一次触碰保护路径的执行，不重发请求或重跑评分。"""

from uuid import NAMESPACE_URL, uuid5

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import profile
from agent_harness.evaluation.evolution.generator import inputs
from agent_harness.evaluation.evolution.runner import screen
from agent_harness.guidance import Strategy

from analysis import costs
from journal import billable, checked, receipts
import prepare
import roster as r
from study import evolution_state, history
import worker

OLD = r.HOME / "study-structured"  # 原研究在第五题候选执行后中断，原文件不得更改。
ARCHIVE = r.HOME / "before-round-recovery"  # 包含十份开发报告、执行记录、代码和截至中断时的账本。
MANIFEST = "c5063c3559e458bb7df767c6c3ab4e90300fe9c2ab408de2aec9a7f95474f831"  # 归档时逐文件核对的清单。
PROTOCOL = "c631893c91cd1368bb782b7c22a244ae656f746dd9038f829ba17a38cd64a277"  # 仅用于复算旧身份。
APPROVAL = "d7cf47590ff91f790768bc6a588509915373e8b3cc4c73a855ae0475cb85bd06"  # 不能作为新研究授权。
TOTAL = dict(calls=680, tokens=10901998, microcredits=259760832, seconds=7094.377,
             unresolved=0, reserved=0)  # 包含旧提议、首题 A 和第五题候选的逐笔结算，秒数取三位小数。


def _snapshot(plan, proof):
    """用冻结题单 plan 与先前的接续证明 proof 核验归档及原始证据，返回旧索引，不执行归档代码。"""
    index = ARCHIVE / "manifest.json"
    r.require(r.digest(index) == MANIFEST, "首代归档清单已变化")
    files = r.read(index)
    stamps = {}  # 仅原登记、研究脚本和宿主源码参与协议，当前修订代码不与旧代码混用。
    for name, expected in files.items():
        r.require(r.digest(ARCHIVE / name) == expected, "首代归档副本变化")
        if name.startswith((".runtime/", "output/")):
            r.require(r.digest(r.ROOT / name) == expected, "首代执行或题单原件变化")
        elif name.endswith(".py") or name == "evals/evolution-v1/preregistration.md":
            stamps[name] = expected
    previous = checked(OLD / "journal.json")
    approval = r.read(OLD / "approved-full.json")
    cfg = prepare.config().freeze_models().model_dump(mode="json")
    r.require(fingerprint([plan, cfg, stamps]) == previous["protocol"] == approval["protocol"] == PROTOCOL
              and fingerprint(approval) == APPROVAL and approval["stage"] == "full"
              and approval["caps"] == proof["caps"] and approval["certificates"] == proof["origin"]["certificates"]
              and approval["approved"] == approval["continuation"] == r.digest(OLD / "continuation.json")
              and r.read(OLD / "continuation.json") == dict(proof, protocol=PROTOCOL)
              and approval["baseline"] == r.digest(OLD / "baseline.json"), "首代协议、题单或批准材料不符")
    return previous


def _identity(entry, phase, key, name, value):
    """由阶段 phase、题号 key、角色 name 与输入 value 复算首代身份，核对 entry 及其全部已结算回执。"""
    identity = fingerprint([PROTOCOL, phase, "C", 1, key, name, value])
    run = str(uuid5(NAMESPACE_URL, identity))
    slot = dict(case_id=key, run_id=run, strategy=name, repeat=0)
    purpose = "evolution" if phase == "generate" else "execution"
    r.require(entry["identity"] == identity and entry["slot"] == slot and entry["phase"] == phase
              and entry["arm"] == "C" and entry["ledger"] and entry["seconds"] > 0, "首代签发身份或试次顺序不符")
    for turn, row in enumerate(entry["ledger"], 1):
        r.require(row["run_id"] == row["slot"] == run and row["turn"] == turn and row["arm"] == name
                  and row["purpose"] == purpose and row["status"] == "settled" and not row["error"]
                  and row["unit"] == "microcredits" and row["model"] in prepare.RESPONSE_IDS, "首代请求归属或回执不符")


def _generation(entries, proposal):
    """只用共享基线 entries 重建提议 proposal 的输入、纠错记录及回放，返回首代候选策略字典。"""
    records = history(entries)
    state = evolution_state()
    analysis = profile(records)
    facts = inputs(state, records, analysis)
    _identity(proposal, "generate", "", "generator", facts)
    diagnostics = proposal["diagnostics"]
    r.require(len(proposal["ledger"]) == len(diagnostics) == 2
              and [d["code"] for d in diagnostics] == ["invalid_schema", "ok"], "首代提议和纠错回执不符")
    state["draft"] = dict(proposal=proposal["proposal"], diagnostics=diagnostics,
                          analysis=analysis, input_digest=fingerprint(facts))
    screen(state, records)
    first = state["rounds"][0]
    r.require(state["stage"] == "dev" and r.read(OLD / "screen-1.json") == dict(
        protocol=PROTOCOL, diagnostics=diagnostics, digest=first["digest"], replay=first["replay"],
        reason=None, admitted=True), "首代策略回放与封存结论不符")
    return proposal["proposal"]["strategy"]


def _development(plan, certificates, entry, offset, candidate):
    """按从零开始的 offset 核对 plan 中 entry 的角色、候选 candidate 及 certificates，返回原始评分或拒绝凭据。"""
    key = plan["dev"][offset // 2]
    name = "baseline" if offset % 4 in (0, 3) else "candidate"  # 首代固定交替先手。
    value = candidate if name == "candidate" else None
    _identity(entry, "dev", key, name, value)
    slot = entry["slot"]
    execution = r.HOME / "executions" / slot["run_id"]
    progress = r.read(execution / "progress.json")
    bound = prepare.decision(key)
    r.require(progress["slot"] == slot and progress["state"] == "completed" and progress["active"] is False
              and not progress["stop"] and progress["certificate"] == bound["certificate"] == certificates[key],
              "首代单题进度或证书不符")
    report = r.read(prepare.report_folder(progress["report"]) / "report.json")
    r.require(report["id"] == progress["report"] and report["experiment"]["split"] == "dev", "首代开发报告归属不符")
    strategy = Strategy.model_validate(value) if value else None
    data = worker.outcome(report, slot, strategy, bound, prepare.material(plan, key), "dev", entry["ledger"])
    result = execution / "result.json"
    if offset == 9:
        # 中断发生在评分之后、正式试次写入之前。保留费用与违规证据，不把失败补丁转成成绩或生成轨迹。
        r.require(not result.exists() and data.get("disqualified") == "protected_check"
                  and data["record"] is None and "trial" not in data and len(entry["ledger"]) == 29,
                  "第五题候选不符合封存的保护路径事件")
    else:
        r.require("trial" in data and not data.get("disqualified") and r.read(result) == data
                  and all(entry[k] == v for k, v in data.items()), "首代开发结果与原件不符")
    return data


def _usage(state, entries, prior):
    """按 state 与完整 entries 逐笔计量，验证末次执行前的 prior 及累计上限，返回含旧账的实测总用量。"""
    before = billable(state, entries[:-1])
    ledger = [row for entry in before for row in entry["ledger"]]
    totals = costs(ledger)
    seconds = sum(entry["seconds"] for entry in before)
    r.require(prior == dict(calls=totals["calls"], tokens=totals["tokens"], charge=totals["cost"], seconds=seconds),
              "第五题候选的累计预扣依据不符")
    ledger.extend(entries[-1]["ledger"])
    totals = costs(ledger)
    total = dict(calls=totals["calls"], tokens=totals["tokens"], microcredits=totals["cost"],
                 seconds=round(seconds + entries[-1]["seconds"], 3), unresolved=0, reserved=0)
    r.require(total == TOTAL and len({(r["run_id"], r["turn"]) for r in ledger}) == len(ledger) == total["calls"],
              "首代累计费用、用量或请求唯一性不符")
    return total


def extend(plan, entries, state, proof) -> None:
    """对 plan 原件复算成功后原地扩充基线 entries、索引 state 和证明 proof。任一错误均不写入文件或更改输入。"""
    previous = _snapshot(plan, proof)
    saved = list(receipts(OLD, previous))
    active = previous["active"]
    r.require(len(saved) == 22 and saved[:12] == entries and previous["hashes"][:12] == state["hashes"]
              and previous["inherited"] == state["inherited"] and previous["carry"] == state["carry"]
              and state["active"] is None and active and active["phase"] == "dev" and not active["batch"]["reason"],
              "首代前缀或中断位置不符")
    candidate = _generation(entries, saved[12])
    batch = active["batch"]
    pending = dict(phase="dev", arm="C", identity=active["identity"], slot=batch["active"],
                   seconds=batch["seconds"], ledger=batch["ledger"])
    for offset, entry in enumerate([*saved[13:], pending]):
        data = _development(plan, proof["origin"]["certificates"], entry, offset, candidate)
        if entry is pending:
            pending.update(data)
    total = _usage(state, [*saved, pending], batch["prior"])
    added = [*saved[12:], pending]
    hashes = [fingerprint(entry) for entry in added]
    entries.extend(added)
    state["hashes"] = [*state["hashes"], *hashes]
    state["inherited"] = [*state["inherited"], *([PROTOCOL] * len(added))]
    proof.update(hashes=state["hashes"].copy(), origins=state["inherited"].copy(), usage=total,
                 round_origin=dict(protocol=PROTOCOL, approval=APPROVAL, manifest=MANIFEST, hashes=hashes,
                                   disqualified=pending["disqualified"]))
