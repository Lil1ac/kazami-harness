"""受控研究入口。默认仅核对本机材料，两个真实阶段都须先预览并显式确认各自的摘要。"""

import argparse
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

from filelock import FileLock

from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution import publication

import prepare
import roster as r
from journal import Journal, Paused, checked, disqualified_rounds, receipts, usage
from study import ROUNDS, run_study, seal

HERE = Path(__file__).resolve().parent  # 仅当前协议脚本，不加载旧研究的可执行文件。
ROOT = r.HOME / "study-rounds"  # 只在新账本签发第二、三代，暂停的原实验与第一代原件保持只读。
OUTPUT = r.ORDER.parent  # 公开题单与脱敏报告目录。


def protocol(plan, cfg):
    """对选题 plan、冻结配置 cfg、登记文件及所有执行代码签名，任一变化须重新核对。"""
    files = [*HERE.glob("*.py"), HERE / "preregistration.md", *(r.ROOT / "src/agent_harness").rglob("*.py")]
    stamps = {f.relative_to(r.ROOT).as_posix(): r.digest(f) for f in files}
    return fingerprint([plan, cfg.freeze_models().model_dump(mode="json"), stamps])


def announce(plan, code, status, done, reason=None, *, result=None, simulation=None):
    """按 plan 和协议 code 发布 status、done 和受控 reason。result 仅终测后写入，simulation 必须使用隔离目录。"""
    simulated = simulation is not None
    folder = simulation if simulated else OUTPUT
    path = folder / "published.json" if simulated else publication.PUBLIC
    n, m = len(plan["dev"]), len(plan["test"])
    if not simulated and (ROOT / "continuation.json").is_file():
        note = "按 ecnu-plus 服务统计，保留两种原始模型回执名。"
        if swaps := plan.get("replacements"):
            note += f"留出集有 {len(swaps)} 道漏标题按原顺序同难度补位，仍为 {m} 题。"
        reason = note + (reason or "")
    data = dict(title="离线演练 · 合成任务" if simulated else "Django · SWE-bench Verified",
                simulated=simulated, protocol=code, dev=n, holdout=m, done=done,
                max_trials=n * (1 + 2 * ROUNDS) + 2 * m, status=status, reason=reason,
                **(result or dict(groups=[], contrasts=[], cases=[], patterns=[])))
    if not simulated and (ROOT / "journal.json").is_file():
        state = checked(ROOT / "journal.json")
        r.require(state["protocol"] == code, "公告与当前账本协议不一致")
        spent = usage(ROOT, state)["microcredits"]
        if spent is not None:
            data.update(spent_microcredits=spent, disqualified_rounds=disqualified_rounds(receipts(ROOT, state)))
    payload = json.loads(publication.snapshot(data))
    if status == "completed":
        folder.mkdir(parents=True, exist_ok=True)
        for fmt in ("json", "md", "csv"):
            path_out = folder / ("report." + fmt)
            pending = path_out.with_suffix(".pending")
            pending.write_bytes(publication.render(data, fmt))
            pending.replace(path_out)
    atomic_json(path, payload)
    return data


def limits(calls, tokens, seconds, credits=None):
    """将 calls 次数、tokens 已知阈值、seconds 累计秒数及可选 credits 积分上限转为单一累计预算。"""
    for value in (calls, tokens, seconds, credits if credits is not None else 1):
        r.require(type(value) is int and 0 < value < 2**53, "预算必须为正整数")
    return SimpleNamespace(max_seconds=seconds, max_model_calls=calls, max_known_tokens=tokens,
                           max_cost_credits=credits, max_cost_cents=None)


