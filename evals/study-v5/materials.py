"""study-v5 宿主只读材料接口与单题镜像生命周期。导入时不加载任何 Agent 实现。"""

from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import UUID, uuid4


HERE = Path(__file__).resolve().parent  # 本轮公开、不可变的抽样登记。
ROOT = HERE.parents[1]  # 宿主仓库根目录。
HOME = ROOT / ".runtime/study-v5"  # 本轮私有快照、账本与预检证据。
DATA = HOME / "materials"  # 只写本轮的题库与运行原件。
LEGACY = ROOT / ".runtime/v4"  # 已签发的旧证书及题单，只读。
PUBLIC = ROOT / "evals/versions"  # 旧协议和脱敏认证索引。
SELECTION = HERE / "selection.json"  # 新开发题与预先排序的候补。
ROSTER = DATA / "roster.json"  # 完成容器预检后只封存一次。
SWE = ROOT / ".runtime/swe-env/Scripts/python.exe"  # 固定 SWE-bench 4.1.0 解释器。
PROTOCOL = "c5c6fb4a5d3e680a1b16e0826e4f464b2153566f78bff5e9f88e8f208d67c341"  # 原划分摘要。
INDEX = "fe37c9b50eb87794453f84e3af3b2ba1fa6e80509b369948a4af50ea06dc4bc6"  # 旧预检索引摘要。
KEY = re.compile(r"[a-zA-Z0-9_.-]+__[a-zA-Z0-9_.-]+-\d+")  # 允许的上游实例号，禁止路径分隔符。
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")  # 只接受本地不可变镜像 ID。


def require(ok, why):
    """校验业务条件 ok，失败时以不含私有材料的 why 抛出异常，无返回值。"""
    if not ok:
        raise ValueError(why)


def digest(path):
    """返回 path 所指文件的 SHA-256；原始证据只按字节复核，不解析题面。"""
    value = sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


def read(path):
    """返回 path 的 JSON，只用于公开索引与宿主需要解析的元数据。"""
    return json.loads(path.read_bytes())


def put(path, obj):
    """将 obj 一次性保存到 path，重入时须逐字节相同，返回不可变摘要。"""
    content = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        require(path.read_bytes() == content, f"不可改写冻结记录 {path.name}")
    else:
        with path.open("xb") as stream:
            stream.write(content)
    return sha256(content).hexdigest()


def legacy():
    """返回原始版本题单和公开证书索引，摘要不匹配时拒绝继续。"""
    plan, index = PUBLIC / "protocol.json", PUBLIC / "offline.json"
    require(digest(plan) == PROTOCOL and digest(index) == INDEX, "旧协议或预检索引变化")
    before, result = read(plan), read(index)
    require(result["digest"] == PROTOCOL, "预检不属于指定题单")
    return before, result["cases"]


def tag_for(key):
    """根据合法实例号 key 返回官方 x86_64 镜像标签，非法输入直接拒绝。"""
    require(isinstance(key, str) and KEY.fullmatch(key), "实例号非法")
    return "swebench/sweb.eval.x86_64." + key.lower().replace("__", "_1776_") + ":latest"


def verify(base, row, evidence):
    """复核 base 下 row 的材料和 evidence 的原件指纹，返回环境与题目文件路径，不展示正文。"""
    key = row["instance_id"]
    tag = tag_for(key)
    require(evidence["status"] == "passed", f"{key} 缺少合格证书")
    case = base / "cases" / key
    for name in ("suite", "record"):
        path = case / f"{name}.json"
        require(path.resolve().is_relative_to(base.resolve()) and digest(path) == row[name + "_sha256"],
                f"{key} 材料摘要变化")
    folder = base / "runs/.evaluations" / str(UUID(evidence["report"]))
    path = folder / "preflight-certificate.json"
    require(digest(path) == evidence["certificate"], f"{key} 证书指纹变化")
    cert = read(path)
    require(cert["report_id"] == folder.name and cert["external_model_requests"] == 0
            and set(cert["environments"]) == {key}, f"{key} 非独立零模型预检")
    names = {"protocol.json", "report.json"}
    names.update(f"preflight/{key}/{side}/official.json" for side in ("baseline", "reference"))
    require(names <= cert["files"].keys(), f"{key} 证据不全")
    for name, checksum in cert["files"].items():
        path = folder / name
        require(path.resolve().is_relative_to(folder.resolve()) and digest(path) == checksum, f"{key} 评分原件变化")
    env = cert["environments"][key]
    require(env["repository"] == row["repo"] and env["base_commit"] == row["base_commit"]
            and env["image"] == tag and IMAGE.fullmatch(env["image_id"]) and env["image_id"] == evidence["image_id"]
            and env["grader"] == "swebench==4.1.0" and env["grader_sha256"] == evidence["script"]
            and env["network"] == "none" and env["cpus"] == 2 and env["memory_bytes"] == 4 * 1024**3,
            f"{key} 评分环境与认证不符")
    return env, case / "suite.json"


def material(key):
    """返回题号 key 的不可变环境及单题路径；旧证书直接只读验证，新增题须在封存名单中。"""
    plan, index = legacy()
    for row in plan["cases"]:
        if row["instance_id"] == key:
            return verify(LEGACY, row, index[key])
    tag_for(key)
    require(ROSTER.is_file(), "新题须预检后封存")
    roster = read(ROSTER)
    require(roster["selection_sha256"] == digest(SELECTION) and key in roster["dev"]
            and key in roster["certificates"], "新增开发题未封存")
    row = next(r for r in read(SELECTION)["candidates"] if r["instance_id"] == key)
    return verify(DATA, row, roster["certificates"][key])


