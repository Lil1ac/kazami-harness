"""只用已公开开发题和既有镜像验证命令恢复、后台页面和实际送评文件。"""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agent_harness.evaluation.repository import RepositoryEnvironment, RepositoryExecutor
from agent_harness.evaluation.reproduction import RepositoryDelivery, patch_paths

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "repository-entry"))
from verify import Allow, DJANGO, PROBE, PYTHON, RECORDS, ROOT, read, save, settings


async def run() -> None:
    """在新目录执行零模型请求的离线试次，将断言、最终补丁和官方输出保留在宿主。"""
    root = ROOT / ".runtime/hv3/offline" / uuid4().hex[:8]
    record = read(RECORDS / (DJANGO + ".json"))
    env = RepositoryEnvironment(record, root / "env", settings(), PYTHON)
    previous = read(ROOT / ".runtime/hv2/offline" / DJANGO / "receipt.json")
    image = previous["image_id"]
    # 首先核实本机缓存，离线验收不在镜像缺失时触发下载。
    assert (await env.checked(["docker", "image", "inspect", "--format", "{{.Id}}", image])).strip() == image
    history = ROOT / ".runtime/hv2"
    preflight = read(history / "slots" / DJANGO / "preflight.json")
    expected = read(history / "r/.evaluations" / preflight["id"] / "report.json")["environments"][DJANGO]
    assert expected["image_id"] == image
    await env.prepare(expected)
    with TemporaryDirectory(dir=root) as parent:
        tree = Path(parent) / "w"
        await env.workspace(tree)
        await env.start_session(tree)
        try:
            executor = RepositoryExecutor(env, tree, root / "runs", settings())
            executor.permissions = Allow()
            executor.deadline = asyncio.get_running_loop().time() + 900
            delivery = RepositoryDelivery(env, tree, root / "entry", record["problem_statement"])
            executor.delivery = delivery

            async def command(*argv: str) -> dict:
                """经正式工具入口执行 argv，返回成功数据；工具失败时保留真实回执。"""
                result = await executor.execute("run_command", json.dumps({"argv": argv}))
                assert result["ok"], result
                return result["data"]

            # 故意启动长寿命子进程并记录启动次数，确认超时没有留下进程或重新执行命令。
            await command("bash", "-c", "echo preserved >/tmp/marker && echo retained >unselected.txt")
            with (tree / "django/forms/fields.py").open("ab") as stream:
                stream.write(b"\n# offline tracked marker\n")
            executor.inner.config.limits.command_timeout_seconds = 2
            stop = await executor.execute("run_command", json.dumps({"argv": ["bash", "-c",
                "echo once >>/tmp/attempts; echo partial-output; sleep 413 & echo $! >/tmp/child; wait"]}))
            assert not stop["ok"] and stop["data"]["recovered"] and "partial-output" in stop["data"]["stdout"], stop
            assert "partial-output" in stop["data"]["output_tail"]["stdout"]
            executor.inner.config.limits.command_timeout_seconds = 120
            await command("bash", "-c", 'test "$(cat /tmp/marker)" = preserved && test "$(cat unselected.txt)" = retained && '
                          'test "$(wc -l </tmp/attempts)" -eq 1 && ! pgrep -f "^sleep 413$" && '
                          'tail -1 django/forms/fields.py | grep -q "offline tracked marker"')
            await command("git", "restore", "django/forms/fields.py")
            script = "_harness_repro_src.py"
            (tree / script).write_bytes(PROBE.read_bytes())
            assert (await command("harness-reproduce", script))["baseline"]["status"] == "failed"
            await command("harness-reproduce", script)
            assert delivery.baseline_reuses == 1 and delivery.attempt == 1
            (tree / "unselected.txt").unlink()
            executor.batch_count = 7
            await executor.progress_feedback()
            assert delivery.progress[-1]["state"] == "auxiliary"
            partial = ROOT / "output/repository-entry-20261118/django-13512.patch"
            name = env.sessions[tree.resolve()]
            await env.checked(["docker", "cp", str(partial), name + ":/tmp/partial.patch"])
            await command("git", "apply", "/tmp/partial.patch")
            bad = await command("harness-deliver", *patch_paths(partial.read_bytes().decode()))
            partial_observed = bad["candidate"]["observations"]
            assert bad["status"] == "unverified"
            assert partial_observed["editable"]["actual"] == partial_observed["editable"]["expected"]
            assert partial_observed["readonly"]["actual"] != partial_observed["readonly"]["expected"]
            await command("git", "apply", "-R", "/tmp/partial.patch")
            fix = root / "reference.patch"
            fix.write_bytes(record["patch"].encode())
            await env.checked(["docker", "cp", str(fix), name + ":/tmp/reference.patch"])
            await command("git", "apply", "/tmp/reference.patch")
            good = await command("harness-deliver", *patch_paths(record["patch"]))
            assert good["status"] == "verified" and script in good["omitted"]
            with (tree / delivery.selected[0]).open("ab") as stream:
                stream.write(b"\n")
            patch = await env.patch(tree, root / "submitted.patch", delivery.selected)
            assert delivery.final(patch)["status"] == "candidate_changed"
            assert await executor.delivery_feedback() is None
            final = delivery.final(patch)
            assert final["status"] == "verified" and final["patch_sha256"] == final["submitted_sha256"]
            grade = await env.grade(patch, root / "official")
            assert grade["status"] == "passed", grade
            save(root / "receipt.json", {"case_id": DJANGO, "model_calls": 0, "image": image,
                "fixture": "宿主注入已知部分修复及参考修复，最后修改空行验证补丁失效与重验",
                "timeout": stop["data"], "partial": partial_observed, "entry": final, "grade": grade["official"]})
        finally:
            await env.close_session(tree)
    print(root / "receipt.json", flush=True)


if __name__ == "__main__":
    asyncio.run(run())
