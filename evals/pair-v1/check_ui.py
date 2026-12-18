"""用真实只读 HTTP 服务和本机无头浏览器验收候选行为报告。默认必须使用已执行的离线样例。"""

import argparse
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from uuid import NAMESPACE_URL, uuid5

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[2]  # 只读取应用源码和已完成的前端构建。数据目录另行隔离。
OUT = ROOT / "output/pair-v1/ui"  # 临时浏览器、测试根和最终脱敏回执的唯一工作目录。
SAMPLE = OUT.parent / "sample.json"  # 由离线候选执行产生的七字段对象列表，不读取真实试次。
sys.path.insert(0, str(ROOT / "src"))
from agent_harness.config import RunConfig
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig


STATES = {"passed", "failed", "missing", "stale", "error", "pending"}  # 主例、相邻行为的可公开状态。
VALUES = {
    "primary": STATES, "neighbor": STATES, "kind": {"none", "repair", "preserve"},
    "timing": {"before", "after", "unknown"},
    "reason": {"none", "absent", "duplicate", "unlocated", "invalid", "removed", "changed", "execution", "stale"},
}  # 只允许预先约定的枚举。额外字段或原文进入样例时拒绝运行。
PRIVATE = "PAIR_PRIVATE_4729"  # 隔离数据中伪造的私有字段标志，不包含任何真实命令、凭据或观察。
ROUTES = {
    "/evaluations", "/evaluations/{evaluation_id}", "/assets/{asset_path:path}", "/api/options", "/api/jobs",
    "/api/work-stream", "/api/evaluations", "/api/evaluations/{identifier}",
    "/api/evaluations/{identifier}/behavior-pairs.json",
}  # 仅开放页面静态资源、基础状态和报告 GET。版本页、模型、操作及原件接口均不可达。


def require(ok, label):
    """检查条件 ok，不满足时仅抛出安全的中文 label，不记录原始数据。正常时无返回值。"""
    if not ok:
        raise ValueError(label)


def load_samples(synthetic):
    """返回离线样例及原文件摘要。synthetic 为真时只做合成自测，缺省必须提供有效的候选样例。"""
    if synthetic:
        return [], None
    require(SAMPLE.is_file() and SAMPLE.resolve() == SAMPLE and SAMPLE.stat().st_size <= 128 * 1024,
            "缺少有效的离线候选样例")
    raw = SAMPLE.read_bytes()
    rows = json.loads(raw)
    require(isinstance(rows, list) and 1 <= len(rows) <= 128, "候选样例必须是非空列表")
    for pair in rows:
        require(isinstance(pair, dict) and set(pair) == set(VALUES) | {"version", "feedback"}
                and type(pair["version"]) is int and 0 < pair["version"] < 2**53 and type(pair["feedback"]) is bool
                and all(type(pair[key]) is str and pair[key] in choices for key, choices in VALUES.items()),
                "样例含未批准字段或状态")
    require({pair["neighbor"] for pair in rows} == STATES, "候选样例缺少必要的相邻行为状态")
    return rows, hashlib.sha256(raw).hexdigest()


def identifier(key):
    """按合成标签 key 返回稳定 UUID，仅用于当前临时根下的报告及行。"""
    return str(uuid5(NAMESPACE_URL, "pair-ui/" + key))


