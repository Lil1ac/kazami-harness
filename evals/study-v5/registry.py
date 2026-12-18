"""本轮研究的不可变题单、版本归档和试次身份；不读取任何模型凭据。"""

import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import random
import re
import sys
import time
from tempfile import NamedTemporaryFile
from uuid import uuid5, NAMESPACE_URL
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent  # 可入库的驱动、说明和脱敏摘要。
ROOT = HERE.parents[1]  # 当前仓库，禁止以调用者的工作目录替代。
HOME = ROOT / ".runtime/study-v5"  # 私有实验原件，与旧 v4 批次完全分离。
ROSTER = HOME / "materials/roster.json"  # 经过预检并固定的开发题与正式题编号。
PLAN = HOME / "plan.json"  # 第一次真实请求前封存，不允许操作中重写。
TRIALS = HOME / "trials"  # 唯一试次编号下保存发单记录、原始评分与工作树。
BASE = "8f16aa1b5169ebc43f3ac344175a171e0a698cb417d32ec520018f9b3e598a6f"  # 本次首次修改前的工作区。
GOAL = "27df294750fe82444fc48ead1ba73a0e7e2b7156dd8fb94fc753706e6c81a2ac"  # 用户批准的原文。
TICKETS = "b1df713b033ba5e421cd87fcca7652faea443fcb1d33fcb567fcee4940c3de12"  # 独立命题人封存的套件清单。
MODEL = "ecnu-plus"  # 允许使用的唯一服务别名。
ENDPOINT = "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"  # 固定官方接口，关闭重定向及代理。
LIMITS = dict(max_model_turns=60, max_tool_calls=40, max_http_attempts_per_turn=1,
              model_turn_timeout_seconds=120, command_timeout_seconds=30, run_timeout_seconds=1200,
              model_max_output_tokens=4096)  # 两种执行器共享生成、时间与工具上限。
PHASES = ("calibration", "dev1", "dev2", "dev3", "ablation", "formal", "tickets")  # 禁止额外复跑批次。
CAPS = dict(zip(PHASES, (4, 24, 24, 24, 48, 108, 24), strict=True))  # 当前可用证书的硬上限。
SEED = 20261212  # 仅用于题内轮换，不能控制远端模型抽样。
RUNTIME = "src/agent_harness/"  # 仅解包可执行源码，防止把评分答案带入运行工作树。


def require(ok, why):
    """检查布尔条件 ok；不满足时以不含敏感信息的 why 拒绝继续。"""
    if not ok:
        raise ValueError(why)


def read(path):
    """从 path 读取本地 JSON 原件，返回解码对象；缺失或损坏直接报错。"""
    return json.loads(path.read_bytes())


def sha(data):
    """返回二进制 data 的 SHA-256，统一对原文件字节计算。"""
    return hashlib.sha256(data).hexdigest()


def digest(path):
    """读取 path 的内容并返回摘要，缺失不视为可恢复的空文件。"""
    return sha(path.read_bytes())