def preflight_folder(key):
    """以已认证题号 key 返回原始预检目录，只读使用其中报告、协议、证书和评分原件。"""
    material(key)
    _, index = legacy()
    if key in index:
        return LEGACY / "runs/.evaluations" / str(UUID(index[key]["report"]))
    return DATA / "runs/.evaluations" / str(UUID(read(ROSTER)["certificates"][key]["report"]))


def selection():
    """验证新题抽样登记与 H0 的初始指纹，返回公开题目元数据，拒绝无登记或名单漂移。"""
    reg = read(DATA / "registration.json")
    require(digest(SELECTION) == reg["selection_sha256"] and digest(HOME / "H0.json") == reg["h0_sha256"],
            "新开发题或初始源码登记变化")
    choices = read(SELECTION)
    require(choices["previous"] == PROTOCOL and choices["offline"] == INDEX, "上轮证书目录未绑定")
    return choices


class MissingManifest(RuntimeError):
    """官方仓库明确报告相应标签不存在；网络或权限故障不能归到此类。"""


def identity(tag):
    """返回本机 tag 镜像 ID，明确不存在时为 None；Docker 引擎错误直接传播。"""
    proc = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                          capture_output=True, timeout=45)
    if proc.returncode and any(code in proc.stderr.lower() for code in (b"no such image", b"no such object")):
        return None
    proc.check_returncode()
    image = proc.stdout.decode().strip()
    require(IMAGE.fullmatch(image), "Docker 返回的镜像 ID 异常")
    return image


def operational():
    """新下载与新预检前检查暂停和磁盘余量，不影响已有资源回收，无返回值。"""
    require(not (HOME / "pause").exists() and not (DATA / "pause").exists(), "批次已暂停")
    require(shutil.disk_usage(ROOT).free >= 18 * 1024**3 and shutil.disk_usage("C:/").free >= 10 * 1024**3,
            "工作盘低于 18 GiB 或系统盘低于 10 GiB，暂停新任务")


def acquire(tag, directory):
    """拉取官方 tag，在 directory 每次另存日志，成功返回 ID；只在推理前对明确的传输中断重试。"""
    temporary = (b"tls handshake timeout", b"unexpected eof", b"connection reset by peer", b"i/o timeout")
    for attempt in range(3):
        operational()
        require(not (HOME / "safety.pause").exists() and not (HOME / "manual.pause").exists(), "已暂停镜像准备")
        path = directory / f"pull-{uuid4().hex}.log"
        with path.open("xb") as output:
            pull = subprocess.run(["docker", "pull", tag], stdout=output, stderr=output, timeout=1200)
        if not pull.returncode:
            break
        tail = path.read_bytes()[-2048:].lower()
        if b"manifest unknown" in tail or b"manifest for " in tail and b"not found" in tail:
            raise MissingManifest(f"官方镜像标签不存在，详见 {path.name}")
        if attempt == 2 or not any(term in tail for term in temporary) or identity(tag) is not None:
            raise RuntimeError(f"Docker 拉取失败，详见 {path.name}")
        time.sleep(5 * (attempt + 1))
    image = identity(tag)
    require(image is not None, "拉取完成但无法确认镜像")
    return image


def lifecycle(key, expected=None, release=False):
    """为 key 串行准备或回收镜像，返回镜像 ID 或不存在时的 None。

    expected 为证书要求的 ID，首次预检可为 None。release 为真仅移除本轮新增且未被占用的同一标签。
    归属、镜像指纹和容器占用任一异常都会中止，无强制删除或全局清理。
    """
    from filelock import FileLock

    tag = tag_for(key)
    folder = DATA / "images" / key
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / "image.lock"), timeout=1250):
        current = identity(tag)
        receipts = sorted(folder.glob("state-*.json"))
        prior = read(receipts[-1]) if receipts else None
        owned = bool(prior and prior["owned"])
        if owned:
            require(prior["tag"] == tag and prior["image_id"] == current, f"{key} 新增镜像身份变化，暂停")
        if release:
            if not owned:
                return current
            require(expected is None or current == expected, f"{key} 镜像与证书不符，不删除")
            containers = subprocess.check_output(
                ["docker", "ps", "-aq", "--filter", f"ancestor={current}"], timeout=30)
            require(not containers.strip(), f"{key} 镜像仍有容器占用")
            require(identity(tag) == current, f"{key} 镜像标签已变化")
            subprocess.run(["docker", "image", "rm", "--no-prune", tag], check=True, timeout=180,
                           stdout=subprocess.DEVNULL)
            require(identity(tag) is None, f"{key} 未确认标签回收")
            put(folder / f"state-{len(receipts):06d}.json",
                dict(tag=tag, image_id=current, owned=False, time=time.time()))
            return current
        operational()
        if current is None:
            current = acquire(tag, folder)
            put(folder / f"state-{len(receipts):06d}.json",
                dict(tag=tag, image_id=current, owned=True, time=time.time()))
        require(expected is None or expected == current, f"{key} 镜像与证书不符，停止派发")
        return current


def prepare_image(key, release=False):
    """按原件验证 key 的镜像并返回 ID；release 为真仅在满足回收条件时移除本批新增标签。"""
    env, _ = material(key)
    return lifecycle(key, env["image_id"], release=release)

