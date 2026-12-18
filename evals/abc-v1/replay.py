"""从 H0 和独立补丁离线重建单项候选，逐文件核对后只运行合成测试，不读取任何实测试次。"""

import argparse
from difflib import unified_diff
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r

TARGETS = {  # 单项特有测试文件，与实际运行的候选源代码一并归档。
    "A": ("tests/evaluation/test_behavior_review.py",),
    "B": ("tests/context/test_read_checkpoint.py",),
    "C": ("tests/runtime/test_delivery_budget.py", "tests/runtime/test_progress.py"),
}
BEFORE = r.HOME / "before.zip"  # 在动手之前保存的原工作树，不是当前工作树或 Git HEAD。
STAMP = "52397edb04086ef967636aa5d8234846b88410e1c9480b9efcf26967c26629d7"  # 原工作树摘要。
OUT = r.HERE / "variants"  # 公开源码差异与测试，排除运行目录和所有模型记录。


def changes(path, before, after):
    """把 path 在 before 与 after 两个字节版本的差异编码为独立 Git 补丁，None 表示新文件。"""
    old = before.decode("utf8").splitlines(True) if before is not None else []
    new = after.decode("utf8").splitlines(True)
    a, b = "a/" + path, "b/" + path
    lines = [f"diff --git {a} {b}\n"]
    if before is None:
        lines.append("new file mode 100644\n")
    for line in unified_diff(old, new, a if before is not None else "/dev/null", b):
        lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines).encode("utf8")


def package(label):
    """首次归档 label 指定的单项源代码与测试。要求其内容与签发件一致，不覆盖已有差异。"""
    seal = r.read(r.HERE / "seal.json")
    source = r.mount(label, seal["archives"][label]).parent
    code = seal["changes"][label]
    r.require(r.digest(BEFORE) == STAMP and set(code) == {r.PREFIX + p for p in r.FILES[label]}, "原工作树漂移")
    delta = bytearray()
    files = {}
    with ZipFile(BEFORE) as previous:
        for name in sorted((*code, *TARGETS[label])):
            before = previous.read(name) if name in previous.namelist() else None
            raw = ((source if name in code else r.ROOT) / name).read_bytes()
            files[name] = dict(before=r.sha(before) if before is not None else None, after=r.sha(raw))
            r.require(files[name] == code.get(name, files[name]) and raw != before, "已登记代码变化或无差异")
            delta.extend(changes(name, before, raw))
    OUT.mkdir(exist_ok=True)
    with (OUT / f"{label}.patch").open("xb") as out:
        out.write(delta)
    r.store(OUT / f"{label}.json", dict(archive=seal["archives"][label], patch=r.sha(delta), files=files))


def verify(label, run_tests):
    """在临时目录重建 label 并比对每个文件，run_tests 为真时运行离线测试。失败抛异常。"""
    manifest = r.read(OUT / f"{label}.json")
    seal = r.read(r.HERE / "seal.json")
    fingerprint = seal["archives"][label]
    patch = OUT / f"{label}.patch"
    code = seal["changes"][label]
    r.require(manifest["archive"] == fingerprint and r.digest(patch) == manifest["patch"] and
              set(manifest["files"]) == set(code) | set(TARGETS[label]) and r.digest(BEFORE) == STAMP and
              all(manifest["files"][name] == item for name, item in code.items()), "差异记录不符")
    source = r.mount(label, fingerprint).parent
    r.mount("H0", r.BASE)
    with TemporaryDirectory(dir=r.ROOT / ".tmp", prefix="abc-") as temp:
        root = Path(temp)
        # 只在临时目录应用差异。Git 不应向上发现主仓库或丢弃了随包的换行符。
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "PATH", "PATHEXT", "WINDIR", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "PROGRAMDATA", "PROGRAMFILES", "NUMBER_OF_PROCESSORS",
        }}
        env.update(TMP=temp, TEMP=temp, GIT_CEILING_DIRECTORIES=str(root.parent), PYTHONDONTWRITEBYTECODE="1")
        for archive, prefix in ((r.base.HOME / "H0.zip", r.PREFIX), (BEFORE, "tests/")):
            with ZipFile(archive) as base:
                for name in base.namelist():
                    if name.startswith(prefix) and not name.endswith("/"):
                        dest = root / name
                        r.require(dest.resolve().is_relative_to(root), "归档路径越界")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(base.read(name))
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", str(patch)],
                       cwd=root, env=env, check=True, timeout=20)
        with ZipFile(r.HOME / f"{label}.zip") as frozen:
            names = {x.relative_to(root).as_posix() for x in (root / "src").rglob("*") if x.is_file()}
            r.require(names == set(frozen.namelist()) and all((root / k).read_bytes() == (source / k).read_bytes()
                      for k in names), "重建无法还原候选源码")
        for name in TARGETS[label]:
            r.require(r.digest(root / name) == manifest["files"][name]["after"], "测试摘要不符")
        print(label, len(names), "files verified", flush=True)
        if run_tests:
            # 显式从新目录导入，防止可编辑安装让测试误用本机开发版本。
            snippet = ("import sys,pathlib; root=pathlib.Path.cwd(); sys.path[:0]=[str(root/'src'),str(root)]; "
                       "import agent_harness,pytest; assert pathlib.Path(agent_harness.__file__).resolve().is_relative_to(root); "
                       "sys.exit(pytest.main(sys.argv[1:]))")
            subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", snippet, "-q", "--tb=short",
                            "-p", "no:cacheprovider", "--basetemp=tmp", *TARGETS[label]], cwd=root, env=env,
                           timeout=240, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["package", "verify", "test"])
    parser.add_argument("arms", nargs="+", choices=list(TARGETS))
    args = parser.parse_args()
    for arm in args.arms:
        if args.action == "package":
            package(arm)
        verify(arm, args.action == "test")

