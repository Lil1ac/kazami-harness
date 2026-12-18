"""独立审阅实验。只给参与者单个匿名任务，封卷后才按私有标注统计。"""

import hashlib
import time
from statistics import median

from .library import get, put, rows, require, unpack
from .datasets import diff
from .metrics import ratio


def allocate(db, study, participant):
    """在 db 中为 study 的 participant 平衡分派。每人每题族仅展示一种界面。"""
    require(not study.get("closed") and participant.strip(), "实验已结束或参与者为空。")
    participant = participant.strip().casefold()
    all_rows = [r for r in rows(db, "response") if r["study"] == study["id"]]
    mine = [r for r in all_rows if r["person"] == participant]
    current = next((r for r in mine if not r.get("answer")), None)
    if not current:
        used = {r["family"] for r in mine}
        remaining = [get(db, "case", key) for key in study["cases"]]
        remaining = [r for r in remaining if r["family"] not in used]
        if not remaining:
            return {"done": True}
        # 同难度内相邻题交替，下一位参与者反转展示组，领取重试沿用原分配。
        remaining.sort(
            key=lambda r: (r["difficulty"], hashlib.sha256((study["id"] + r["family"]).encode()).hexdigest())
        )
        case = remaining[0]
        offset = mine[0]["offset"] if mine else len({r["person"] for r in all_rows}) % 2
        current = put(
            db,
            "response",
            dict(
                study=study["id"],
                person=participant,
                case=case["id"],
                family=case["family"],
                offset=offset,
                arm="AB"[(len(mine) + offset) % 2],
                started=time.time(),
            ),
        )
    case = get(db, "case", current["case"])
    bundle = unpack(db, case)
    blocks = diff(bundle["source"], bundle["candidate"])
    for b in blocks:
        if current["arm"] == "B":
            b["intent"] = next((g["name"] for g in bundle.get("groups", []) if b["file"] in g["files"]), "未归组")
    if current["arm"] == "B":
        blocks.sort(key=lambda b: (b["intent"], b["file"]))
    return dict(
        id=current["id"],
        arm=current["arm"],
        prompt=case["draft"]["prompt"],
        blocks=blocks,
        criteria=[c["text"] for c in bundle["criteria"]],
        checks=study["visible"][case["id"]],
    )


def submit(db, key, answer):
    """写入唯一一次 key 对应的 answer，核验计时上限，提交后仍不泄露答案。"""
    row = get(db, "response", key)
    require(not get(db, "study", row["study"]).get("closed") and not row.get("answer"), "实验已结束或答卷已经提交。")
    require(answer.active_ms <= 1000 * (time.time() - row["started"] + 1), "有效时间超过领取后的实际时间。")
    put(db, "response", dict(row, answer=answer.model_dump(), submitted=time.time()))
    return {"saved": True}


def annotate(db, key, note):
    """封卷后给 key 对应的意见添加独立 note，保留复核者分歧和历史。"""
    row = get(db, "response", key)
    require(get(db, "study", row["study"]).get("closed") and row.get("answer"), "请先封卷。")
    require(note.reviewer.strip() and note.reviewer.strip().casefold() != row["person"], "请由其他复核者独立判断。")
    labels = get(db, "case", row["case"])["draft"]["defects"]
    require(
        len(note.matches) == len(note.useful) == len(row["answer"]["findings"])
        and all(not m or m in labels for m in note.matches),
        "请为每条意见选择正确标注或留空。",
    )
    put(db, "response", dict(row, notes=[*row.get("notes", []), note.model_dump()]))
    return {"saved": True}


def results(db, study):
    """按 study 的真实参与者和独立题族汇总，未封卷时只显示进度。"""
    source = [r for r in rows(db, "response") if r["study"] == study["id"]]
    items = [x for x in source if x.get("answer")]
    result = dict(
        id=study["id"],
        name=study["name"],
        people=len({x["person"] for x in source}),
        closed=study.get("closed", False),
        submitted=len(items),
        pending=len(source) - len(items),
    )
    if not result["closed"]:
        return result
    for row in items:
        draft = get(db, "case", row["case"])["draft"]
        a = row["answer"]
        notes = {n["reviewer"].strip().casefold(): n for n in row.get("notes", [])}
        disputed = len({(n["correct"], tuple(n["matches"]), tuple(n["useful"])) for n in notes.values()}) > 1
        targets = {f.split(":")[0] for f in draft["targets"]}
        row.update(
            defects=draft["defects"],
            cause=draft["cause"],
            correct=a["approve"] == (not draft["defects"]),
            disputed=disputed,
            note=None if disputed else next(iter(notes.values()), None),
            files_hit=len(set(a["files"][:3]) & targets),
            files_total=len(targets),
            symbols_hit=len(set(draft["symbols"]) & set(a["symbols"])),
            symbols_total=len(set(draft["symbols"])),
        )
    groups = {}
    for arm in ("A", "B"):
        group = [r for r in items if r["arm"] == arm]
        bad = [r for r in group if r["defects"]]
        good = [r for r in group if not r["defects"]]
        reviewed = [r for r in group if r["note"]]
        matched = sum(len(set(filter(None, r["note"]["matches"]))) for r in reviewed)
        causes = [r["note"]["correct"] for r in reviewed if r["note"]["correct"] is not None]
        useful = [u for r in reviewed for u in r["note"]["useful"] if u is not None]
        detected = sum(not r["answer"]["approve"] for r in bad)
        groups[arm] = dict(
            count=len(group),
            flawed=len(bad),
            clean=len(good),
            reviewed=len(reviewed),
            accuracy=ratio(sum(r["correct"] for r in group), len(group)),
            active_ms=median(r["answer"]["active_ms"] for r in group) if group else None,
            opened=sum(r["answer"]["opened"] for r in group),
            detection=ratio(detected, len(bad)),
            wrong_approval=ratio(len(bad) - detected, len(bad)),
            false_positive=ratio(sum(not r["correct"] for r in good), len(good)),
            recall=ratio(matched, sum(len(r["defects"]) for r in reviewed)),
            precision=ratio(
                sum(bool(m) for r in reviewed for m in r["note"]["matches"]),
                sum(len(r["answer"]["findings"]) for r in reviewed),
            ),
            cause=ratio(sum(causes), len(causes)),
            useful=ratio(sum(useful), len(useful)),
            files=ratio(sum(r["files_hit"] for r in group), sum(r["files_total"] for r in group)),
            symbol_recall=ratio(sum(r["symbols_hit"] for r in group), sum(r["symbols_total"] for r in group)),
            symbols=ratio(
                sum(r["symbols_hit"] for r in group), sum(len(set(r["answer"]["symbols"])) for r in group)
            ),
        )
    return dict(result, rows=items, groups=groups)
