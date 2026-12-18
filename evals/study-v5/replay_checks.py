"""从封存源码和候选测试复核三项机制。只运行离线回归，不读正式试次、模型凭据或工单。"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
from check_resume import check_changes


def copy_tests(label, root):
    """从 H0 恢复公共测试辅助模块，按 label 覆盖候选定义的用例，在临时 root 返回本次用例路径。"""
    check_changes(label)
    targets = []
    for archive in (r.HOME / "H0.zip", r.HOME / "differences" / label / "after.zip"):
        with ZipFile(archive) as source:
            for entry in source.namelist():
                if not entry.startswith("tests/") or not entry.endswith(".py"):
                    continue
                path = root / entry
                r.require(path.resolve().is_relative_to(root.resolve()), "测试路径越界")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(source.read(entry))
                if archive.name == "after.zip":
                    targets.append(entry)
    if label == "H3":
        targets.append("tests/runtime/test_progress.py")
    return targets


def run(label, version, digest, out):
    """按 label 选测试、version 和 digest 选源码，详细日志写入 out。返回收集和测试数，拒绝异常退出。"""
    source = r.mount(version, digest)
    key = f"{label}-on-{version}"
    # Windows 的上下文归档再嵌套运行号和长摘要。只将日志放在研究目录，临时工程用短路径。
    with TemporaryDirectory(dir=r.ROOT / ".tmp", prefix="v5-") as folder:
        root = Path(folder)
        targets = copy_tests(label, root)
        xml = out / (key + ".xml")
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "PATH", "PATHEXT", "WINDIR", "COMSPEC", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "NUMBER_OF_PROCESSORS",
        }}
        env.update(TMP=folder, TEMP=folder, PYTHONDONTWRITEBYTECODE="1")
        # 隔离临时工程，避免 Git 向上发现宿主仓库后将根级补丁视为子目录外的修改。
        env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
        sample = b"diff --git a/src.py b/src.py\n--- a/src.py\n+++ b/src.py\n@@ -1 +1 @@\n-old\n+new\n"
        probe = subprocess.run(["git", "apply", "--numstat", "-z"], input=sample, env=env, cwd=root,
                               check=True, capture_output=True, timeout=15)
        r.require(probe.stdout == b"1\t1\tsrc.py\0", "临时工程不能完整解析根级补丁")
        # 先证明实际导入的是目标快照，再收集用例，避免被本机的可编辑安装覆盖。
        script = (
            "import sys,pathlib; src=sys.argv.pop(1); sys.path[:0]=[src, str(pathlib.Path.cwd())]; "
            "import agent_harness,pytest; "
            "assert pathlib.Path(agent_harness.__file__).resolve().is_relative_to(pathlib.Path(src)); "
            "sys.exit(pytest.main(sys.argv[1:]))"
        )
        with (out / (key + ".log")).open("xb") as log:
            proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script, str(source),
                                   "-q", "-p", "no:cacheprovider", "--tb=short", "--basetemp=tmp",
                                   f"--junitxml={xml}", *targets],
                                  env=env, cwd=root, stdout=log, stderr=log, timeout=300)
        r.require(proc.returncode in (0, 1) and xml.exists(), "测试进程或用例收集异常，请查阅受限日志")
        suite = ElementTree.parse(xml).find("testsuite")
        counts = {k: int(suite.attrib[k]) for k in ("tests", "failures", "errors", "skipped")}
        r.require(counts["tests"] > 0 and not counts["errors"], "收集为空或夹具错误")
        r.mount(version, digest)
        return dict(version=version, digest=digest, targets=targets, **counts)


def replay(label, out):
    """让 label 的测试先后覆盖 H0 和原冻结实现，日志在 out。返回同题数量一致的两组结果。"""
    spec = r.read(b.spec_path(f"dev{label[-1]}"))
    r.require(spec["digests"]["H0"] == r.BASE, "需要本研究的 H0")
    results = [run(label, v, spec["digests"][v], out) for v in ("H0", label)]
    r.require(results[0]["tests"] == results[1]["tests"], "对照测试收集数量不同")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", nargs="+", choices=("H1", "H2", "H3"))
    args = parser.parse_args()
    dest = r.HOME / "qa" / ("replay-" + uuid4().hex)
    dest.mkdir(parents=True)
    print(dest, flush=True)
    result = {label: replay(label, dest) for label in dict.fromkeys(args.labels)}
    r.store(dest / "summary.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    r.require(all(not pair[1]["failures"] for pair in result.values()), "候选专项回归有失败")

