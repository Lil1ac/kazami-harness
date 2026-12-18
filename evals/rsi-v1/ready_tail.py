"""在主队列尚未到达末段时先验证同一份名单里的 Sphinx 和 SymPy，逐题沿用原预检、互斥锁和回收规则。"""

from pathlib import Path
import sys
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roster as r
import prepare as p
import freeze as f

REPOS = {"sphinx-doc/sphinx","sympy/sympy"}  # 只对末段公开仓库做零模型预检。
LOCK = r.HOME/"tail.lock"  # 禁止另一个末段预检同时启动。


def run():
    """每次根据同一份冻结候补列表选下一道未核验的末段题。上游追近或已封卷时交还给原队列。"""
    f.mount(r.HOME, r.read(r.HOME/"sources.json"))
    order = r.registry()
    previous = None
    for _ in range(r.SIZE):
        states = {v.stem:r.read(v)["status"] for v in p.DECISIONS.glob("*.json")}
        selected, _ = r.choose(order,{k for k,v in states.items() if v=="rejected"})
        pending = [k for k in selected if k not in states]
        earlier = [k for k in pending if order["catalog"][k]["repo"]=="scikit-learn/scikit-learn"]
        tail = [k for k in pending if order["catalog"][k]["repo"] in REPOS]
        if not tail or len(earlier)<2 or (r.HOME/"formal.json").exists() or (r.HOME/"frozen.pause").exists():
            break
        key = tail[0]
        p.check(order, key)
        if previous:
            p.ownership(previous,release=True)
        previous = key
    if previous:
        p.ownership(previous,release=True)


if __name__ == "__main__":
    with FileLock(str(LOCK), timeout=0):
        run()