def store(path, value, *, replace=False):
    """将 value 写到 path。replace 仅用于进度或展示摘要，其他原件只允许按原值核验。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode()
    if not replace:
        if path.exists():
            require(path.read_bytes() == raw, "不可变记录已存在且不一致")
        else:
            with path.open("xb") as stream:
                stream.write(raw)
        return
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as stream:
        stream.write(raw)
        temporary = Path(stream.name)
    for attempt in range(8):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            # Windows 上工作台同时读取公告可能短暂阻止替换，不能影响正在执行的试次。
            if attempt == 7:
                raise
            time.sleep(0.05)


def capture(label):
    """将当前后端封装为唯一候选 label，返回摘要；标签只能是三轮候选、消融快照或最终版。"""
    require(re.fullmatch(r"H[123]|Drop[123]|Hstar|Full", label), "快照名称不合法")
    target = HOME / (label + ".zip")
    paths = sorted(p for p in (ROOT / RUNTIME).rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo"))
    require(not target.exists() and paths, "候选快照缺失或重复")
    # 评测工作台独立交付，不作为候选机制的一部分，避免路由和公告代码混入单变量差异。
    with ZipFile(target, "x") as archive, ZipFile(HOME / "H0.zip") as base:
        for path in paths:
            require(not path.is_symlink() and path.resolve().is_relative_to(ROOT / RUNTIME), "源码路径越界")
            key = path.relative_to(ROOT).as_posix()
            if key == RUNTIME + "evaluation/study_versions.py":
                continue
            code = base.read(key) if key == RUNTIME + "evaluation/routes.py" else path.read_bytes()
            archive.writestr(ZipInfo(key), code, compress_type=ZIP_DEFLATED)
    snapshot = digest(target)
    mount(label, snapshot, extract=True)
    return snapshot


def mount(label, fingerprint, *, extract=False):
    """验证 label 对应的 fingerprint 后返回源码目录，extract 仅在封存时解包，执行时不修补漂移。"""
    require(re.fullmatch(r"H[0123]|Drop[123]|Hstar|Full", label), "非注册源码名称")
    tree = HOME / label
    archive = HOME / (label + ".zip")
    require(digest(archive) == fingerprint, "源码摘要漂移")
    with ZipFile(archive) as src:
        keys = {k for k in src.namelist() if k.startswith(RUNTIME) and not k.endswith("/")}
        for key in keys:
            path = tree / key
            require(path.resolve().is_relative_to(tree.resolve()) and not path.is_symlink(), "归档路径越界")
            if extract:
                src.extract(key, tree)
            require(path.read_bytes() == src.read(key), "运行目录内容漂移")
    live = {p.relative_to(tree).as_posix() for p in (tree / "src").rglob("*") if p.is_file()}
    require(live == keys and RUNTIME + "__init__.py" in keys, "运行目录含未登记文件")
    return tree / "src"


def seal():
    """核对已取得的题单和 H0，返回只写一次的主计划；不加载模型或执行任何试次。"""
    roster = read(ROSTER)
    require(len(roster["dev"]) == 12 and len(roster["ablation"]) == 6
            and len(roster["formal"]) == 28 and len(roster["stability"]) == 4, "题单规模不符")
    require(len(set(roster["dev"] + roster["formal"])) == 40
            and len(set(roster["ablation"]) & set(roster["dev"])) == 6
            and len(set(roster["stability"]) & set(roster["formal"])) == 4, "划分冲突")
    base = read(HOME / "H0.json")
    require(base["archive_sha256"] == BASE and digest(HOME / "goal.md") == GOAL, "初始归档变化")
    mount("H0", BASE)
    packages = {name: version(name) for name in ("mini-swe-agent", "httpx", "pydantic", "fastapi")}
    require(packages["mini-swe-agent"] == "2.4.6" and sys.version == base["python"], "运行依赖变化")
    plan = dict(study="study-v5", goal=GOAL, base=BASE, roster=digest(ROSTER), model=MODEL, endpoint=ENDPOINT,
                tickets=TICKETS, context_limit_bytes=262144, generation_defaults="provider",
                limits=LIMITS, max_trials=sum(CAPS.values()), max_calls=sum(CAPS.values()) * LIMITS["max_model_turns"],
                phases=CAPS, seed=SEED, packages=packages, python=sys.version,
                hypotheses=digest(HERE / "preregistration.md"), selection=digest(HERE / "selection.json"))
    plan["cases"] = {key: roster[key] for key in ("dev", "formal", "ablation", "stability")}
    store(PLAN, plan)
    store(HERE / "protocol.json", plan)
    return plan


def design(phase, arms, roster):
    """为 phase 的 arms 和公开题单 roster 生成确定性批次信息；试次序号从 1 起，正式首试在前。"""
    require(phase in PHASES and len(arms) == len(set(arms)), "批次名或分组无效")
    stable = []
    repeats = 1
    if phase == "calibration":
        require(arms == ["M"], "校准仅限外部基线")
        cases, kind = roster["dev"][:4], phase
    elif phase.startswith("dev"):
        n = int(phase[-1])
        require(len(arms) == 2 and arms[0] in [f"H{i}" for i in range(n)] and arms[1] == f"H{n}", "开发组不符")
        cases, kind = roster["dev"], "development"
    elif phase == "ablation":
        require(arms[0] == "Full" and 2 <= len(arms) <= 4 and set(arms[1:]) <= {"Drop1", "Drop2", "Drop3"}, "消融组不符")
        cases, kind, repeats = roster["ablation"], phase, 2
    elif phase == "formal":
        require(arms == ["H0", "Hstar", "M"], "正式组不符")
        cases, kind, stable, repeats = roster["formal"], phase, roster["stability"], 3
    else:
        require(arms == ["H0", "Hstar"], "独立工单只对照内部版本")
        cases, kind = [f"T{i:02d}" for i in range(1, 13)], phase
    detail = dict(id=phase, kind=kind, arms=arms, planned=30 if stable else len(cases),
                  eligible=len(cases), repeats=repeats, stable=len(stable))
    slots = []
    for repeat in range(1, repeats + 1):
        group = list(stable if stable and repeat > 1 else cases)
        random.Random(f"{SEED}/{phase}/{repeat}").shuffle(group)
        for index, case in enumerate(group):
            start = (index + repeat + SEED) % len(arms)
            for arm in arms[start:] + arms[:start]:
                run = str(uuid5(NAMESPACE_URL, f"study-v5/{phase}/{case}/{arm}/{repeat}"))
                slots.append(dict(batch=phase, case=case, repeat=repeat, arm=arm, run=run))
    require(len(slots) <= CAPS[phase] and len({r["run"] for r in slots}) == len(slots), "槽位越界或重复")
    return detail, slots
