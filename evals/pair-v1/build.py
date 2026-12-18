"""只读核对旧实验，从冻结 C 构建独立候选。没有任务分发、凭据读取或容器入口。"""

import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent  # 唯一的集成补丁和新增模块位置。
ROOT = HERE.parents[1]  # 项目根，避免依赖调用者工作目录。
HOME = ROOT / ".runtime/pair-v1"  # 仅存内容寻址的候选快照和临时文件。
PREFIX = "src/agent_harness/evaluation/"  # 单一机制只影响仓库入口及其反馈。
EDITED = {PREFIX + f + ".py" for f in ("engine", "repository", "reproduction")}  # 允许改变的基线文件。
ADDED = PREFIX + "behavior_pair.py"  # 候选隔离模块，不参与默认执行器导入。
ORIGINAL = {
    ".runtime/study-v5/H0.zip": "8f16aa1b5169ebc43f3ac344175a171e0a698cb417d32ec520018f9b3e598a6f",
    ".runtime/abc-v1/B.zip": "2c0903e9dcdb12ea313ccb70b8f30ec42ebf0f839294f18db359c489ac744ea3",
    ".runtime/abc-v1/C.zip": "81d5d0df25ce1be4e1efb5cb121ead1825e088d5eda3a1609bd2755ea90598b7",
    "evals/abc-v1/seal.json": "1cf24ed3686e8d57f90f9e3201b94607d0e93321fd385ab9a481cef22739b5b0",
    "evals/abc-v1/protocol.json": "828c86588a8b245658f69501b3ea7882bfd7dcee554cf64335144982ea00c8ca",
    "evals/bc-v1/formal/protocol.json": "38312190e7411fb53c723cb6d873282b2844eff5ab4ebef915c6e9855389b605",
    "evals/bc-v1/combo/protocol.json": "83c23c73fc6747cb883c034cb5ec672d020dfdf452b281c481bca38d5c17583a",
}  # 上轮核对过的二进制摘要，任何一项漂移都不生成新快照。


def sha(content):
    """返回 content 原始字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(content).hexdigest()


def require(condition, message):
    """condition 不满足时以 message 抛出异常，保留所有已有证据，无返回值。"""
    if not condition:
        raise ValueError(message)


def parent():
    """核验历史归档、协议及装载目录后返回冻结 C 的文件字节表，不导入运行库。"""
    for name, expected in ORIGINAL.items():
        require(sha((ROOT / name).read_bytes()) == expected, "原件漂移 " + name)
    for label in ("H0", "B", "C"):
        path = ROOT / (".runtime/study-v5" if label == "H0" else ".runtime/abc-v1") / label
        with ZipFile(path.with_suffix(".zip")) as archive:
            files = {k: archive.read(k) for k in archive.namelist() if k.startswith("src/agent_harness/") and not k.endswith("/")}
        require(files and all((path / k).read_bytes() == v for k, v in files.items()), label + " 源目录与归档不符")
    return files


def integrate(files):
    """将本地补丁仅应用于临时副本，按 files 的原始换行恢复字节，返回新增和修改的四份文件。"""
    patch = (HERE / "integration.patch").read_bytes()
    git = ["git", "-c", "core.autocrlf=false", "apply", "--no-index"]
    stats = subprocess.run([*git, "--numstat", "-z"], cwd=ROOT, input=patch, capture_output=True, check=True)
    names = [s.split(b"\t", 2)[2].decode() for s in stats.stdout.split(b"\0") if s]
    require(set(names) == EDITED and len(names) == len(EDITED), "集成范围不符")
    result = {ADDED: (HERE / "behavior_pair.py").read_bytes()}
    with tempfile.TemporaryDirectory(dir=HOME, prefix="assemble-") as temp:
        folder = Path(temp).resolve()
        require(folder.parent == HOME, "临时目录越界")
        for name in names:
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(files[name].replace(b"\r\n", b"\n"))
        subprocess.run([*git, "--whitespace=error", "--directory=" + folder.relative_to(ROOT).as_posix()],
                       cwd=ROOT, input=patch, check=True)
        for name in names:
            data = (folder / name).read_bytes()
            result[name] = data.replace(b"\n", b"\r\n") if b"\r\n" in files[name] else data
    for key, source in result.items():
        require(files.get(key) != source, "空差异 " + key)
        compile(source, key, "exec")
    return result


def immutable(path, data):
    """仅在隔离快照目录写入缺失的 path，已有文件须与 data 字节完全一致，不覆盖冲突。"""
    require(path.resolve() == path and path.is_relative_to(HOME), "候选文件越界")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with path.open("xb") as handle:
            handle.write(data)
    require(path.read_bytes() == data, "候选文件已变化 " + path.name)


def assemble():
    """生成候选归档与逐文件清单，核对声明指纹，返回候选根路径。首次创建清单后复跑只校验。"""
    require(HOME.resolve() == HOME, "构建位置已重定向")
    HOME.mkdir(parents=True, exist_ok=True)
    files = parent()
    edits = integrate(files)
    require(ADDED not in files and set(edits) == EDITED | {ADDED}, "候选范围异常")
    merged = {**files, **edits}
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        for name, data in sorted(merged.items()):
            archive.writestr(ZipInfo(name, (2026, 12, 13, 0, 0, 0)), data, compress_type=ZIP_DEFLATED)
    fingerprint = sha(out.getvalue())
    manifest = dict(base=ORIGINAL[".runtime/abc-v1/C.zip"], candidate=fingerprint,
                    integration=sha((HERE / "integration.patch").read_bytes()), files=len(merged),
                    changes={k: dict(before=sha(files[k]) if k in files else None, after=sha(v))
                             for k, v in sorted(edits.items())})
    record = HERE / "candidate.json"
    if not record.exists():
        with record.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    require(json.loads(record.read_bytes()) == manifest, "候选与已登记版本不符")
    snapshot = HOME / fingerprint
    immutable(snapshot.with_suffix(".zip"), out.getvalue())
    for name, data in merged.items():
        immutable(snapshot / name, data)
    actual = {p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()}
    require(actual == set(merged), "候选目录存在未登记文件，请用 -B 运行测试")
    print("H0、B、C 及三份旧协议核对通过，候选文件数", len(merged), "改动", len(edits), "摘要", fingerprint)
    return snapshot


if __name__ == "__main__":
    assemble()
