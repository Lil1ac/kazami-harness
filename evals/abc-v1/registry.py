"""本次 48 项实验的唯一注册表。隔离旧证书、执行器源码、镜像收据及新任务账本。"""

from importlib import util
from pathlib import Path
import random
import sys
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent  # 本次脱敏公告和可审阅协议。
ROOT = HERE.parents[1]  # 不依赖启动目录。
LIB = ROOT / "evals/study-v5"  # 已完成实验的只读驱动库。
STUDY = "abc-v1"  # 同名旧版本对照 A、B、C 不属于此次实验。
HOME = ROOT / ".runtime" / STUDY  # 受限证据与源快照根。
TRIALS = HOME / "trials"  # 试次固定 UUID 下的发送与评分原件。
PLAN = HOME / "plan.json"  # 只有首次签发允许创建。
PHASE = "single"  # 只允许本次四组单项实验。
PHASES = (PHASE,)  # 复用共享日程的白名单。
CAPS = {PHASE: 48}  # 严格 12 × 4，无替补。
ARMS = ["H0", "A", "B", "C"]  # 各候选都单独对 H0 比较。
SEED = 20261213  # 不控制推理抽样，只决定题序与统计抽样。
ORIGINAL = "4e5c8696cdf58bb6e0a5ef3739fb2e0c3fe062f3c77a648770f9fad5c5e9b0db"  # 已签发开发题。
PREFIX = "src/agent_harness/"  # 只允许装载运行库。
# 候选只能替换相应源文件，其余每个文件直接从 H0 的 ZIP 中读取。前端、研究宿主和评分逻辑不参与。
FILES = {
    "A": ("evaluation/reproduction.py", "evaluation/repository.py", "evaluation/behavior.py",
          "evaluation/behavior_observer.py"),
    "B": ("context/compression.py", "context/builder.py", "context/read_checkpoint.py", "runtime/model_gateway.py"),
    "C": ("runtime/progress.py", "runtime/tool_batch.py", "runtime/agent.py", "runtime/delivery_budget.py"),
}


def shared(name):
    """按白名单 name 创建独立的共享模块对象。使用新 registry 和 batches，不运行旧命令入口。"""
    if name not in {"registry", "worker", "dispatch", "materials", "analysis_report"}:
        raise ValueError("未登记驱动")
    spec = util.spec_from_file_location("common_" + name, LIB / (name + ".py"))
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = shared("registry")  # 旧 H0 的摘要、只读挂载与原子写入函数。
read, store, sha, digest, require = base.read, base.store, base.sha, base.digest, base.require
BASE, MODEL, LIMITS, ENDPOINT = base.BASE, base.MODEL, base.LIMITS, base.ENDPOINT
sys.path.append(str(LIB))
import materials

# 8 题的新证书与 4 题的旧证书仍由原模块只读解析。只替换镜像操作的账本归属。
images = shared("materials")
images.HOME = HOME
images.DATA = HOME / "materials"


def prepare_image(key, release=False):
    """校验登记的 key，按原证书取得镜像。release 为真只回收本轮新增、无占用且摘要相符的镜像。"""
    require(key in read(PLAN)["cases"][PHASE], "非本轮仓库题")
    expected, _ = materials.material(key)
    return images.lifecycle(key, expected["image_id"], release=release)


materials.prepare_image = prepare_image
sys.path.insert(0, str(HERE))


def original():
    """由两份原始签发材料验证 12 道开发题及运行限额，返回旧协议，不读取任何题面或模型凭据。"""
    old = read(base.PLAN)
    require(digest(base.PLAN) == digest(LIB / "protocol.json") == ORIGINAL and digest(base.ROSTER) == old["roster"]
            and old["base"] == BASE and old["model"] == MODEL == "ecnu-plus" and old["limits"] == LIMITS
            and old["endpoint"] == ENDPOINT and not set(old["cases"]["dev"]) & set(old["cases"]["formal"])
            and read(base.ROSTER)["dev"] == old["cases"]["dev"], "原始题单或执行条件漂移")
    return old