def permission(plan, code, stage, caps):
    """仅为已预检的 plan 对应 code 和 stage 生成授权材料。caps 是含基线的总预算。"""
    from continuation import SELECTION, verify_prefix

    base = ROOT / "baseline.json"
    # 旧授权只证明来源，绝不把它当成新协议的运行许可。
    imported = ROOT / "continuation.json"
    first = imported if imported.is_file() else ROOT / "approved-baseline.json"
    final = ROOT / "approved-full.json"
    keys = list(plan["dev"])
    if fingerprint(plan) == SELECTION or plan.get("replacements") or imported.exists():
        r.require(stage == "full" and imported.is_file(), "共享基线已封存，须先核验原件，禁止重新采样")
    if plan.get("replacements"):
        r.require(r.read(OUTPUT / "selection-ac.json") == plan == r.registry(), "补位清单与登记不一致")
        r.require(r.read(imported).get("round_origin"), "必须核对已付费的第一代，不能从头重新发单")
    if stage == "baseline":
        r.require(not base.exists() and not final.exists(), "基线已封存，不能重新采样")
    elif stage == "full":
        r.require(base.exists() and first.exists(), "须先冻结共享基线并核对用量")
        snapshot = r.read(base)
        r.require(snapshot["protocol"] == code and snapshot["analysis"]["target"], "基线协议不符或缺少跨题失败簇")
        state = checked(ROOT / "journal.json")
        prefix = list(receipts(ROOT, state))[:len(keys)]
        r.require(state["protocol"] == code and len(prefix) == len(keys)
                  and all(row["phase"] == "baseline" and row["slot"]["case_id"] == key
                          for row, key in zip(prefix, keys, strict=True))
                  and fingerprint([row["record"] for row in prefix]) == snapshot["evidence"],
                  "缺少已封存的共享基线证据，禁止重新采样")
        keys += plan["test"]
    else:
        raise ValueError("未知授权阶段")
    certs = {}
    for key in keys:
        bound = prepare.decision(key)
        r.require(prepare.image_id(key) == bound["image"], f"缺少预检时的本地镜像：{key}")
        certs[key] = bound["certificate"]
    proof = dict(protocol=code, stage=stage, caps=vars(caps), certificates=certs)
    if imported.is_file():
        proof["continuation"] = verify_prefix(ROOT, plan, proof)
    if stage == "full":
        previous = r.read(first)
        r.require(previous["protocol"] == code and previous["certificates"] == {k: certs[k] for k in plan["dev"]},
                  "基线凭据发生变化")
        r.require(bool(previous["caps"]["max_cost_credits"]) == bool(caps.max_cost_credits), "不能更换计费口径")
        proof.update(baseline=r.digest(base), approved=r.digest(first))
    saved = first if stage == "baseline" else final
    if saved.exists():
        r.require(r.read(saved) == proof, "本阶段已冻结，不能更换预算、计划或证书")
    return proof


def inspect(plan, code):
    """核对 plan 及 code 的预检数量和历史进度，已签发的研究不覆盖公告，禁止误报为尚未执行。"""
    from continuation import SELECTION

    old = publication.read_public()
    if fingerprint(plan) == SELECTION or plan.get("replacements"):
        r.require((ROOT / "continuation.json").is_file(), "共享基线已封存，请先离线导入 A/C 对照目录")
    if (ROOT / "journal.json").exists() or (ROOT / "approved-baseline.json").exists() or (
            old and old["status"] != "prepared"):
        if (ROOT / "journal.json").exists():
            saved = checked(ROOT / "journal.json")
            r.require(saved["protocol"] == code, "当前执行环境与已签发研究不同")
            print("累计用量与待核实预留", usage(ROOT, saved))
            if saved["active"] and saved["active"]["batch"]["ledger"]:
                print("存在未核实的试次，禁止自动恢复。")
        return old
    count = 0
    for key in plan["dev"] + plan["test"]:
        prepare.material(plan, key)
        if (r.HOME / "checks" / (key + ".json")).is_file():
            prepare.decision(key)
            count += 1
    total = len(plan["catalog"])
    return announce(plan, code, "prepared", 0, f"已选题，双向预检通过 {count}/{total}。尚未授权模型调用。")


