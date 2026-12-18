"""仅从登记序号取一项，原连接和运行库均由匿名管道驱动。"""

import asyncio
import json
from pathlib import Path
import re
import sys
import traceback

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b

HINT = re.compile(r"(?:主例已通过，)?(?:主例|关联行为)在基线(?:不)?符合预期，当前未满足。请核对 "
                  r"(?:原题|[\w./-]+:[1-9][0-9]{0,6}) 对应路径和观察值。")  # 仅匹配本版宿主差异句。


def matches(messages):
    """从实际拟发 messages 的工具错误与收尾文本取去重提示摘要，不记录请求正文、位置或凭据。"""
    marks = set()
    for message in messages:
        text = message.get("content")
        if message.get("role") not in ("tool", "user", "developer", "system") or not isinstance(text, str):
            continue
        if message["role"] == "tool":
            try:
                tool = json.loads(text)
            except ValueError:
                continue
            error = tool.get("error") if isinstance(tool, dict) else None
            text = error.get("message") if isinstance(error, dict) else None
        if isinstance(text, str):
            marks.update(r.sha(found.encode()) for found in HINT.findall(text))
    return sorted(marks)


def instrument(driver, slot):
    """为一次性进程的 driver 附加无正文的观测，记录到 slot，保留原计量和发出的逐字节请求。"""
    evidence = driver.evidence_ids
    store = r.store
    path = slot / "feedback.jsonl"
    sequence = 0

    def capture(messages):
        """按实际 messages 顺序写入有提示的请求编号，返回原有覆盖标记，不改变消息。"""
        nonlocal sequence
        sequence += 1
        marks = matches(messages)
        if marks:
            with path.open("a", encoding="utf8") as stream:
                stream.write(json.dumps(dict(n=sequence, pair_feedback=marks)) + "\n")
        return evidence(messages)

    def receipt(target, value, *, replace=False):
        """仅为终态 target 的 value 绑定反馈摘要，传递原 replace 约束，返回原账本写入结果。"""
        if target == slot / "worker.json":
            r.require(sequence == value["calls"], "请求序号不一致")
            value = dict(value, feedback_sha256=r.digest(path) if path.is_file() else None)
        return store(target, value, replace=replace)

    driver.evidence_ids = capture
    r.store = receipt


def main(phase, index):
    """对 phase 内唯一的零起点 index 加锁，只运行该次，无返回值，异常不打印请求。"""
    item = b.require_turn(phase, index)
    with FileLock(str(r.HOME / (item["run"] + ".lock")), timeout=0):
        driver = r.shared("worker")
        r.require(driver.reg is r and sys.modules["batches"] is b, "宿主绑定不符")
        instrument(driver, r.TRIALS / item["run"])
        asyncio.run(driver.execute(phase, index))


if __name__ == "__main__":
    try:
        main(sys.argv[1], int(sys.argv[2]))
    except Exception as exc:
        print("worker_failed", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-8:]], flush=True)
        raise SystemExit(2) from None