def design(phase, arms, cases):
    """根据已登记 phase、arms 和 cases 返回批次说明与平衡题序。每个位置、每一对相邻组别均出现三次。"""
    require(phase == PHASE and arms == ARMS and list(cases) == [PHASE], "不支持额外组或阶段")
    keys = list(cases[PHASE])
    require(len(keys) == len(set(keys)) == 12, "题量不符")
    random.Random(SEED).shuffle(keys)
    slots = []
    for n, key in enumerate(keys):
        # 每四题更换一次列映射，确保六种双进程组合各同场四次，减少固定搭档的负载偏差。
        columns = ((0, 1, 2, 3), (0, 2, 1, 3), (0, 1, 3, 2))[n // 4]
        for offset in (0, 1, 3, 2):
            arm = ARMS[columns[(n + offset) % 4]]
            run = str(uuid5(NAMESPACE_URL, f"{STUDY}/{key}/{arm}"))
            slots.append(dict(batch=phase, case=key, arm=arm, repeat=1, run=run))
    return dict(id=phase, kind="development", arms=arms, planned=12, eligible=12, stable=0, repeats=1), slots


def mount(label, fingerprint, *, extract=False):
    """核对源码 label 及 fingerprint 后返回导入目录。仅注册时允许 extract 至新目录，不修补运行中漂移。"""
    require(label in ARMS, "非注册版本")
    if label == "H0":
        require(fingerprint == BASE and not extract, "基线不符")
        return base.mount("H0", BASE)
    path = HOME / (label + ".zip")
    folder = HOME / label
    require(digest(path) == fingerprint and not folder.is_symlink() and folder.resolve() == folder, "候选归档异常")
    with ZipFile(path) as candidate, ZipFile(base.HOME / "H0.zip") as parent:
        keys = [k for k in parent.namelist() if k.startswith(PREFIX) and not k.endswith("/")]
        allowed = {PREFIX + name for name in FILES[label]}
        files = candidate.namelist()
        require(len(files) == len(set(files)) and set(files) == set(keys) | allowed, "候选文件不完整")
        if extract:
            folder.mkdir(exist_ok=False)
        for key in files:
            dest = folder / key
            require(dest.resolve() == dest and dest.is_relative_to(folder) and not dest.is_symlink(), "源码路径异常")
            raw = candidate.read(key)
            if key not in allowed:
                require(raw == parent.read(key), "候选混入其他改动")
            if extract:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as out:
                    out.write(raw)
            require(dest.read_bytes() == raw, "挂载内容变化")
        require({f.relative_to(folder).as_posix() for f in folder.rglob("*") if f.is_file()} == set(files),
                "挂载目录有多余文件")
    return folder / "src"


def capture(label):
    """以 H0 逐文件构造 label 的独立 ZIP。返回快照摘要和实际更改的文件清单，不覆盖任何旧版本。"""
    require(label in FILES and digest(base.HOME / "H0.zip") == BASE, "候选或基线不符")
    path = HOME / (label + ".zip")
    updates = {PREFIX + name for name in FILES[label]}
    changes = {}
    with ZipFile(base.HOME / "H0.zip") as parent, ZipFile(path, "x") as out:
        keys = {k for k in parent.namelist() if k.startswith(PREFIX) and not k.endswith("/")}
        for key in sorted(keys | updates):
            before = parent.read(key) if key in keys else None
            raw = before
            if key in updates:
                src = ROOT / key
                require(src.resolve() == src and src.is_file(), "未找到候选代码")
                raw = src.read_bytes()
                compile(raw, key, "exec")
                if raw != before:
                    changes[key] = dict(before=sha(before) if before is not None else None, after=sha(raw))
            out.writestr(ZipInfo(key), raw, compress_type=ZIP_DEFLATED)
    fingerprint = digest(path)
    require(changes, "版本未发生变更")
    mount(label, fingerprint, extract=True)
    return fingerprint, changes

