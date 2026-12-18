"""仅执行调度器指向的下一个已核准工单；进程级隔离旧版、新版与外发上下文。"""

import asyncio
from pathlib import Path
import sys
import traceback

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u
import seal
from dispatch import next_slot


def run(index):
    """按从零开始的 index 运行一次真实修复，核验身份、计量和可评分性，失败阻止后续派发。"""
    plan = seal.load()
    u.r.require(index == next_slot(plan) and not u.STOP.exists(), "调度错位")
    item = plan["slots"][index]
    folder = u.HOME / "trials" / item["run"]
    u.r.require(u.r.read(folder/"started.json")["plan"] == u.r.digest(u.PLAN), "调度签发记录不符")
    with FileLock(str(folder/"slot.lock"), timeout=0):
        u.mount(item["arm"], plan["current"])
        from experiment import execute
        secret = sys.stdin.buffer.read().decode().strip()
        u.r.require(secret and secret.isascii(), "缺少连接")
        import quarantine
        try:
            row = asyncio.run(execute(item, folder, secret))
        except ValueError:
            if not (folder/"artifacts/grade.json").is_file():
                raise
            row = quarantine.close(item, folder)
        u.r.require(row["measured"] and (row["valid"] or quarantine.recorded(folder,row))
                    and row["cleanup"] in ("not_needed","complete"),
                    "须核对回执")


if __name__ == "__main__":
    try:
        run(int(sys.argv[1]))
    except Exception as error:
        print("执行中断", type(error).__name__,
              [(Path(x.filename).name,x.lineno) for x in traceback.extract_tb(error.__traceback__)[-9:]], flush=True)
        raise SystemExit(2) from None

