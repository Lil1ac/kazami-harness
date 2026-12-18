"""从已封存的 12 题共享基线和开发首代建立 A/C 对照的只读前缀，不签发请求或重跑评分。"""

import argparse
from uuid import NAMESPACE_URL, uuid5

from filelock import FileLock

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import profile

from journal import checked, persist, receipts, usage
import prepare
import roster as r
from study import history

SELECTION = "7dc21b9b5ca615886b565370540f93bfcf4f547e5cec41452f7ba62d9e93d1c6"  # 原始开发与留出分区。
SOURCE = r.HOME / "study-service"  # 已封存、没有进入后续阶段的原始基线目录。
SEALED = {  # 基线正常退出时独立核对的文件摘要，防止自洽但不同的账本替换实测数据。
    "approved-baseline.json": "c1919bd969b90c46a7ec7bb0b381185b4025dd2ad02f01eabfbfe1447e7377f6",
    "continuation.json": "94290b8b668e9265983438f7c70add2e9e1257cfeb2ae756a08f640c5ace7694",
    "journal.json": "3e262c46ac54b62662a7ae30f16869e728c9bb014082648b55ce4ccff6502e5e",
    "baseline.json": "744f105c6492fcf8c66429475905a986160c07cf2d6adbdb1556db5de7d152ee",
}


def verify_trial(plan, key, code, entry, certificate):
    """对 plan 的开发题 key 复算原协议 code 的试次身份，用 certificate 和原始评分校验 entry。"""
    import worker

    identity = fingerprint([code, "baseline", "A", 0, key, "A", None])
    slot = dict(case_id=key, run_id=str(uuid5(NAMESPACE_URL, identity)), strategy="A", repeat=0)
    r.require(entry["identity"] == identity and entry["slot"] == slot
              and entry["phase"] == "baseline" and entry["arm"] == "A", "基线题序或原签发身份不符")
    bound = prepare.decision(key)
    r.require(bound["certificate"] == certificate, "原预检证书不符")
    folder = prepare.report_folder(entry["report"])
    data = worker.outcome(r.read(folder / "report.json"), slot, None, bound, prepare.material(plan, key),
                          "dev", entry["ledger"])
    r.require(all(entry[k] == v for k, v in data.items()), "基线评分、费用或失败轨迹与原件不符")


def build(plan, code):
    """以原件重建 plan 在新协议 code 下的试次、索引、聚类和来源证明，校验失败时不写入任何文件。"""
    original = r.original() if plan.get("replacements") else plan
    r.require(fingerprint(original) == SELECTION and all(r.digest(SOURCE / k) == v for k, v in SEALED.items()),
              "已封存的题单、授权或基线发生变化")
    if plan.get("replacements"):
        r.require(plan == r.registry() and plan["dev"] == original["dev"], "同档补位不得改变基线")
    r.require(not any((SOURCE / name).exists() for name in ("pause", "approved-full.json", "winners.json")),
              "原研究已暂停或已启动后续阶段")
    approval = r.read(SOURCE / "approved-baseline.json")
    prior = checked(SOURCE / "journal.json")
    entries = list(receipts(SOURCE, prior))
    r.require(approval["stage"] == "baseline" and approval["protocol"] == prior["protocol"]
              and not prior["active"] and len(entries) == len(plan["dev"]) == 12, "共享基线尚未完整结算")

    # 首两题与后十题分别按实际签发协议核验。导入后的试次沿用原运行号和逐笔费用。
    inherited = prior["inherited"]
    origins = [inherited["protocol"]] * inherited["count"] + [prior["protocol"]] * (len(entries) - inherited["count"])
    for key, origin, entry in zip(plan["dev"], origins, entries, strict=True):
        verify_trial(plan, key, origin, entry, approval["certificates"][key])
    records = history(entries)
    baseline = dict(protocol=code, analysis=profile(records), evidence=fingerprint(records))
    r.require(r.read(SOURCE / "baseline.json") == dict(baseline, protocol=prior["protocol"]),
              "聚类或基线证据与原件不符")
    state = dict(protocol=code, hashes=prior["hashes"], inherited=origins, active=None)
    proof = dict(protocol=code, sources=SEALED, origins=origins, hashes=state["hashes"],
                 caps=approval["caps"], certificates=approval["certificates"], usage=usage(SOURCE, prior))
    r.require(not proof["usage"]["unresolved"] and not proof["usage"]["reserved"], "基线尚有待核实用量")
    if plan.get("replacements"):
        from round_origin import extend
        from structured_origin import carry_over

        carry_over(plan, state, proof)
        extend(plan, entries, state, proof)
    return entries, state, baseline, proof


