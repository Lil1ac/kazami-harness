"""隔离登记八道已获批的开发题，仅使用已冻结的 C 与新增行为对照 CP。"""

from importlib import util
from pathlib import Path
import random
import sys
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent  # 公告、协议、驱动文件，不存私有执行内容。
ROOT = HERE.parents[1]  # 项目根目录。
STUDY = "pair-v1"  # 与所有旧试次、镜像操作和回执隔离。
HOME = ROOT / ".runtime" / STUDY  # 私有原件和候选快照。
PLAN = HOME / "plan.json"  # 只签发一次的计划。
TRIALS = HOME / "trials"  # 每次启动独立 UUID。
PHASE = "pair"  # 单一开发批次。
PHASES = (PHASE,)  # 共享登记器只能看见该批。
ARMS = ["C", "CP"]  # 候选只增加行为对照。
CAPS = {PHASE: 32}  # 不允许选择性补跑。
SEED = 20261213  # 控制次序和统计抽样，不控制提供方采样。
FAILURES = ("pydata__xarray-2905", "astropy__astropy-14365", "matplotlib__matplotlib-24870",
            "sympy__sympy-16597")  # 已知有漏检的四个开发案例。
CONTROLS = ("scikit-learn__scikit-learn-15100", "pylint-dev__pylint-6903",
            "django__django-16145", "sphinx-doc__sphinx-8721")  # 防止已有能力退化。
CASES = list(FAILURES + CONTROLS)  # 只允许这些题，隐藏评分与旧结果不入任务。
PREV = ROOT / "evals/abc-v1"  # 只读的单项实验驱动。
SEAL = "1cf24ed3686e8d57f90f9e3201b94607d0e93321fd385ab9a481cef22739b5b0"  # 旧版登记指纹。
ARCHIVES = {
    "C": "81d5d0df25ce1be4e1efb5cb121ead1825e088d5eda3a1609bd2755ea90598b7",
    "CP": "8791a56e27a8e99f5ded049867fb3bb5e1118d2402f3f4dc3868b2b4ffac87f6",
}  # 已做离线验收的两个固定归档。


def previous(name):
    """按 name 返回隔离加载的原始驱动实例，恢复模块查找路径，禁止导入旧发单入口。"""
    if name not in ("registry", "dispatch"):
        raise ValueError("不支持的共享模块")
    paths = sys.path[:]
    try:
        spec = util.spec_from_file_location("pilot_" + name, PREV / (name + ".py"))
        module = util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = paths


old = previous("registry")  # 保留旧编号与材料的原始校验器。
shared, original, base, LIB = old.shared, old.original, old.base, old.LIB  # 原始依赖加载及核对。
read, store, sha, digest, require = old.read, old.store, old.sha, old.digest, old.require  # 原子账本操作。
BASE, MODEL, LIMITS, ENDPOINT = old.BASE, old.MODEL, old.LIMITS, old.ENDPOINT  # 固定模型与预算。
sys.path.append(str(LIB))
materials = old.materials  # 仅从预检证书查找冻结仓库。
images = shared("materials")  # 镜像所有权由本轮独立管理。
images.HOME, images.DATA = HOME, HOME / "materials"


def prepare_image(key, release=False):
    """按登记的 key 取得经原证书核对的镜像 ID。release 为真时只回收本轮新增且无人使用的镜像。"""
    require(key in CASES and key in read(PLAN)["cases"][PHASE], "未登记镜像")
    expected, _ = materials.material(key)
    return images.lifecycle(key, expected["image_id"], release=release)


materials.prepare_image = prepare_image


def design(phase, arms, cases):
    """对唯一 phase 使用冻结 arms、cases 生成批次说明与日程。两轮同题起始版本相反。"""
    require(phase == PHASE and arms == ARMS and cases == {PHASE: CASES}, "试验范围漂移")
    order = CASES.copy()
    random.Random(SEED).shuffle(order)
    slots = []
    for position, key in enumerate(order):
        for repeat in (1, 2):
            for arm in (arms if (position + repeat) % 2 else arms[::-1]):
                run = str(uuid5(NAMESPACE_URL, f"{STUDY}/{phase}/{key}/{arm}/{repeat}"))
                slots.append(dict(batch=phase, case=key, arm=arm, repeat=repeat, run=run))
    require(len(slots) == len({s["run"] for s in slots}) == 32, "重复试次")
    return dict(id=phase, kind="development", arms=arms, planned=8, eligible=8, stable=0, repeats=2), slots


def mount(label, fingerprint):
    """仅校验并返回 label 对应的隔离源码路径，禁止重建或挂载未登记 fingerprint。"""
    require(label in ARMS and fingerprint == ARCHIVES[label], "未登记的执行器")
    if label == "C":
        return old.mount(label, fingerprint)
    folder = HOME / fingerprint
    archive = folder.with_suffix(".zip")
    require(folder.resolve() == folder and archive.resolve() == archive and digest(archive) == fingerprint,
            "CP 归档漂移")
    with ZipFile(archive) as bundle:
        names = bundle.namelist()
        require(len(names) == 234 and set(names) == {p.relative_to(folder).as_posix()
                 for p in folder.rglob("*") if p.is_file()}, "CP 文件集不符")
        for name in names:
            path = folder / name
            require(path.resolve() == path and path.read_bytes() == bundle.read(name), "CP 挂载字节不符")
    return folder / "src"
