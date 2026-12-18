"""用独立的合成工程启动版本对照页。仅供本机单进程验收，不读取真实实验记录。"""

import argparse
from contextlib import chdir, contextmanager
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sys
from typing import Iterator
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI

REPO = Path(__file__).resolve().parents[2]  # 只取当前源码、构建产物和约定的临时目录位置。
sys.path.insert(0, str(REPO / "src"))

from agent_harness.evaluation import study_versions as study, versions
from agent_harness.schemas import RunConfig
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig


def project_root() -> Path:
    """新建并返回本进程独占的临时工程，拒绝通过软链接或目录联接在外部创建文件。"""
    parent = REPO
    for part in (".tmp", "test-study-ui"):
        parent /= part
        if not parent.exists():
            parent.mkdir(exist_ok=True)
        if parent.is_symlink() or parent.is_junction() or parent.resolve(strict=True) != parent:
            raise ValueError("工作台试验目录必须在仓库的普通临时目录下")
    root = parent / uuid4().hex
    root.mkdir()
    return root


def legacy_protocol(directory: Path) -> None:
    """在临时 directory 新建页面同时请求的 A/B/C 题单。仅登记虚构题号，无任何评分回执。"""
    cases = [
        dict(instance_id=f"demo-old-{i:02}", repo="example/fixture", base_commit="0" * 40,
             split="dev" if i < 4 else "test", stability=4 <= i < 10, difficulty="合成")
        for i in range(34)
    ]
    schedule = []
    # 历史协议从 0 计轮，30 道正式题轮流先手，预选的 6 题在首试后各追加两轮。
    for repeat in range(3):
        for i, case in enumerate(cases):
            if not repeat or case["stability"]:
                order = "ABC"[i % 3:] + "ABC"[:i % 3]
                schedule.extend(dict(case=case["instance_id"], repeat=repeat, arm=a) for a in order)
    plan = dict(cases=cases, schedule=schedule, excluded=[], eligible=500,
                arms={a: f"合成版本 {a}" for a in "ABC"}, archives={}, revision="demo", limits={},
                approved_model_requests=0, model=None, grader="swebench==4.1.0")
    directory.mkdir(parents=True)
    (directory / "protocol.json").write_text(json.dumps(plan), encoding="utf8")


def trial(batch: str, case: str, arm: str, repeat: int = 1, *, delivered: bool = False,
          valid: bool = True, complete: bool = True, resolved: bool = False) -> dict:
    """为批次 batch 内的虚构题号 case、版本 arm 和轮次 repeat（默认首试）返回独立合成回执。

    valid、complete 分别表示质量可判、计量齐全，默认都为真。默认未交付，delivered 表示正常交付，
    resolved 还可单独模拟补丁通过但未按时交付。所有请求与用量均为展示数字。
    """
    report = f"{batch}-{case}-{arm}-{repeat}"
    return dict(batch=batch, case=case, arm=arm, repeat=repeat, report=report,
                valid=valid, delivered=delivered, resolved=resolved or delivered,
                verified=None if arm == "M" else delivered, complete=complete,
                stop="final_answer" if delivered else "run_timeout" if valid else "grading_error",
                calls=2, responses={"demo-model": 2}, tools=3, seconds=1.5,
                tokens=120 if complete else 60, reconnects=0, peak=50,
                cached=20 if complete else None, uncached=80 if complete else None,
                rereads=None if arm == "M" else 1, patch=sha256(report.encode()).hexdigest())


