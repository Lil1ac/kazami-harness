"""后段仓库的提前验收。只预检固定题目，最终是否入选由同一份规则决定，不改变任务顺序。"""

from pathlib import Path
import sys
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare as p
import roster as r

LANES = {"science": (54,80), "math": (80,120), "web": (31,54)}  # 固定清单中互斥的仓库分片，不接收任意任务。


def warm(name):
    """提前为 name 执行双向评分。每份决定只写一次，在主队列接近时交还剩余题。"""
    order = r.registry()
    begin, end = LANES[name]
    ids, _ = r.choose(order)
    previous = None
    for key in ids[begin:end]:
        ready = {f.stem for f in p.DECISIONS.glob("*.json")}
        if key in ready:
            continue
        if len([k for k in ids[:begin] if k not in ready]) < 3:
            break
        decision = p.check(order,key)
        if previous:
            p.ownership(previous,release=True)
        previous = key
        if decision["status"] == "rejected":
            print("保留预检拒绝证据，候补由主队列处理",key,flush=True)
    if previous:
        p.ownership(previous,release=True)


if __name__ == "__main__":
    from freeze import mount
    mount(r.HOME, r.read(r.HOME/"sources.json"))
    lane = sys.argv[1]
    r.require(lane in LANES,"未登记分片")
    with FileLock(str(r.HOME/(lane+".lock")),timeout=0):
        warm(lane)
