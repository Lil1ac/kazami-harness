"""复核服务端不可用试次的终态，接续冻结的 Max 运行器，保留原始分数与费用预留。"""

import asyncio
import sys
from filelock import FileLock

import resume
from agent_harness.storage.runs import RunStore

normal_check = resume.verify_interruption  # 原连接中断、超时和流错误继续沿用冻结校验。


def verify_closed(state: dict) -> dict:
    """核对服务不可用时的账本和运行事件；返回刚关闭的试次。缺失回执、配额或身份异常禁止接续。"""
    row = state["trials"][-1]
    if row["stop"] != "model_unavailable":
        return normal_check(state)
    budget = state["budget"]
    req = budget["requests"][-1]
    assert state["active"] is None and state["state"] == budget["stop_reason"] == "unknown_usage"
    assert req["run_id"] == row["run_id"] and req["error_code"] == row["stop"]
    assert req["status"] == "unknown" and req["usage"] is None and not row["usage_complete"]
    history = RunStore.read(resume.OUT / "live/runs", row["run_id"])
    assert history.result and history.result.stop_reason == row["stop"]
    assert any(e.type == "model_request_failed" and e.payload.get("code") == row["stop"] for e in history.events)
    pending = [r for r in budget["requests"] if r["status"] in {"unknown", "reserved"}]
    assert all(r["status"] == "unknown" for r in pending)
    assert sum(r["reserved_microcredits"] for r in pending) == budget["reserved_microcredits"]
    order = resume.old.read_json(resume.OUT / "protocol.json")["order"]
    assert [[r["case"], r["arm"]] for r in state["trials"]] == order[:len(state["trials"])]
    return row


if __name__ == "__main__":
    resume.verify_interruption = verify_closed
    with FileLock(str(resume.OUT / "batch.lock"), timeout=0):
        asyncio.run(resume.resume(), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)
