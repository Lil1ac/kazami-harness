"""在三个隔离进程中回放同一文件任务，校验版本选择、原生循环、产物和统一外部判定。"""

import asyncio
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]  # 调度器所在工作区。
DATA = ROOT / ".runtime/v4"  # 每次验收使用独立输出目录。
TASK = "读取 app.log，将 ERROR 行数作为整数写入 count.txt。"  # 三组收到同一任务。
SOURCE = "WARN retry\nERROR one\nERROR two\n"  # 固定起点，不提供答案文件。


def worker(arm, directory):
    """在 directory 的冻结源码上运行 arm 一次；模型响应固定，拒绝回落到已安装工作树。"""
    source = directory.parent / ("C" if arm == "A" else arm)
    sys.path[:0] = [str(source / "src"), str(source)]
    import httpx
    from tests.runtime.test_runner import call, manifest, response, run_script
    from agent_harness.runtime import runner
    from agent_harness.evaluation.mini import run_mini

    if not Path(runner.__file__).resolve().is_relative_to(source):
        raise ValueError("冻结的执行器未加载")
    folder = directory / "task"
    folder.mkdir()
    (folder / "app.log").write_text(SOURCE, encoding="utf8")
    spec = manifest(folder)
    spec.task.prompt = TASK
    spec.config.tools = ["read_file", "write_file"]
    if arm == "A":
        class Environment:
            """只识别一条固定的模拟命令，真实运行 mini 的解析、循环和提交检测。"""
            image = "offline"  # 不执行用户命令，不使用仓库镜像。

            async def command(self, path, command, seconds, **kwargs):
                """核对工作区 path、命令 command 和秒数 seconds，忽略额外环境选项，返回提交输出。"""
                if path != folder or command[-1] != "count-fixture" or seconds <= 0:
                    raise ValueError("非预期模拟命令")
                (path / "count.txt").write_text("2", encoding="utf8")
                return dict(exit_code=0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\ncount.txt", stderr="")

            def full_stdout(self, result):
                """返回模拟进程 result 的完整输出。"""
                return result["stdout"]

        def answer(request):
            """对本地 request 返回一条原生 Bash 调用，不建立外部连接。"""
            return httpx.Response(200, json=response(call("submit", "bash", '{"command":"count-fixture"}')))

        result, _ = asyncio.run(run_mini(spec.config, Environment(), folder, str(spec.run_id), TASK, None,
            "offline", directory / "trajectory.json", transport=httpx.MockTransport(answer)))
    else:
        outcome, _, _ = run_script(spec, directory / "runs", [
            response(call("read")), response(call("write", "write_file", '{"path":"count.txt","content":"2"}')),
            response(content="已完成。")])
        result = outcome.result
    receipt = dict(arm=arm, status=result.execution_status, tools=result.tool_calls,
                   scripted_turns=result.model_turns, external_requests=0)
    (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf8")


def probe():
    """逐一核对两份归档，按冻结的首题组序调度模拟任务，在进程外验收文件内容并保存三组回执。"""
    plan = json.loads(Path(__file__).with_name("protocol.json").read_bytes())
    if plan["arms"]["A"] != "mini-SWE-agent " + version("mini-swe-agent"):
        raise ValueError("本地 mini-SWE-agent 与冻结版本不符")
    root = DATA / "probe" / uuid4().hex[:8]
    root.mkdir(parents=True)
    for arm in ("B", "C"):
        archive = DATA / f"{arm}.zip"
        if hashlib.sha256(archive.read_bytes()).hexdigest() != plan["archives"][arm]:
            raise ValueError("源码归档变化")
        with ZipFile(archive) as stream:
            for item in stream.namelist():
                if item.startswith(("src/", "tests/")) and item.endswith((".py", ".toml")):
                    stream.extract(item, root / arm)
    facts = []
    for slot in plan["schedule"][:3]:
        arm = slot["arm"]
        directory = root / ("run-" + arm)
        directory.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith(("_API_KEY", "_API_TOKEN"))}
        env.update(MSWEA_GLOBAL_CONFIG_DIR=str(directory / "mini"), MSWEA_SILENT_STARTUP="1")
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), arm, str(directory)],
                       cwd=directory, env=env, timeout=90, check=True)
        receipt = json.loads((directory / "receipt.json").read_bytes())
        task = directory / "task"
        expected = str(sum(line.startswith("ERROR") for line in SOURCE.splitlines()))
        if (receipt["arm"] != arm or receipt["external_requests"] or
                receipt["status"] != "completed" or receipt["tools"] < 1 or
                (task / "count.txt").read_text().strip() != expected or (task / "app.log").read_text() != SOURCE):
            raise ValueError(f"{arm} 未通过固定任务预检")
        facts.append(receipt)
    output = dict(run=root.name, archives=plan["archives"], facts=facts)
    (DATA / "probe.json").write_text(json.dumps(output, indent=2), encoding="utf8")
    print(facts)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        probe()
    else:
        worker(sys.argv[1], Path(sys.argv[2]))
