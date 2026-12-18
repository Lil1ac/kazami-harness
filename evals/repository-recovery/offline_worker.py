"""用中断试次的 SymPy 仓库和冻结执行器验证 Windows 快照唤醒，模型 HTTP 只接入内存。"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from uuid import uuid4

import httpx
import run

CASE = "sympy__sympy-21612"  # 从已登记中断试次提取宿主材料，使用独立临时 Run ID。


async def replay(mode: str, temp: Path, evidence: Path) -> None:
    """在 temp 重建真实工作树并运行至本地 SSE；mode 指定是否注入复位和启用修复，逐步落证至 evidence。"""
    sys.path.insert(0, str(run.DATA / "versions/candidate/src"))
    from agent_harness.config import prepare_task
    from agent_harness.evaluation.engine import GUIDE
    from agent_harness.evaluation.repository import RepositoryEnvironment, RepositoryExecutor
    from agent_harness.evaluation.reproduction import RepositoryDelivery
    from agent_harness.execution.local import LocalChangeStore
    from agent_harness.runtime.runner import run_task
    from agent_harness.schemas import RunConfig, RunManifest

    def log(event: str, **fields) -> None:
        """将 event 与允许的诊断字段追加至独立记录，不保存消息内容或凭据。"""
        with evidence.open("a", encoding="utf-8") as stream:
            print(json.dumps({"at": time.time(), "event": event, **fields}), file=stream)

    batch = run.read(run.DATA / "slots" / CASE / "candidate/result.json")["id"]
    source = run.RUNS / ".evaluations" / batch
    protocol = run.read(source / "protocol.json")
    config = RunConfig.model_validate(protocol["config"])
    config.context = config.context.model_copy(update=protocol["context_profiles"]["C"])
    config.system_prompt = (config.system_prompt or "") + "\n" + GUIDE
    case, = protocol["frozen"]
    repo = source / "environments" / CASE
    metadata = protocol["repository_environments"][CASE]
    assert run.sha(repo / "source.tar") == metadata["source_sha256"]
    environment = RepositoryEnvironment(case["record"], repo, config, Path(sys.executable))
    environment.baseline = metadata["git_baseline"]
    workspace = temp / "w"
    await environment.workspace(workspace)
    uid = uuid4()
    manifest = RunManifest(run_id=uid, task=prepare_task(case["prompt"], workspace, python_executable=sys.executable), config=config)
    runs = temp / "r"
    executor = RepositoryExecutor(environment, workspace, runs, config)
    executor.delivery = RepositoryDelivery(environment, workspace, temp / "entry", case["prompt"])
    begin = LocalChangeStore.begin

    def snapshot(store, run_id, root):
        """调用原版快照方法；返回前记录真实快照终态，供父进程区分工作线程和事件循环。"""
        result = begin(store, run_id, root)
        fact = run.read(runs / ".local-before" / str(run_id) / "snapshot.json")
        log("snapshot_return", status=fact["status"], reason=fact.get("error_code"))
        return result

    def local_model(request):
        """验证冻结模型客户端生成的首个请求，在内存中返回仅一条终止 SSE；不打开网络连接。"""
        body = json.loads(request.content)
        assert str(request.url) == run.NETWORK_ENDPOINT and body["model"] == config.requested_model and body["stream"]
        assert case["prompt"] in json.dumps(body["messages"], ensure_ascii=False) or any(
            case["prompt"] in str(m.get("content", "")) for m in body["messages"])
        assert (runs / str(uid) / "run.json").is_file()
        log("model_call", tools=len(body["tools"]), mode="httpx.MockTransport")
        chunk = {"id": "fixture", "model": config.requested_model, "choices": [
            {"index": 0, "delta": {"content": "离线验收结束"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")

    loop = asyncio.get_running_loop()
    def observe(_loop, context):
        """记录本机事件循环异常的系统码，供复现实验与历史故障对照。"""
        error = context.get("exception")
        log("loop_error", message=context.get("message"), winerror=getattr(error, "winerror", None))
    loop.set_exception_handler(observe)
    if mode != "control":
        # 仅在临时诊断子进程断开它自己的 asyncio 通知连接，保留真正的 IOCP 与快照代码。
        loop._csock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
        loop._csock.close()
        await asyncio.sleep(.1)
    with patch.object(LocalChangeStore, "begin", snapshot):
        outcome = await run_task(manifest, runs, "offline-fixture", executor=executor, transport=httpx.MockTransport(local_model))
    log("terminal", reason=outcome.result.stop_reason, attempts=outcome.result.http_attempts)
    # 冻结混合策略还会请求一次交付说明。所有请求都由同一个内存传输回答。
    assert outcome.result.stop_reason == "final_answer" and outcome.result.http_attempts == 2


def verify(mode: str) -> None:
    """用独立子进程执行 mode；原版在快照返回后卡住才算复现，健康和修复组须处理完整模型响应并退出。"""
    folder = run.DATA / "worker-wake"
    folder.mkdir(exist_ok=True)
    path = folder / (mode + "-" + str(uuid4()) + ".jsonl")
    env = os.environ.copy()
    env.pop("DEEPSEEK_API_KEY", None)
    with TemporaryDirectory(dir=run.DATA / "w", prefix="z") as temp:
        with subprocess.Popen([sys.executable, __file__, mode, temp, str(path)], env=env, cwd=run.ROOT) as child:
            deadline = time.monotonic() + 120
            try:
                while child.poll() is None:
                    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
                    snapshot = next((e for e in events if e["event"] == "snapshot_return"), None)
                    if mode == "original" and snapshot and time.time() - snapshot["at"] > 5:
                        assert not any(e["event"] == "model_call" for e in events)
                        assert any(e.get("winerror") == 10054 for e in events)
                        print("reproduced", path, flush=True)
                        return
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"离线验收超时：{path}")
                    time.sleep(.1)
                if child.returncode or mode == "original":
                    raise RuntimeError(f"离线验收结果与预期不符：{path}")
                print("passed", path, flush=True)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("control", "original", "fixed"))
    parser.add_argument("temp", nargs="?", type=Path)
    parser.add_argument("evidence", nargs="?", type=Path)
    args = parser.parse_args()
    if args.temp is None:
        verify(args.mode)
    else:
        job = replay(args.mode, args.temp, args.evidence)
        if args.mode == "fixed":
            run.run_worker(job)
        else:
            asyncio.run(job)
