"""小批执行已冻结的 SWE-bench 零模型预检。只回收本轮拉取、身份未变的官方镜像标签。"""

import argparse
import asyncio
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import UUID, uuid4

from agent_harness.config import load_config
from agent_harness.evaluation.engine import evaluate
from agent_harness.evaluation.models import Experiment, preset_groups
from agent_harness.evaluation.preflight import make_certificate
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.versions import validate_plan

ROOT = Path(__file__).resolve().parents[2]  # 数据和工作副本均留在项目所在盘。
DATA = ROOT / ".runtime/v4"  # 不复用历史批次目录。
PLAN = Path(__file__).with_name("protocol.json")  # 仅允许此固定协议中的题。
SWE = ROOT / ".runtime/swe-env/Scripts/python.exe"  # 独立安装 4.1.0 的评分解释器。


def identity(tag):
    """读取官方镜像 tag 的不可变 ID，确实不存在时返回 None，守护进程不可用则抛错。"""
    p = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                       capture_output=True, timeout=30)
    if p.returncode and b"no such" in p.stderr.lower():
        return None
    p.check_returncode()
    return p.stdout.decode().strip()


def acquire(tag, key):
    """下载缺失的官方 tag，用 key 分开记录重试，返回本轮取得的镜像 ID 和最后日志名。"""
    for attempt in range(3):
        path = DATA / f"{key}-{uuid4().hex[:8]}.log"
        with path.open("xb") as log:
            try:
                # 原始进度只写私有日志，便于识别认证失败和中途传输停滞。
                pull = subprocess.run(["docker", "pull", tag], stdout=log, stderr=log, timeout=1200)
            except subprocess.TimeoutExpired:
                log.write(b"\nimage_pull_timeout\n")
                return identity(tag), path.name
        if not pull.returncode:
            return identity(tag), path.name
        tail = path.read_bytes()[-1024:].lower()
        if (DATA / "pause").exists() or not any(marker in tail for marker in (
            b"timeout", b"eof", b"connection reset", b"temporarily unavailable", b"bad gateway",
        )):
            break
        if attempt < 2:
            time.sleep(10 * (attempt + 1))
    return None, path.name


async def precheck(row, fact):
    """核对 row 的材料及 fact 中的官方规格，在新批次执行双向评分；返回无源码的结果索引。"""
    key = row["instance_id"]
    case = DATA / "cases" / key
    for name in ("record", "suite"):
        if hashlib.sha256((case / f"{name}.json").read_bytes()).hexdigest() != row[name + "_sha256"]:
            raise ValueError("冻结题目已变化")
    config = load_config(None, {}, defaults=dict(
        memory=dict(use=False, capture=False), tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        permission_policy=dict(command="allow", verification="allow"),
        limits=dict(max_model_turns=60, max_http_attempts_per_turn=1, run_timeout_seconds=1200)))
    report = await evaluate(case / "suite.json", config, Experiment(split=row["split"], groups=preset_groups(["off"])),
                            DATA / "runs", DATA / "w", "", preflight_only=True, swe_python=SWE)
    folder = DATA / "runs/.evaluations" / report["id"]
    result = dict(status="failed", report=report["id"], reason=report["stop_reason"])
    if report["state"] == "preflight_passed":
        cert = make_certificate(folder)
        env = cert["environments"][key]
        if env["image"] != fact["image"] or env["grader_sha256"] != fact["script"]:
            raise ValueError("官方评分规格或镜像标签变化")
        result.update(status="passed", image_id=env["image_id"])
    return result


def process(item, fact):
    """预检 item，fact 提供脚本摘要；只对明确不存在的镜像负责拉取和回收。"""
    key = item["instance_id"]
    tag = fact["image"]
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+__[a-zA-Z0-9_.-]+-\d+", key)
            or tag != "swebench/sweb.eval.x86_64." + key.lower().replace("__", "_1776_") + ":latest"):
        raise ValueError("题号与官方镜像不匹配")
    image = identity(tag)
    owned = image is None
    if image is None:
        image, log = acquire(tag, key)
        if not image:
            return dict(status="download", log=log)
    if not image:
        raise RuntimeError("拉取后找不到镜像 ID")
    try:
        return asyncio.run(precheck(item, fact))
    finally:
        if owned and identity(tag) == image:
            # 仅删除刚获取的标签。不强制、不碰其他容器、不清理共享缓存。
            subprocess.run(["docker", "image", "rm", "--no-prune", tag], check=True, timeout=180,
                           stdout=subprocess.DEVNULL)


def run(limit, workers):
    """同仓库分批复用下载层，最多执行 limit 题，workers 限制并发，暂停时等待在途任务清理。"""
    plan = json.loads(PLAN.read_bytes())
    validate_plan(plan)
    facts = json.loads((DATA / "specs.json").read_bytes())
    state = DATA / "containers.json"
    results = json.loads(state.read_bytes()) if state.exists() else {}
    todo = []
    for row in plan["cases"]:
        key = row["instance_id"]
        entry = results.get(key, {})
        if entry.get("status") == "passed":
            folder = DATA / "runs/.evaluations" / str(UUID(entry["report"]))
            cert = make_certificate(folder)
            if (cert != json.loads((folder / "preflight-certificate.json").read_bytes())
                    or cert["environments"][key]["grader_sha256"] != facts[key]["script"]
                    or cert["environments"][key]["image_id"] != entry["image_id"]):
                raise ValueError("已有证书发生变化，禁止复用")
        elif entry.get("reason") != "invalid_case":
            # 评分已经否决的题保留原结论，恢复时只补未执行题与基础设施故障。
            todo.append(row)
    order = list(dict.fromkeys(r["repo"] for r in todo))
    # 只改离线准备先后顺序，不改变正式模型试次顺序或划分。
    # 以仓库为键稳定排序，未获取过的题优先，网络故障留待本轮后段重试。
    todo.sort(key=lambda r: (r["instance_id"] in results, order.index(r["repo"])))
    todo = todo[:max(0, limit)]
    jobs, stop, unavailable = {}, None, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # 允许后一题的下载与前一题的评分重叠，暂停或故障时先回收并登记所有在途试次。
        while todo or jobs:
            while todo and len(jobs) < workers and not stop and not (DATA / "pause").exists():
                if min(shutil.disk_usage(drive).free for drive in (ROOT, "C:/")) < 10 * 1024**3:
                    stop = "可用空间不足 10 GiB，停止拉取"
                    break
                row = todo.pop(0)
                key = row["instance_id"]
                jobs[pool.submit(process, row, facts[key])] = key
                print("start", key, flush=True)
            if not jobs:
                break
            for future in wait(jobs, return_when=FIRST_COMPLETED).done:
                key = jobs.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    stop = f"{key} 环境或清理异常 {type(exc).__name__}，请核对原件"
                    result = dict(status="failed", reason="preflight_environment")
                    print(str(exc)[:240], flush=True)
                results[key] = result
                atomic_json(state, results)
                print(key, result, flush=True)
                unavailable = unavailable + 1 if result["status"] == "download" else 0
                if unavailable >= max(3, workers):
                    stop = "连续三题下载失败，检查网络和镜像供应"
    if stop:
        raise RuntimeError(stop)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=34, help="一次最多处理的题数")
    parser.add_argument("--workers", type=int, choices=[1, 2, 3], default=2, help="并行准备的题数")
    args = parser.parse_args()
    run(args.limit, args.workers)
