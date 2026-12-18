"""C 的外部题复验和原开发集 B×C 对照。只读复用上批验过的运行文件和材料校验器。"""

from collections import defaultdict
from importlib import util
from pathlib import Path
import random
import sys
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent  # 本次脱敏公告的根。
ROOT = HERE.parents[1]  # 工程根。
STUDY = "bc-v1"  # 与旧批次隔离。
HOME = ROOT / ".runtime" / STUDY  # 本轮私有证据及组合归档。
TRIALS = HOME / "trials"  # 两个阶段的 UUID 全局互斥。
PREV = ROOT / "evals/abc-v1"  # 已完成的单项对照，禁止修改。
SEAL = "1cf24ed3686e8d57f90f9e3201b94607d0e93321fd385ab9a481cef22739b5b0"  # 上批完整签发摘要。
SEED = 20261213  # 决定抽样、排程与统计，不控制推理。
ARMS = {"formal": ["H0", "C"], "combo": ["H0", "B", "C", "BC"]}  # BC 是两个互斥文件清单的并集。
PHASES = tuple(ARMS)  # 必须先复验再组合。
CAPS = {k: 12 * len(v) for k, v in ARMS.items()}  # 首次试验上限，禁止补跑。
PHASE = None  # 调度和子进程一次只服务一个阶段，分析可按 phase 单独读。
PLAN = None  # 由 select_phase 选择当前签发件。


def previous(name):
    """只从上次实验导入指定公共模块 name 的独立实例，恢复导入路径，避免后续导入同名旧日程。"""
    if name not in ("registry", "dispatch"):
        raise ValueError("未登记共享模块")
    original = sys.path[:]
    try:
        spec = util.spec_from_file_location("single_" + name, PREV / (name + ".py"))
        module = util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = original


old = previous("registry")  # 旧登记及不可变冻结版本读取器。
shared, original, base, LIB = old.shared, old.original, old.base, old.LIB
read, store, sha, digest, require = old.read, old.store, old.sha, old.digest, old.require
BASE, MODEL, LIMITS, ENDPOINT, PREFIX = old.BASE, old.MODEL, old.LIMITS, old.ENDPOINT, old.PREFIX
sys.path.append(str(LIB))
materials = old.materials  # 原始双向预检及证据，保持原目录。
images = shared("materials")  # 本次镜像操作只写入独立登记。
images.HOME, images.DATA = HOME, HOME / "materials"


def select_phase(phase):
    """确定本进程的阶段 phase 与协议文件，禁止运行中跨阶段切换。"""
    global PHASE, PLAN
    require(phase in PHASES and PHASE in (None, phase), "阶段不在已授权日程")
    PHASE, PLAN = phase, HOME / phase / "plan.json"


def prepare_image(key, release=False):
    """按本阶段题号 key 校验固定镜像，release 为真时仅回收本轮新拉取且无占用的同一镜像。"""
    require(PHASE and key in read(PLAN)["cases"][PHASE], "未登记镜像")
    expected, _ = materials.material(key)
    return images.lifecycle(key, expected["image_id"], release=release)


materials.prepare_image = prepare_image


def sources():
    """校验旧签发件和每组来源，返回 H0、B、C 的指纹及组合要套用的八个文件的改动映射。"""
    require(digest(PREV / "seal.json") == SEAL, "旧签发材料漂移")
    seal = read(PREV / "seal.json")
    archives = {a: seal["archives"][a] for a in ("H0", "B", "C")}
    b, c = (seal["changes"][a] for a in ("B", "C"))
    require(archives["H0"] == BASE and len(b) == len(c) == 4 and not set(b) & set(c), "来源有冲突")
    return archives, b | c


def cases(phase):
    """按照 phase 确定十二题。第一阶段按仓库轮转取题，固定种子、不依据历史得分筛选。"""
    require(phase in PHASES, "阶段错误")
    roster = original()["cases"]
    if phase == "combo":
        keys = roster["dev"]
        require(keys == read(PREV / "protocol.json")["cases"]["single"], "开发集不符")
        return keys
    pool = defaultdict(list)
    require(len(roster["formal"]) == 28 and "django__django-14140" in roster["formal"], "复验题库变化")
    for key in sorted(roster["formal"]):
        if key != "django__django-14140":
            pool[key.split("__")[0]].append(key)
    rng = random.Random(SEED)
    repos = sorted(pool)
    rng.shuffle(repos)
    for repo in repos:
        rng.shuffle(pool[repo])
    order = [pool[repo][i] for i in range(max(map(len, pool.values()))) for repo in repos if i < len(pool[repo])]
    require(len(order) == len(set(order)) == 27 and len(repos) == 8 and not set(order) & set(roster["dev"]),
            "仓库覆盖异常")
    return order[:12]