async def execute(plan, cfg, proof, caps, confirm, resume):
    """确认 proof 对应的 confirm，按 cfg 和 caps 执行 plan；仅显式 resume 才能解除人工暂停。"""
    from agent_harness.evaluation.evolution.generator import complete_proposal
    from agent_harness.providers.factory import create_model_client
    import worker

    code = proof["protocol"]
    r.require(confirm == fingerprint(proof), "确认摘要与阶段、预算或证书不符")
    pause = ROOT / "pause"
    r.require(resume == pause.exists(), "暂停后须显式指定 --resume，运行中不可提前确认恢复")
    secret = os.environ.get("CHATECNU_API_KEY")
    r.require(secret, "未配置研究端点的授权凭据")
    prepare.capacity()

    async def complete(messages):
        """仅向同一研究端点发送无工具提议 messages，禁用自动重试。"""
        async with create_model_client(cfg, secret) as model:
            return await complete_proposal(model, messages)

    async def trial(*, slot, strategy, budget):
        """根据已签发 slot、策略 strategy 和逐次预算 budget 执行一题。"""
        return await worker.run(slot=slot, strategy=strategy, config=cfg, secret=secret, budget=budget,
                                certificate=proof["certificates"][slot["case_id"]])

    def publish(status, done, reason=None):
        """仅在工作台公开 status、完成数 done 与标准化 reason，不展示中间成绩。"""
        announce(plan, code, status, done, reason)

    journal = Journal(ROOT, plan, code, cfg, caps, trial, complete, publish)
    seal(ROOT, "approved-" + proof["stage"], proof)
    if resume:
        pause.replace(ROOT / "pause-acknowledged")
    publish("running", journal.done())
    try:
        result = await run_study(journal, baseline_only=proof["stage"] == "baseline")
        if result is None and proof["stage"] == "full":
            state = r.read(ROOT / "winners.json")["branches"]["C"]
            rejected = [row["diagnostics"][-1] for row in state["rounds"] if not row["proposal"]]
            reason = f"{len(state['rounds'])} 轮后没有入选策略，未继续留出对照。"
            if rejected:
                last = rejected[-1]
                reason += f"其中 {len(rejected)} 轮提议无效，末次 {last['code']} " + "、".join(last["fields"])
            publish("blocked", journal.done(), reason[:155].strip())
        elif result is None:
            target = r.read(ROOT / "baseline.json")["analysis"]["target"]
            publish("paused" if target else "blocked", journal.done(),
                    "共享基线已封存，等待确认后续预算。" if target else "未形成跨题失败簇，停止比较。")
        else:
            announce(plan, code, "completed", journal.done(), result=result)
    except Paused:
        publish("paused", journal.done(), "已按要求暂停，保留已完成试次。")
    except BaseException:
        publish("blocked", journal.done(), "研究中断，请核对本地预算、账本及评分回执。")
        raise


def main():
    """区分盘点、离线演练、暂停、计划预览和真实执行。仅最后一种操作允许读取凭据。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    for verb in ("status", "pause", "simulate"):
        commands.add_parser(verb)
    for verb in ("plan", "run"):
        cmd = commands.add_parser(verb)
        cmd.add_argument("--stage", choices=["baseline", "full"], required=True)
        for key in ("calls", "tokens", "seconds", "credits"):
            cmd.add_argument("--" + key, type=int, required=key != "credits")
        if verb == "run":
            cmd.add_argument("--confirm", required=True)
            cmd.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.cmd == "simulate":
        from offline import simulate
        result = asyncio.run(simulate(OUTPUT / "offline"))
        print("仅离线演练，合成任务执行数", result["done"])
        return

    ROOT.mkdir(parents=True, exist_ok=True)
    if args.cmd == "pause":
        (ROOT / "pause").touch()
        print("已请求在下一试次开始前暂停。")
        return
    with FileLock(str(ROOT / "study.lock"), timeout=0):
        plan, cfg = r.registry(), prepare.config()
        code = protocol(plan, cfg)
        if args.cmd == "status":
            data = inspect(plan, code)
            print({k: data[k] for k in ("status", "done", "reason", "protocol")} if data else "未找到有效公告")
            return
        current = publication.read_public()
        r.require(not current or current["status"] != "completed", "本协议已完成，禁止重复执行")
        caps = limits(args.calls, args.tokens, args.seconds, args.credits)
        proof = permission(plan, code, args.stage, caps)
        if args.cmd == "plan":
            print(json.dumps(proof, ensure_ascii=False, indent=2))
            print("确认摘要", fingerprint(proof))
        else:
            asyncio.run(execute(plan, cfg, proof, caps, args.confirm, args.resume))


if __name__ == "__main__":
    main()