def verify_prefix(root, plan, proof):
    """从原件核对 root 的前缀、题单 plan 和待签发 proof，返回可绑定后续授权的接续证明摘要。"""
    _, expected, frozen, source = build(plan, proof["protocol"])
    state = checked(root / "journal.json")
    path = root / "continuation.json"
    r.require(proof["stage"] == "full" and r.read(path) == source and r.read(root / "baseline.json") == frozen
              and state["protocol"] == proof["protocol"] and state["inherited"] == expected["inherited"]
              and state["hashes"][:len(expected["hashes"])] == expected["hashes"]
              and all(proof["certificates"].get(k) == v for k, v in source["certificates"].items()),
              "接续证明、原始试次或开发证书不符")
    if "carry" in expected:
        r.require(expected["carry"] == state.get("carry") and source["caps"] == proof["caps"]
                  and source["origin"]["certificates"] == proof["certificates"], "累计用量、上限或原始证书变化")
    list(receipts(root, state))
    return r.digest(path)


def install(root, built):
    """在独占的 root 导入 build 返回的 built，逐项核对后才允许公告。已存在的账本绝不覆盖。"""
    entries, state, baseline, source = built
    r.require(not any(p.name != "study.lock" for p in root.iterdir()), "接续目录已有内容，禁止覆盖")
    for i, entry in enumerate(entries):
        persist(root / "entries" / f"{i:04}.json", entry)
    persist(root / "journal.json", state)
    r.put(root / "baseline.json", baseline)
    r.put(root / "continuation.json", source)
    saved = checked(root / "journal.json")
    r.require(saved == state and usage(root, saved) == source["usage"]
              and r.read(root / "baseline.json") == baseline and r.read(root / "continuation.json") == source,
              "接续原件落盘核对失败")


def main():
    """--check 只读核验，--apply 仅首次导入并发布暂停进度。两者均不读取凭据、不启动容器和模型。"""
    import run

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    plan = r.registry()
    code = run.protocol(plan, prepare.config())
    root = run.ROOT
    built = build(plan, code)
    print("protocol", code)
    print("已封存的执行次数与累计用量", sum(e["phase"] != "generate" for e in built[0]), built[-1]["usage"])
    if args.check:
        if (root / "journal.json").exists():
            source = built[-1]
            certificates = source.get("origin", source)["certificates"]
            print("接续证明", verify_prefix(root, plan, dict(source, stage="full", certificates=certificates)))
        return
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(str(root / "study.lock"), timeout=0):
        r.require(plan.get("replacements") and plan == r.registry(), "须先核验同档补位并冻结最终题单")
        # 所有题位都有正式双向预检证书之后，才锁定修订清单，避免遗漏无效题或事后换题。
        for key in plan["dev"] + plan["test"]:
            bound = prepare.decision(key)
            r.require(bound["certificate"] == built[-1]["origin"]["certificates"][key], "原始预检证书变化")
        r.put(run.OUTPUT / "selection-ac.json", plan)
        install(root, built)
        done = sum(e["phase"] != "generate" for e in built[0])
        run.announce(plan, code, "paused", done, "首代开发触及保护文件，整代淘汰。下次从第二代提议开始。")


if __name__ == "__main__":
    main()