def publish(root: Path, scenario: str) -> None:
    """在临时 root 写入字节一致的协议、计划及合成公告。scenario 为 running 时只发布开发明细，complete 时解封。"""
    done = scenario == "complete"
    archives = {arm: sha256(f"demo-{arm}".encode()).hexdigest() for arm in ("H0", "H1", "Hstar", "M")}
    plan = dict(study=study.STUDY, model="ecnu-plus", base=archives["H0"], max_trials=16, max_calls=960,
                limits=dict(max_model_turns=60, max_tool_calls=40), phases=dict(dev1=4, formal=12),
                cases=dict(dev=["demo-d1", "demo-d2"], ablation=[],
                           formal=["demo-f1", "demo-f2"], stability=["demo-f1"]))
    raw = json.dumps(plan, sort_keys=True).encode()
    public = root / "evals" / study.STUDY
    runtime = root / ".runtime" / study.STUDY
    public.mkdir(parents=True)
    runtime.mkdir(parents=True)
    (public / "protocol.json").write_bytes(raw)
    (runtime / "plan.json").write_bytes(raw)

    rows = [
        trial("dev1", "demo-d1", "H0", resolved=True),
        trial("dev1", "demo-d1", "H1", delivered=True),
        trial("dev1", "demo-d2", "H0", valid=False),
        trial("dev1", "demo-d2", "H1", complete=False),
    ]
    arms = ["H0", "Hstar", "M"]
    if done:
        for arm in arms:
            rows.append(trial("formal", "demo-f2", arm, valid=arm != "M"))
            for repeat in (1, 2, 3):
                rows.append(trial("formal", "demo-f1", arm, repeat, delivered=arm == "Hstar",
                                  complete=not (arm == "Hstar" and repeat == 1)))
    batches = [
        dict(id="dev1", kind="development", arms=["H0", "H1"], planned=2, eligible=2,
             repeats=1, started=4, finished=4),
        dict(id="formal", kind="formal", arms=arms, planned=3, eligible=2, repeats=3, stable=1,
             started=12 if done else 2, finished=12 if done else 1),
    ]
    # 未解封场景中另计一个已结束试次的两次请求和一个在途试次的首次请求。
    data = dict(protocol=sha256(raw).hexdigest(), requested=plan["model"], state=scenario, unsealed=done,
                active=None if done else "formal", max_trials=plan["max_trials"], max_calls=plan["max_calls"],
                started=sum(b["started"] for b in batches), calls=sum(r["calls"] for r in rows) + (0 if done else 3),
                archives=archives, batches=batches, trials=rows)
    (public / "published.json").write_text(json.dumps(data), encoding="utf8")


def reject_model(request: httpx.Request) -> httpx.Response:
    """任何模型 request 一律抛错，不产生响应或外部连接，也不记录请求内容。"""
    raise RuntimeError("工作台合成验收禁止调用模型")


@contextmanager
def fixture_app(scenario: str) -> Iterator[FastAPI]:
    """为 running 或 complete 场景生成真实应用，退出时恢复进程目录与发布路径，保留本次合成文件便于核验。"""
    root = project_root()
    legacy = root / "evals" / "versions"
    legacy_protocol(legacy)
    publish(root, scenario)
    # 历史读取器在定义时绑定了默认目录，须显式传参。新协议还要求工作目录与源码根一致。
    read_legacy = partial(versions.read_report, directory=legacy)
    with chdir(root), patch.object(study, "ROOT", root), patch.object(versions, "read_report", read_legacy):
        config = WebConfig(project_dir=root, frontend_dist=REPO / "frontend" / "dist",
                           worktrees_root=root / "trees")
        app = create_app(config, RunConfig(), root / "runs", transport=httpx.MockTransport(reject_model))
        # 复用项目的路由、中间件和下载实现。仅保留当前页面、侧栏和版本对照所需的入口。
        paths = {
            "/evaluations", "/assets/{asset_path:path}", "/api/options", "/api/jobs", "/api/work-stream",
            "/api/lab/versions", "/api/lab/versions/download/{fmt}", "/api/lab/versions/study",
            "/api/lab/versions/study/download/{fmt}",
        }
        app.router.routes[:] = [
            route for route in app.router.routes
            if (route.path in paths and route.methods == {"GET"})
            or (route.path == "/api/lab/versions/study/control" and route.methods == {"POST"})
        ]
        yield app


def main() -> None:
    """从命令行读取场景和本机端口，前台运行直至中断。仅监听 IPv4 回环，不信任代理转发的客户端地址。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("running", "complete"), required=True, help="执行中或已结束")
    parser.add_argument("--port", type=int, default=8876, help="本机未占用端口，默认 8876")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口须在 1 到 65535 之间")
    with fixture_app(args.scenario) as app:
        print(f"合成场景 {args.scenario} · {Path.cwd()}", flush=True)
        print(f"http://127.0.0.1:{args.port}/evaluations?versions", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, workers=1, ws="none")


if __name__ == "__main__":
    main()
