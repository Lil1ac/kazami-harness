"""按实测结果分类，给出可核对的返修建议；模型不能更改授权和停止条件。"""

import hashlib
import json
import re

from agent_harness.issues.materials import redact


def classify(rows: list[dict], previous: list[dict], spent: int, limit: int = 2, budget: int = 2) -> dict:
    """以 rows 的实际回执和 previous 的历史失败判断下一步，spent 为已消耗次数，limit 为连续停止阈值，budget 为工单最多返修次数（0 到 2）。"""
    failures = []
    for row in rows:
        if row["status"] == "passed":
            continue
        result = row.get("candidate") or {}
        before = row.get("baseline") or {}
        if row["status"] in {"unverified", "not_reproduced"}:
            kind = "information"
        elif row["reason"] in {"screenshot_missing", "baseline_empty_suite", "candidate_empty_suite"}:
            kind = "information"
        elif row["reason"] in {"check_definition_changed", "source_changed"}:
            kind = "invalid"
        elif before.get("timed_out") or result.get("timed_out"):
            kind = "timeout"
        elif row["reason"] == "temporary_failure":
            kind = "transient"
        elif row["status"] == "blocked":
            kind = "environment"
        else:
            kind = "behavior"
        source = before if row["reason"] == "baseline_environment_error" else result
        text = redact((source.get("stdout", "") + "\n" + source.get("stderr", "")).strip())[-800:]
        normalized = re.sub(r"(?i)(?:[a-z]:)?[\\/]\S+[\\/]|[a-f0-9]{12,}|\b\d+(?:\.\d+)?s\b|\d\d:\d\d:\d\d", "_", text)
        signature = [row["criterion_id"], row["argv"], kind, row["reason"], normalized]
        failures.append({"id": row["criterion_id"], "check": row["check"], "kind": kind, "detail": text,
                         "fingerprint": hashlib.sha256(json.dumps(signature).encode()).hexdigest()})
    recent = previous[-(limit - 1):]
    current = {x["fingerprint"] for x in failures}
    repeat = bool(current) and len(recent) == limit - 1 and all(
        current == {x["fingerprint"] for x in past.get("failures", [])} for past in recent
    )
    reason = ("已通过" if not failures else "连续出现相同失败，请人工核对" if repeat else
              "本单自动返修预算已用完" if spent >= budget else
              "请先核对环境、验证入口或缺失信息" if any(x["kind"] != "behavior" for x in failures) else "可根据断言返修")
    return {"failures": failures, "repeat": repeat, "remaining": max(0, budget - spent), "reason": reason,
            "eligible": bool(failures) and not repeat and spent < budget and all(x["kind"] == "behavior" for x in failures)}
