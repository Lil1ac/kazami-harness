"""从封存 H0 与 B、C 两份变更独立还原运行库，逐文件核验并离线检查组合。全程不读取试次。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo


ROOT = Path(__file__).resolve().parents[2]  # 仓库根目录，临时工作树限定在其 .tmp 子目录。
ABC = ROOT / "evals/abc-v1"  # 旧单项登记与独立 Git 补丁。
SOURCE = ROOT / ".runtime/abc-v1"  # 只核对候选源码 ZIP 与修改前测试快照。
BASE = ROOT / ".runtime/study-v5/H0.zip"  # 唯一产品源码基线。
COMBINED = ROOT / ".runtime/bc-v1"  # 只核对 BC.zip 和实际挂载的 BC/src。
PREFIX = "src/agent_harness/"  # 候选归档只允许此目录下的文件。
# 先钉住旧登记与文件清单，再相信其内的前后摘要。旧工作树只提供测试。
STAMP = {
    ABC / "seal.json": "1cf24ed3686e8d57f90f9e3201b94607d0e93321fd385ab9a481cef22739b5b0",
    ABC / "variants/B.json": "a792dfcaa08b71ee13f0cc7953f0204ca8f928e8778b85813cf6f530d8e2c1f5",
    ABC / "variants/C.json": "5b52c68aa65fb534596b9fb7b0d474385001746d639eb70b9a7077e64a5be0e6",
    SOURCE / "before.zip": "52397edb04086ef967636aa5d8234846b88410e1c9480b9efcf26967c26629d7",
}
TARGETS = {
    "B": ("tests/context/test_read_checkpoint.py",),  # 归档、精确回读与按来源计量。
    "C": ("tests/runtime/test_delivery_budget.py", "tests/runtime/test_progress.py"),  # 复验预留与真实进度。
}


def require(condition: bool, reason: str) -> None:
    """检查 condition，失败时以 reason 终止，不接受缺失原件或跳过测试。"""
    if not condition:
        raise ValueError(reason)


def digest(raw: bytes) -> str:
    """返回原始字节 raw 的 SHA-256，不变更换行和编码。"""
    return hashlib.sha256(raw).hexdigest()


def members(path: Path, prefix: str, *, exact: bool = False) -> dict[str, bytes]:
    """从 path 只读取得 prefix 下的文件名和内容。exact 为真时拒绝其他成员，发现重复或越界即失败。"""
    with ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.startswith(prefix) and not n.endswith("/")]
        require(names and len(names) == len({n.casefold() for n in names})
                and (not exact or len(names) == len(archive.namelist())), "归档成员缺失、重复或多余")
        require(all(Path(n).as_posix() == n and not Path(n).drive and ".." not in Path(n).parts for n in names),
                "归档成员路径不安全")
        return {n: archive.read(n) for n in names}


def disk(root: Path) -> dict[str, bytes]:
    """核对 root 下源码和测试的实际文件集，拒绝链接、路径跳转，返回相对路径到原始字节的映射。"""
    require(root.resolve() == root and not root.is_symlink(), "工作树根目录异常")
    result = {}
    for item in root.rglob("*"):
        require(item.resolve() == item and not item.is_symlink(), "工作树含链接或跳转")
        if item.is_file():
            result[item.relative_to(root).as_posix()] = item.read_bytes()
    return result


def rebuild(temp: Path, env: dict[str, str]) -> dict[str, bytes]:
    """将 H0、旧测试逐文件放入空目录 temp，以隔离环境 env 顺序应用两份补丁，返回精确组合源码。"""
    require(all(digest(p.read_bytes()) == stamp for p, stamp in STAMP.items()), "旧签发材料变化")
    seal = json.loads((ABC / "seal.json").read_bytes())
    require(digest(BASE.read_bytes()) == seal["archives"]["H0"], "H0 摘要不符")
    original = members(BASE, PREFIX)
    files = original | members(SOURCE / "before.zip", "tests/")
    for name, data in files.items():
        target = temp / name
        require(target.resolve() == target and target.is_relative_to(temp), "解包路径越界")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
    changed = set()
    for arm, tests in TARGETS.items():
        manifest = json.loads((ABC / f"variants/{arm}.json").read_bytes())
        code = seal["changes"][arm]
        patch = (ABC / f"variants/{arm}.patch").read_bytes()
        archive = SOURCE / f"{arm}.zip"
        require(digest(archive.read_bytes()) == manifest["archive"] == seal["archives"][arm]
                and digest(patch) == manifest["patch"] and set(manifest["files"]) == set(code) | set(tests)
                and all(manifest["files"][n] == info for n, info in code.items())
                and changed.isdisjoint(manifest["files"]), "候选不独立或补丁登记不符")
        frozen = members(archive, PREFIX, exact=True)
        require(set(frozen) == set(original) | set(code)
                and all(frozen[n] == data for n, data in original.items() if n not in code), "单项候选混入未知源码")
        for name, info in manifest["files"].items():
            require((digest(files[name]) if name in files else None) == info["before"], "补丁前像不符")
        # 只在临时目录使用已核验的补丁字节；关闭向上发现主仓库，避免操作主工作树。
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", "-"],
                       input=patch, cwd=temp, env=env, timeout=30, check=True)
        current = disk(temp)
        delta = {n for n in current.keys() | files.keys() if current.get(n) != files.get(n)}
        require(delta == set(manifest["files"]) and all(digest(current[n]) == manifest["files"][n]["after"]
                for n in delta) and all(current[n] == frozen[n] for n in code), "补丁后像或额外变动不符")
        files = current
        changed.update(delta)
    combined = {k: v for k, v in files.items() if k.startswith(PREFIX)}
    require(combined.keys() - original.keys() == {PREFIX + "context/read_checkpoint.py",
            PREFIX + "runtime/delivery_budget.py"}, "两个新增模块缺失或出现其他新增源码")
    return combined


def smoke(root: Path, submit: bool) -> None:
    """在临时 root 内运行合成会话。submit 选择复验或继续读取，校验同轮归档、留位、回读及最终证明。"""
    from unittest.mock import patch
    import httpx
    from tests.helpers.streaming import model_stream_response
    from tests.runtime import test_delivery_budget as fixture

    create = fixture._manifest
    originals = {}  # 仅保留本次合成会话中模型最初看到的文件回执，供逐字节回读校验。
    recovered = None  # 归档后实际回读的工具编号。

    def manifest(workspace, **limits):
        """为临时 workspace 写入独立大页，沿用合成用例的 limits 并返回混合预算配置。"""
        data = create(workspace, **limits)
        data.config.context.compression = "hybrid"
        data.config.context.budget_projection = True
        data.config.context.root_handoff = True
        for i in range(18):
            (workspace / f"page{i}.py").write_text("x" * 6000 + str(i), encoding="utf-8")
        return data

    def transport(replies, requests):
        """使用固定 replies 与一次动态回读，向 requests 记录本地请求，返回不联网的模拟传输。"""
        def respond(request):
            """根据 request 当前可见引用选择回读，返回合成响应，任何不匹配都使测试失败。"""
            nonlocal recovered
            body = json.loads(request.content)
            requests.append(body)
            for message in body["messages"]:
                if message["role"] != "tool" or not message["tool_call_id"].startswith("page"):
                    continue
                data = json.loads(message["content"])["data"]
                if "context_reference" not in data:
                    originals[message["tool_call_id"]] = message["content"]
                elif len(requests) == 21:
                    recovered = message["tool_call_id"]
                    args = {"reference": data["context_reference"], "max_bytes": 16384}
                    restore = fixture._call("recover", "read_context", args)
                    second = fixture.deliver() if submit else fixture.read("retry")
                    return model_stream_response(200, json=fixture._reply(restore, second))
            return model_stream_response(200, json=replies[len(requests)-1])
        return httpx.MockTransport(respond)

    root.mkdir()
    replies = [fixture._reply(fixture.write())]
    replies += [fixture._reply(fixture._call(f"page{i}", "read_file", {"path": f"page{i}.py"})) for i in range(18)]
    replies += [fixture._reply(fixture.write("skip", "never.py"), fixture.read("drop")),
                fixture._reply(answer="缺少归档引用"), fixture._reply(answer="合成会话结束")]
    with patch.object(fixture, "_manifest", manifest), patch.object(fixture, "_transport", transport):
        result, requests, events, progress, _ = fixture.scenario(root, replies, tools=21, turns=32)
    checkpoints = {e.payload["model_turn"] for e in events if e.type == "context_action"
                   and e.payload.get("reason") == "read_checkpoint"}
    require(len(checkpoints) == 1 and sum(p["reason"] == "delivery_replan" for p in progress) == 1
            and not (root / "work/never.py").exists(), "未同时触发归档和原子退回")
    restored = [e.payload["result"]["data"]["content"] for e in events if e.type == "tool_result"
                and e.payload["call_id"] == "recover"]
    require(recovered in originals and restored == [originals[recovered]], "重选后归档回读不精确")
    checks = {e.seq: e.payload for e in events if e.type == "context_checked"}
    starts = [e.payload for e in events if e.type == "model_request_started"]
    require(result.model_turns == len(starts) == len(requests) == 22 and result.tool_calls == 21
            and all(sum(s["source_bytes"].values()) == checks[s["input_check_seq"]]["input_bytes"] for s in starts)
            and not requests[-1].get("tools"), "组合计量或末轮约束不符")
    require(result.stop_reason == ("final_answer" if submit else "max_tool_calls")
            and progress[-1]["verified_sha256"] == (fixture.SHA if submit else None), "验证证据和停止状态不符")
    print("smoke", "verified" if submit else "unverified", "checkpoint", *checkpoints,
          "replans=1 exact_readback=1 tools=21 turns=22", flush=True)


def exercise() -> None:
    """只在隔离子解释器内运行两条合成会话与补丁中的原测试，拒绝从当前开发工作树导入产品代码。"""
    root = Path.cwd()
    require(root.parent == ROOT / ".tmp" and root.name.startswith("bc-check-"), "测试必须在指定临时目录运行")
    # tests 是命名空间包。仅把临时目录放首位不足以隔离，因为 pytest 会向上发现主仓库配置并重排路径。
    sys.path[:] = [str(root / "src"), str(root), *(entry for entry in sys.path
                   if entry and Path(entry).resolve() not in {ROOT, ROOT / "src"})]
    import agent_harness
    from tests.runtime import test_delivery_budget
    import pytest

    require(Path(agent_harness.__file__).resolve().is_relative_to(root / "src")
            and Path(test_delivery_budget.__file__).resolve().is_relative_to(root / "tests"), "测试加载路径污染")
    smoke(root / "verified", True)
    smoke(root / "unverified", False)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    result = pytest.main(["-c", "pytest.ini", "--confcutdir=.", "-q", "--tb=short",
                          "-p", "no:cacheprovider", "--basetemp=tmp",
                          *TARGETS["B"], *TARGETS["C"]])
    for name, module in tuple(sys.modules.items()):
        if name.startswith(("agent_harness.", "tests.")) and getattr(module, "__file__", None):
            require(Path(module.__file__).resolve().is_relative_to(root), f"组合测试加载了临时树之外的模块 {name} {module.__file__}")
    raise SystemExit(result)


def main(action: str) -> None:
    """按 action 在 D 盘临时树重建，verify/test 要求与实际组合完全一致，rebuild/test 再运行离线用例。"""
    parent = ROOT / ".tmp"
    require(parent.resolve() == parent and not parent.is_symlink(), "临时工作区不是本地目录")
    with TemporaryDirectory(dir=parent, prefix="bc-check-") as temporary:
        temp = Path(temporary)
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "PROGRAMDATA", "PROGRAMFILES", "NUMBER_OF_PROCESSORS",
        }}
        env.update(TEMP=temporary, TMP=temporary, GIT_CEILING_DIRECTORIES=str(parent),
                   PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        files = rebuild(temp, env)
        target = temp / "BC.zip"
        with ZipFile(target, "x") as archive:
            for name in sorted(files):
                archive.writestr(ZipInfo(name), files[name], compress_type=ZIP_DEFLATED)
        print("reconstructed", len(files), "files", digest(target.read_bytes()), flush=True)
        if action in {"verify", "test"}:
            actual = COMBINED / "BC.zip"
            require(members(actual, PREFIX, exact=True) == files == disk(COMBINED / "BC")
                    and actual.read_bytes() == target.read_bytes(),
                    "组合归档、挂载与独立重建不一致")
            print("verified", len(files), "files", digest(actual.read_bytes()), flush=True)
        if action in {"rebuild", "test"}:
            child = "import runpy,sys; runpy.run_path(sys.argv[1])['exercise']()"
            subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", child, str(Path(__file__).resolve())],
                           cwd=temp, env=env, timeout=240, check=True)
    require(not temp.exists(), "临时组合工作树未清理")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["rebuild", "verify", "test"])
    main(parser.parse_args().action)