def write(path, value):
    """将隔离数据 value 写到新建的临时文件 path，父目录可缺失，已有文件拒绝覆盖，无返回值。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as stream:
        json.dump(value, stream, ensure_ascii=False)


def fixture(root, samples):
    """在隔离项目 root 内构造只读报告，前几条使用 samples 的真实脱敏状态。返回期望导出与刷新版本。"""
    # 仅自测时模拟六种状态。正式样例全部保留原顺序、值和版本，只额外加一条模拟刷新记录。
    controls = [
        ("passed", "failed", "preserve", "before", "none", 1, True),
        ("passed", "passed", "repair", "after", "none", 2, False),
        ("passed", "missing", "none", "unknown", "absent", 1, False),
        ("stale", "stale", "repair", "before", "stale", 3, False),
        ("error", "error", "preserve", "after", "execution", 1, False),
        ("pending", "pending", "repair", "before", "none", 1, False),
    ]
    if samples:
        controls = controls[-1:]
    pairs = samples + [dict(primary=a, neighbor=b, kind=kind, timing=timing, reason=reason, version=version,
                            feedback=feedback) for a, b, kind, timing, reason, version, feedback in controls]
    report_id = identifier("report")
    trials, expected = [], []
    for n, pair in enumerate(pairs):
        run = identifier("trial-" + str(n))
        label = "候选观察" if n < len(samples) else "模拟刷新" if n == len(pairs) - 1 else "模拟状态"
        # 用独立的模拟评分标志检查页面不会把两项行为通过等同于官方通过。
        passed = pair["primary"] == "passed" and pair["neighbor"] in {"passed", "missing"}
        status = "candidate_changed" if "stale" in (pair["primary"], pair["neighbor"]) else (
            "verified" if passed else "unverified")
        probe = dict(command=PRIVATE, output=PRIVATE, observations={PRIVATE: dict(actual=PRIVATE, expected=PRIVATE)})
        entry = dict(status=status, entry_kind="self", behavior_pair=pair, preview=PRIVATE, files=[PRIVATE],
                     repro_paths=[PRIVATE], next_action=PRIVATE, baseline=dict(probe, status="failed"))
        # 待验和过期都没有当前版本可用的候选观察。不要用“问题仍存在”替代缺失状态。
        states = {pair["primary"], pair["neighbor"]}
        if not states & {"pending", "stale"}:
            result = "error" if "error" in states else "passed" if passed else "failed"
            entry["candidate"] = dict(probe, status=result)
        trials.append(dict(run_id=run, case_id=f"{label} {n + 1:02d}", strategy="pair", repeat=0,
                           entry=entry, execution_status="completed" if passed else "failed", success=False,
                           stop_reason=None if passed else "entry_unverified", run_available=False,
                           grade=dict(status="failed", stdout=PRIVATE, stderr=PRIVATE, reason=PRIVATE),
                           known_tokens=0, usage_complete=True, model_calls=0, http_attempts=0))
        expected.append(dict(run_id=run, entry=dict(behavior_pair=pair)))
    common = dict(created_at="2026-12-13T00:00:00Z", state="completed", mode="scripted", model="离线校验",
                  experiment=dict(split="dev", repeats=1), summary=dict(groups=[], paired=[]))
    initial = dict(common, id=report_id, name="行为对照 · 离线验收（模拟独立评分）", trials=trials)
    store = root / "runs/.evaluations"
    write(store / report_id / "report.json", initial)
    write(store / identifier("ordinary") / "report.json", dict(common, id=identifier("ordinary"), name="普通报告", trials=[]))
    write(store / identifier("internal") / "report.json",
          dict(initial, id=identifier("internal"), name=PRIVATE, internal=True))
    # 页面打开后才原子切换该模拟记录。无需新增写接口，浏览器只执行产品现有的 GET。
    update = dict(pairs[-1], primary="passed", neighbor="failed", reason="changed", version=2, feedback=True)
    trials[-1]["entry"]["behavior_pair"] = update
    trials[-1]["entry"]["candidate"] = dict(status="failed", command=PRIVATE, output=PRIVATE)
    write(root / "revision.json", initial)
    current = dict(id=report_id, trials=expected)
    revised = dict(current, trials=[*expected[:-1], dict(expected[-1], entry=dict(behavior_pair=update))])
    write(root / "expected.json", dict(current=current, revised=revised, ordinary=identifier("ordinary"), private=PRIVATE))
    return current, revised


def forbidden(request):
    """任何来自应用的模型请求 request 均立即失败，不记录请求、不发往外部。"""
    raise RuntimeError("离线报告验收禁止调用模型")


def browser(root, port):
    """启动本机浏览器检查回环服务 port，所有临时数据固定在 root。返回仅含计数的浏览器回执。"""
    node = shutil.which("node")
    require(node, "未找到本地 Node.js")
    keep = {"SYSTEMROOT", "PATH", "PATHEXT", "WINDIR", "COMSPEC", "PROGRAMDATA", "PROGRAMFILES",
            "PROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "LOCALAPPDATA"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(TMP=str(root), TEMP=str(root), TMPDIR=str(root), USERPROFILE=str(root), HOME=str(root),
               APPDATA=str(root), npm_config_offline="true")
    process = subprocess.run([node, str(Path(__file__).with_suffix(".cjs")), str(port)], cwd=root, env=env,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=100,
                             capture_output=True, encoding="utf8", errors="replace")
    if process.returncode:
        for line in process.stderr.splitlines():
            if line.startswith("诊断 "):
                print(line)
        message = next((s for s in process.stderr.splitlines() if s.startswith("验收失败 ")), "浏览器进程异常")
        raise RuntimeError(message)
    return json.loads((root / "checked.json").read_bytes())


def check(root, samples):
    """在临时 root 通过生产应用读取 samples，核对真实下载与清单，返回计数。异常时也关闭本机服务。"""
    current, revised = fixture(root, samples)
    config = WebConfig(project_dir=root, frontend_dist=ROOT / "frontend/dist", worktrees_root=root / "trees")
    require((config.frontend_dist / "index.html").is_file(), "需先完成前端构建")
    app = create_app(config, RunConfig(), root / "runs", transport=httpx.MockTransport(forbidden))
    app.router.routes[:] = [route for route in app.router.routes if route.path in ROUTES and route.methods == {"GET"}]
    require(ROUTES <= {route.path for route in app.router.routes}, "工作台只读接口不完整")

    @app.middleware("http")
    async def same_origin(request, call_next):
        """交由 call_next 处理 request，返回仅允许同源脚本及连接的响应，拒绝临时页面上的第三方脚本。"""
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; connect-src 'self'; frame-src 'none'; object-src 'none'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:"
        )
        return response

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        # 隔离验收只需已挂载的查询接口，禁用生产启动时的任务恢复、自动化与后台队列。
        server = uvicorn.Server(uvicorn.Config(app, ws="none", lifespan="off", log_level="error",
                                               proxy_headers=False, timeout_graceful_shutdown=2))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started or not thread.is_alive():
                    break
                time.sleep(.05)
            require(server.started, "隔离服务启动失败")
            result = browser(root, sock.getsockname()[1])
            for filename, expected in (("before.json", current), ("after.json", revised)):
                require(json.loads((root / filename).read_bytes()) == expected, "下载内容与样例不一致")
            blocked = result.get("injected_scripts_blocked")
            require(type(blocked) is int and blocked >= 0 and result == dict(
                rows=len(current["trials"]), downloads=2, refreshed=True, ordinary=True, other_blocked=0, grades=True,
                private_fields=0, injected_scripts_blocked=blocked, external_responses=0), "浏览器未完成全部断言")
            return result
        finally:
            server.should_exit = True
            thread.join(timeout=8)


def main(synthetic):
    """synthetic 仅运行离线合成自测。缺省用候选样例，通过后保留脱敏验收回执和截图，无返回值。"""
    require(OUT.resolve() == OUT, "验收目录不能重定向")
    OUT.mkdir(parents=True, exist_ok=True)
    samples, digest = load_samples(synthetic)
    with TemporaryDirectory(dir=OUT, prefix="pair-ui-") as folder, chdir(folder):
        root = Path(folder)
        result = check(root, samples)
        receipt = dict(result, candidate_rows=len(samples), sample_sha256=digest, synthetic_only=synthetic,
                       synthetic_grade=True, simulated_refresh_rows=1)
        if not synthetic:
            write(root / "receipt.json", receipt)
            for name in ("list.png", "detail.png", "receipt.json"):
                (root / name).replace(OUT / name)
        print("离线候选行数", len(samples), "页面试次", result["rows"], "下载核验", result["downloads"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true", help="仅使用模拟状态，不生成正式验收回执")
    main(parser.parse_args().synthetic)
