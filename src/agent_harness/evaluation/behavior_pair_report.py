"""为评测详情和行为对照附件裁剪冻结回执，原始观察与脚本只留在宿主记录中。"""

import json
from pathlib import Path
from uuid import UUID

from .engine import read_report


_RESULTS = ("passed", "failed", "missing", "stale", "error", "pending")  # 两项行为共用的封闭状态。
_CHOICES = {
    "primary": _RESULTS,  # 题面主例的复验状态。
    "neighbor": _RESULTS,  # 有公开依据的相邻行为状态。
    "kind": ("preserve", "repair", "none"),  # 保持、同时修复或没有可登记的行为。
    "timing": ("before", "after", "unknown"),  # 当前版本有效登记相对首次源码改动的时序，最早登记时点仅供私有审计。
    "reason": ("none", "absent", "duplicate", "unlocated", "invalid", "removed", "changed", "execution", "stale"),
}  # 原因只公布分类，禁止回传可能包含观察值或源码的诊断文字。
_COUNTS = ("before_baseline", "before_verification", "after_verification")  # 三段执行请求数，不含摘要。


def _public_pair(value: object) -> dict | None:
    """从不可信的 value 取出七个状态字段，缺项或类型异常时返回 None，不虚构覆盖。"""
    if not isinstance(value, dict) or any(value.get(key) not in choices for key, choices in _CHOICES.items()):
        return None
    # bool 是 int 的子类。不能把 true 当版本 1，也不能把非空字符串当成已反馈。
    version, feedback = value.get("version"), value.get("feedback")
    # 浏览器按 Number 读取 JSON，超出安全整数范围会把不同版本显示为同一版本。
    if type(version) is not int or not 0 < version < 2**53 or type(feedback) is not bool:
        return None
    return {**{key: value[key] for key in _CHOICES}, "version": version, "feedback": feedback}


def _status(value: object, allowed: tuple[str, ...]) -> dict:
    """只取 value 中属于 allowed 的状态，损坏的回执返回空对象，不透传其日志。"""
    return {"status": value["status"]} if isinstance(value, dict) and value.get("status") in allowed else {}


def project_behavior_pairs(report: dict) -> list[dict]:
    """就地裁剪本次请求独占的 report，返回可导出的试次编号与行为摘要，不写回原件。

    不含新机制的试次保留原有详情。出现行为字段即启用脱敏，即使字段无效也不得回退到
    原始入口。试次索引不合法时抛 ValueError，避免把任意文本当作附件中的公开编号。
    """
    exported = []
    trials = report.get("trials", [])
    if not isinstance(trials, list):
        raise ValueError("评测试次列表无效")
    for trial in trials:
        if not isinstance(trial, dict):
            raise ValueError("评测试次记录无效")
        entry = trial.get("entry")
        if not isinstance(entry, dict) or "behavior_pair" not in entry:
            continue
        run_id = trial.get("run_id")
        if not isinstance(run_id, str) or str(UUID(run_id)) != run_id:
            raise ValueError("评测试次编号无效")

        # 只重建详情需要的状态和计数。原始基线、候选和独立评分均可能含有观察正文。
        safe = _status(entry, ("verified", "unverified", "candidate_changed"))
        if entry.get("entry_kind") in ("self", "cli", "api", "http", "admin"):
            safe["entry_kind"] = entry["entry_kind"]
        for name in ("baseline", "candidate"):
            status = _status(entry.get(name), ("passed", "failed", "error"))
            if status:
                safe[name] = status
        reuses = entry.get("baseline_reuses")
        if type(reuses) is int and reuses >= 0:
            safe["baseline_reuses"] = reuses
        counts = entry.get("execution_requests")
        if isinstance(counts, dict) and all(type(counts.get(key)) is int and counts[key] >= 0 for key in _COUNTS):
            safe["execution_requests"] = {key: counts[key] for key in _COUNTS}
        trial["entry"] = safe
        trial["grade"] = _status(trial.get("grade"), ("passed", "failed", "error", "not_scored"))
        if "host_entry" in trial:
            trial["host_entry"] = _status(trial["host_entry"], ("passed", "failed", "error"))

        pair = _public_pair(entry["behavior_pair"])
        if pair is not None and entry.get("entry_kind", "self") == "self" and not report.get("internal"):
            safe["behavior_pair"] = pair
            exported.append({"run_id": run_id, "entry": {"behavior_pair": pair}})
    return exported


def behavior_pair_json(root: Path, identifier: UUID) -> bytes:
    """从运行目录 root 读取 identifier 的当前报告，返回网页与桌面共用的 UTF-8 JSON。

    内部报告、文件缺失或无可公布的行为记录抛 FileNotFoundError；报告损坏沿用读取异常。
    只使用宿主核准的 UUID，不接收客户端提供的文件名、试次正文或导出列。
    """
    report = read_report(root, str(identifier))
    if report.get("internal"):
        raise FileNotFoundError("无公开行为对照")
    trials = project_behavior_pairs(report)
    if not trials:
        raise FileNotFoundError("无公开行为对照")
    return json.dumps({"id": str(identifier), "trials": trials}, ensure_ascii=False, indent=2).encode("utf-8")
