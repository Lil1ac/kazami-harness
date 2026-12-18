"""核验已暂停的第一次 A/C 尝试，独立承接两次无效提议和首题 A 的原始费用。"""

from uuid import NAMESPACE_URL, uuid5

from agent_harness.evaluation.engine import fingerprint

from journal import checked, receipts, usage
import roster as r

OLD = r.HOME / "study-ac-revised"  # 已封存的第一次对照，绝不解除暂停。
ARCHIVE = r.HOME / "before-structured"  # 在修订前独立保存的代码、原件和逐文件摘要。
MANIFEST = "6a44cd6aa7e853d2a75a622a99d1c316e47059bd0839204724242a721db5981e"  # 只读快照索引。
APPROVAL = "55b112295ee6bbdf1917825e975528176393ad425e399a59990fc599f3ee2538"  # 旧签发只用于校验。
SELECTION = "3bf38310d91273062ad4920966d0e67a8ef80127fb1079b0f4f09b296946c83d"  # 36 个正式题位不变。


def carry_over(plan, state, proof):
    """验证旧签发与 plan 同源，将历史开销加入新 state、更新 proof。只核对首题身份，不读取留出成绩。"""
    import recover_trial

    index = ARCHIVE / "manifest.json"
    r.require(r.digest(index) == MANIFEST and fingerprint(plan) == SELECTION, "封存目录或题单发生变化")
    files = r.read(index)
    for name in ["approved-full", "baseline", "continuation", "journal", "winners",
                 *(f"entries/{i:04}" for i in range(14)), "pause"]:
        path = OLD / (name if name == "pause" else name + ".json")
        relative = path.relative_to(r.ROOT).as_posix()
        r.require(r.digest(path) == files[relative] == r.digest(ARCHIVE / relative), "原始试次或封存副本变化")
    previous = checked(OLD / "journal.json")
    approval = r.read(OLD / "approved-full.json")
    r.require(fingerprint(approval) == APPROVAL and previous["protocol"] == approval["protocol"]
              and previous["hashes"][:12] == state["hashes"] and previous["inherited"] == state["inherited"]
              and r.read(OLD / "winners.json")["signatures"] == {"A": None, "C": None},
              "历史签发、基线或策略不符")
    charges = list(receipts(OLD, previous))[12:]
    r.require(len(charges) == 2 and all(e["phase"] == "generate" and e["arm"] == "C"
              and e["proposal"] is None and len(e["ledger"]) == 1 for e in charges), "原提议次数或状态不符")
    active = previous["active"]
    batch = active["batch"]
    identity = fingerprint([previous["protocol"], "test", "A", 0, plan["test"][0], "A", None])
    slot = dict(case_id=plan["test"][0], strategy="A", repeat=0, run_id=str(uuid5(NAMESPACE_URL, identity)))
    first = recover_trial.prior()
    r.require(active["identity"] == identity and active["phase"] == "test" and not batch["reason"]
              and batch["active"] == slot and first == dict(slot=slot, ledger=batch["ledger"], seconds=batch["seconds"]),
              "中断试次的签发或原始账单不符")
    charges.append(dict(first, phase="test", arm="A", identity=identity))
    rows = [row for entry in receipts(OLD, previous) for row in entry["ledger"]] + batch["ledger"]
    total = usage(OLD, previous)
    r.require(total == dict(calls=384, tokens=6049289, microcredits=92506528, seconds=3925.77,
                            unresolved=0, reserved=0)
              and len({(row["run_id"], row["turn"]) for row in rows}) == len(rows) == total["calls"],
              "历史用量缺失或重复")
    state["carry"] = charges
    proof.update(usage=total, caps=approval["caps"], carry=fingerprint(charges),
                 origin=dict(manifest=MANIFEST, approval=APPROVAL, certificates=approval["certificates"]))
