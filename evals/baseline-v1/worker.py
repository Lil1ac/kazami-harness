"""只运行宿主已批准的一个独立槽位，使用封存 H0 与未改写的原版 M。"""

import asyncio
from pathlib import Path
import sys
import traceback
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b


def main(phase, index):
    """对 phase 中从零开始的 index 加唯一锁，验证后仅执行一次。凭据由原宿主从匿名管道读取。"""
    item = b.require_turn(phase, index)
    with FileLock(str(r.HOME / (item["run"] + ".lock")), timeout=0):
        driver = r.shared("worker")
        r.require(driver.reg is r and sys.modules["batches"] is b, "独立宿主没有正确绑定")
        asyncio.run(driver.execute(phase, index))


if __name__ == "__main__":
    try:
        main(sys.argv[1], int(sys.argv[2]))
    except Exception as exc:
        print("worker_failed", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-6:]], flush=True)
        raise SystemExit(2) from None

