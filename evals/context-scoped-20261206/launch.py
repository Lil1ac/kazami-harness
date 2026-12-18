"""Windows 批次入口；等当前单写入者退出后，从原协议的一处启动桌面同项目 ECNU 连接。"""

import json
from pathlib import Path
import subprocess
import sys

from filelock import FileLock


def launch() -> None:
    """按账本状态选择首次启动或保留未知费用的接续。所有输出留在批次目录，无密钥参数或环境转存。"""
    here = Path(__file__).resolve().parent
    root = here.parents[1]
    batch = root / "output/context-scoped-ecnu-20261206/batch-02"
    with FileLock(str(batch / "batch.lock"), timeout=900):
        preflight = json.loads((batch / "preflight.json").read_bytes())
        grader = json.loads((batch / "grader-checks.json").read_bytes())
        assert preflight["state"] == "complete" and len(preflight["trials"]) == 108
        assert len(grader) == 36 and all(x["original"] == "failed" and x["reference"] == "passed" for x in grader)
        live = batch / "live.json"
        state = json.loads(live.read_bytes()) if live.is_file() else None
        grader_error = bool(state and state["trials"] and not state["active"] and not state["budget"]["stop_reason"]
                            and state["trials"][-1]["grade"] == "error"
                            and state["state"] == (state["trials"][-1]["stop"] or "grader_error"))
        if state and state["state"] != "unknown_usage" and not grader_error:
            print(state["state"], len(state["trials"]), flush=True)
            return
        count = len(state["trials"]) if state else 0
        option = ["--resume-network"]
        if "--windows-route" in sys.argv:
            option.append("--windows-route")
        if "--defer-grading" in sys.argv:
            option.append("--defer-grading")
    cmd = [str(root / "desktop/node_modules/electron/dist/electron.exe"), str(here / "desktop-run.cjs"), *option]
    label = f"worker-from-{count:03}" + ("-windows" if "--windows-route" in option else "")
    with (batch / (label + ".out.log")).open("a", encoding="utf-8") as out, (
        batch / (label + ".err.log")).open("a", encoding="utf-8") as err:
        process = subprocess.run(cmd, cwd=root, stdout=out, stderr=err,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        if process.returncode:
            raise SystemExit(process.returncode)


if __name__ == "__main__":
    launch()