def design(phase, arms, cases):
    """对所属 phase、参评 arms 和已冻结 cases 排程。返回一个批次与各试次唯一标识。"""
    require(phase in ARMS and arms == ARMS[phase] and list(cases) == [phase], "未知阶段或组别")
    keys = list(cases[phase])
    require(len(set(keys)) == len(keys) == 12, "题量不符")
    random.Random(SEED + (1 if phase == "formal" else 2)).shuffle(keys)
    slots = []
    for n, key in enumerate(keys):
        if phase == "formal":
            sequence = arms[::1 if n % 2 == 0 else -1]
        else:
            columns = ((0, 1, 2, 3), (0, 2, 1, 3), (0, 1, 3, 2))[n // 4]
            sequence = [arms[columns[(n + shift) % 4]] for shift in (0, 1, 3, 2)]
        for arm in sequence:
            uid = str(uuid5(NAMESPACE_URL, f"{STUDY}/{phase}/{key}/{arm}"))
            slots.append(dict(batch=phase, case=key, arm=arm, repeat=1, run=uid))
    kind = "formal" if phase == "formal" else "development"
    return dict(id=phase, kind=kind, arms=arms, planned=12, eligible=12, stable=0, repeats=1), slots


def combined_files():
    """逐字节生成 BC 的完整文件及内容。来源只限已签发的三个 ZIP，不读可变工作树。"""
    archives, changes = sources()
    require(digest(base.HOME / "H0.zip") == BASE, "基线异常")
    with ZipFile(base.HOME / "H0.zip") as parent:
        result = {n: parent.read(n) for n in parent.namelist() if n.startswith(PREFIX) and not n.endswith("/")}
    for arm in ("B", "C"):
        path = old.HOME / (arm + ".zip")
        require(digest(path) == archives[arm], "单项摘要不符")
        with ZipFile(path) as frozen:
            for name in read(PREV / "seal.json")["changes"][arm]:
                before = sha(result[name]) if name in result else None
                result[name] = frozen.read(name)
                require(name.startswith(PREFIX) and changes[name] == dict(before=before, after=sha(result[name])),
                        "差异源文件不符")
    return result


def mount(label, fingerprint, *, extract=False):
    """核对 label 的归档和挂载是否等于 fingerprint。只允许首次为 BC 用 extract 新建目录。"""
    archives, _ = sources()
    if label != "BC":
        require(not extract and label in archives and fingerprint == archives[label], "未登记快照")
        return old.mount(label, fingerprint)
    path, folder = HOME / "BC.zip", HOME / "BC"
    require(path.resolve() == path and digest(path) == fingerprint and folder.resolve() == folder, "组合摘要不符")
    expected = combined_files()
    with ZipFile(path) as archive:
        require(archive.namelist() == sorted(expected), "组合文件清单漂移")
        if extract:
            folder.mkdir(exist_ok=False)
        for name, raw in expected.items():
            dest = folder / name
            require(dest.resolve() == dest and dest.is_relative_to(folder) and archive.read(name) == raw, "组合来源不符")
            if extract:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as out:
                    out.write(raw)
            require(dest.read_bytes() == raw, "挂载与组合归档不符")
    require({p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} == set(expected),
            "组合中存在额外文件")
    return folder / "src"


def combine():
    """仅在签发前从 H0 叠加 B 和 C 两个单项的源文件。已有组合则重新验证，不允许覆盖。"""
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / "BC.zip"
    if not path.exists():
        require(not TRIALS.exists(), "已开始，禁止重建")
        with ZipFile(path, "x") as bundle:
            for name, raw in sorted(combined_files().items()):
                bundle.writestr(ZipInfo(name), raw, compress_type=ZIP_DEFLATED)
        mount("BC", digest(path), extract=True)
    mount("BC", digest(path))
    return digest(path)

