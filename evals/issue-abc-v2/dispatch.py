"""逐槽派发冻结的 36 次运行。出现未知用量、未评分、未完成清理等情形立即停派。"""

import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u
import seal
from quarantine import recorded
from protocol import r, p


def next_slot(plan):
    """按 plan 检查历史试次及理解请求的归属，返回首个未启动序号；完成时返回 None。"""
    first = None
    for i, slot in enumerate(plan["slots"]):
        path = u.HOME / "trials" / slot["run"]
        if (path / "result.json").exists():
            row = r.read(path / "result.json")
            r.require(all(row[k] == v for k,v in slot.items()) and not row["simulation"] and row["measured"]
                      and (row["valid"] or recorded(path, row)) and row["ledger_sha"] == r.digest(path/"requests.jsonl")
                      and (slot["arm"] != "B" or row["intake_sha"] == r.digest(path/"intake/requests.jsonl")),
                      "已有试次归属或计量不完整")
        else:
            r.require(not any(path.rglob("requests.jsonl")), "待核验请求，禁止自动重试")
            if first is None:
                first = i
    return first


def dispatch():
    """核验协议后读取匿名管道，按序运行单一工作进程；发生疑点保留所有状态，不向日志复制凭据。"""
    plan = seal.load()
    r.require(not u.STOP.exists(), "待复核安全暂停")
    secret = sys.stdin.buffer.read().strip()
    r.require(secret and secret.isascii(), "连接不可用")
    while (index := next_slot(plan)) is not None:
        if (u.HOME/"frozen.pause").exists():
            print("paused", index, flush=True)
            return
        p.healthy()
        r.require(not u.STOP.exists(), "待核对账本")
        item = plan["slots"][index]
        folder = u.HOME / "trials" / item["run"]
        temp = folder / "tmp"
        temp.mkdir(parents=True, exist_ok=True)
        env = {k:v for k,v in os.environ.items() if k.upper() in {
            "PATH","SYSTEMROOT","WINDIR","PATHEXT","COMSPEC","USERPROFILE","APPDATA","LOCALAPPDATA",
            "PROGRAMDATA","PROGRAMFILES","NUMBER_OF_PROCESSORS","HOMEDRIVE","HOMEPATH"}}
        env.update(TMP=str(temp), TEMP=str(temp), PYTHONDONTWRITEBYTECODE="1")
        r.put(folder / "started.json", dict(index=index, at=time.time(), plan=r.digest(u.PLAN)), update=True)
        print("running", index+1, item["case"], item["arm"], flush=True)
        with (folder / ("execution-" + uuid4().hex + ".log")).open("xb") as log:
            proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-u", str(u.HERE/"run_slot.py"), str(index)],
                                  cwd=u.ROOT, env=env, input=secret, stdout=log, stderr=log,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode or not (folder/"result.json").exists():
            u.STOP.touch()
            raise RuntimeError("核验槽位 " + str(index))
    r.put(u.HOME / "formal-finished.json", dict(sha=r.digest(u.PLAN), slots=len(plan["slots"])))
    print("completed", len(plan["slots"]), flush=True)


if __name__ == "__main__":
    with FileLock(str(u.HOME / "dispatch.lock"), timeout=0):
        dispatch()

