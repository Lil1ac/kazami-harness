"""只在本地从 SWE-bench Verified 固定 Django 开发及留出题，不访问模型、镜像或旧研究代码。"""

import csv
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from filelock import FileLock


ROOT = Path(__file__).resolve().parents[2]  # 仅从当前项目下的公开实验与已冻结材料读取历史曝光。
HOME = ROOT / ".runtime/evolution-v1"  # 仅本机存放完整任务、证书、执行轨迹与签名。
RUNS = HOME / "r"  # 官方预检原件及运行证据，独立于日常工单和旧评测。
ORDER = ROOT / "output/evolution-v1/selection.json"  # 无原文、补丁和答案的公开选题清单。
SOURCE = Path("D:/Codex/Downloads/swe-fixed-verified.parquet")  # 已下载的 500 题原始快照。
SWE = ROOT / ".runtime/swe-env/Scripts/python.exe"  # 独立的官方评分器环境，不使用主解释器导入。
PROJECT = "django/django"  # 第一轮仅在同一项目内调优与评估。
KEY = re.compile(r"django__django-[0-9]+")  # 阻止文件路径与镜像标签注入。
SEED = "kazami-evolution-v1"  # 固定散列排序；不读取补丁表现、回执或运行时长来选题。
QUOTAS = {"dev": (5, 6, 1), "test": (10, 12, 2)}  # 每区短、中、长配额，缺额按固定顺序补齐。
TIERS = ("short", "medium", "long")  # SWE-bench 时间档位，超过一小时归为长题。
OLD_INDEX = ROOT / "evals/rsi-v1/selection.json"  # 只读候选索引，不导入旧研究或触碰其暂停状态。
OLD_SHA = "2c23965a205917ae7968b2478162ffc3c2b323d2e15e29b49c4d515220af8ab8"  # 老研究已登记快照。


def require(condition, message: str) -> None:
    """当 condition 不成立时抛出不含授权凭据和题面原文的 message，优化模式下同样生效。"""
    if not condition:
        raise ValueError(message)


def read(path: Path) -> dict:
    """从普通文件 path 读 JSON，文件缺失、路径重定向或语法错误时中断。"""
    require(path.resolve() == path.absolute(), "研究材料不可经链接读取")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(path: Path) -> str:
    """返回 path 原始文件的 SHA-256，禁止链接把证据指向研究目录之外。"""
    require(path.resolve() == path.absolute(), "研究材料路径包含链接")
    with path.open("rb") as stream:
        return sha256(stream.read()).hexdigest()


def put(path: Path, data: dict, *, update: bool = False) -> str:
    """把 data 原子写入 path，返回文件摘要。只有进度记录传 update=True，其他文件禁止覆盖异文。"""
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    require(path.resolve() == path.absolute(), "研究材料不可经链接写入")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not update and path.exists():
        require(path.read_bytes() == raw, f"冻结内容不一致：{path.name}")
    else:
        temp = path.with_name(uuid4().hex + ".tmp")
        temp.write_bytes(raw)
        if update:
            temp.replace(path)
        else:
            temp.rename(path)
    return sha256(raw).hexdigest()


def rank(key: str) -> str:
    """返回固定种子下 key 的稳定优先级，用于各层抽样与补位。"""
    return sha256(f"{SEED}/{key}".encode()).hexdigest()


def tier(row: dict) -> str:
    """把公开难度 row 映射到三个预先声明的时间档位。"""
    return {"<15 min fix": "short", "15 min - 1 hour": "medium"}.get(row["difficulty"], "long")


def signatures(row: dict) -> set:
    """只在宿主侧提取 row 的基线、公开要求、参考增删行和目标测试集合，用于同源查重。"""
    prompt = "".join(row["problem_statement"].casefold().split())
    patch = "\n".join(line for line in row["patch"].splitlines() if line.startswith(("+", "-")))
    tests = tuple(sorted(json.loads(row["FAIL_TO_PASS"])))
    require(all((prompt, patch, row["base_commit"], tests)), "题目缺少可核验同源信息")
    return set(enumerate((row["base_commit"], prompt, patch, tests)))


def adjacent(key: str) -> set[str]:
    """返回 key 对应的问题号与前后各两号，规避同批相邻 PR 泄漏。"""
    require(KEY.fullmatch(key), "Django 题号非法")
    prefix, num = key.rsplit("-", 1)
    return {f"{prefix}-{i}" for i in range(int(num) - 2, int(num) + 3)}


def exposure() -> set[str]:
    """只扫描本机历史实验的题号引用，排除已曝光候选；旧收尾研究另按冻结预留规则处理。"""
    paths = (
        "evals/*/protocol*.json", "evals/*/selection.json", "evals/*/published.json", "evals/*/preregistration.md",
        "evals/*/offline.json", "evals/*/development.json", "evals/*/protocol*.md", "evals/bc-v1/*/protocol.json",
        "evals/issue-replay/cases.json", "output/*/report.md", "output/*/results.csv", "output/*/trials.csv",
        "output/diagnosis-v1/delivery.csv", "output/repository-comparison-*/**/entry.json",
        ".runtime/*/plan.json", ".runtime/*/trials/*/result.json",
    )
    seen = set()
    for mask in paths:
        for path in ROOT.glob(mask):
            if path.relative_to(ROOT).parts[1] not in {"rsi-v1", "evolution-v1"}:
                seen.update(KEY.findall(path.read_text(encoding="utf-8-sig")))
    return seen


def reserved() -> tuple[set[str], set[str]]:
    """只读核验旧研究已预检的 48 道 Django 正式题并保守排除额外 24 题，返回保留集与剩余候选。"""
    require(digest(OLD_INDEX) == OLD_SHA, "旧研究候选索引变化，需人工核对预留范围")
    old = read(OLD_INDEX)
    ordered = [key for key, row in old["catalog"].items() if row["repo"] == PROJECT and row["split"] == "test"]
    checks = ROOT / ".runtime/rsi-v1/checks-frozen"
    decisions = [read(file) for file in checks.glob("django__django-*.json")]
    verified = {row["case"] for row in decisions if row["status"] == "passed" and row["case"] in ordered}
    # 旧研究在每一层先取非 Django 题，再按原顺序补齐，当前入选数为短 14、中 21、长 13。
    # 须逐题相等而非仅比较数量，以防旧进度中混入补位候选。
    main = set()
    for level, n in zip(TIERS, (14, 21, 13), strict=True):
        main.update([key for key in ordered if old["catalog"][key]["tier"] == level][:n])
    require(len(main) == 48 and main == verified, "旧研究预检范围与原登记分层选题不一致")
    # 正式席位已满。旧版消融在全仓剩余索引中取前 24 题；直接保护前 24 道 Django 更保守。
    checked = {row["case"] for row in decisions}
    remaining = [key for key in ordered if key not in checked]
    return checked | set(remaining[:24]), set(remaining[24:])


def select(rows: dict, pool: set[str], protected: set[str], split: str) -> list[str]:
    """从 rows 的指定 pool 选出 split 分区，排除与 protected 或已选任务同源的题，题量不足直接失败。"""
    blocked, used = set(), set()
    for key in protected.intersection(rows):
        blocked.update(adjacent(key))
        used.update(signatures(rows[key]))
    quotas = dict(zip(TIERS, QUOTAS[split], strict=True))
    selected = []
    ordered = sorted(pool.intersection(rows), key=rank)
    for level in (*TIERS, None):
        left = quotas[level] if level else sum(quotas.values()) - len(selected)
        for key in ordered:
            if not left:
                break
            row = rows[key]
            if key in blocked or (level and tier(row) != level):
                continue
            facts = signatures(row)
            if not facts.isdisjoint(used):
                continue
            selected.append(key)
            used.update(facts)
            blocked.update(adjacent(key))
            left -= 1
    require(len(selected) == sum(quotas.values()), f"{split} 独立题量不足，禁止缩减分母")
    return sorted(selected, key=rank)


def suite_for(row: dict, revision: str, split: str, key: str) -> dict:
    """按官方 row、快照 revision、分区 split 和题号 key 生成可与原件重算比对的单题套件。"""
    return dict(name=key, version=SEED, provenance=revision, cases=[
        dict(id=key, project=PROJECT, category=row["difficulty"], split=split,
             prompt=row["problem_statement"], backend="swebench", source="record.json")])


def freeze(rows: dict, revision: str, split: str, key: str) -> dict:
    """将 rows 中 key 的原材料与带 revision、split 的单题套件写到私有目录，仅返回公开元信息。"""
    row = rows[key]
    base = HOME / "cases" / key
    suite = suite_for(row, revision, split, key)
    return dict(repo=PROJECT, split=split, tier=tier(row), version=row["version"],
                record=put(base / "record.json", row), suite=put(base / "suite.json", suite))


def register() -> dict:
    """核对本地快照与历史排除，固定开发/留出两区及摘要指纹，返回离线清单。已有方案禁止换题。"""
    import pyarrow.parquet as pq

    HOME.mkdir(exist_ok=True, parents=True)
    with FileLock(str(HOME / "registration.lock"), timeout=0):
        if (HOME / "registration.json").exists():
            return registry()
        source = read(ROOT / "evals/versions/protocol.json")
        require(digest(SOURCE) == source["dataset_sha256"], "Verified 快照与登记不一致")
        dataset = pq.read_table(SOURCE)
        require(dataset.num_rows == 500, "需要完整的 Verified 快照")
        rows = {r["instance_id"]: r for r in dataset.to_pylist() if r["repo"] == PROJECT}
        legacy, free = reserved()
        seen = exposure()
        # 用已公开的同期对照题号选开发集，不根据输赢和错误类型挑题。
        history = ROOT / "output/baseline-v1/results.csv"
        with history.open(encoding="utf-8-sig", newline="") as stream:
            known = {r["case"] for r in csv.DictReader(stream) if KEY.fullmatch(r["case"])}
        dev = select(rows, known, legacy, "dev")
        test = select(rows, free, legacy | seen | known, "test")
        catalog = {key: freeze(rows, source["revision"], split, key)
                   for split, group in (("dev", dev), ("test", test)) for key in group}
        plan = dict(seed=SEED, snapshot=source["dataset_sha256"], project=PROJECT, dev=dev, test=test,
                    historical=digest(history), protected=rank("|".join(sorted(legacy | seen | known))),
                    old_registry=OLD_SHA, excluded=len(legacy | seen | known), catalog=catalog)
        put(HOME / "registration.json", dict(sha=put(ORDER, plan)))
        return plan


def original() -> dict:
    """校验公开清单与私有摘要，返回不可由调用方覆盖的题集、分区和材料指纹。"""
    require(digest(ORDER) == read(HOME / "registration.json")["sha"], "选题清单指纹发生变化")
    plan = read(ORDER)
    cases = plan["dev"] + plan["test"]
    require(plan["project"] == PROJECT and plan["seed"] == SEED and set(cases) == set(plan["catalog"])
            and len(cases) == len(set(cases)), "清单项目或分区异常")
    for split, quota in QUOTAS.items():
        require(len(plan[split]) == sum(quota) and all(
            KEY.fullmatch(key) and plan["catalog"][key]["split"] == split for key in plan[split]
        ), "清单含非法题号或分区")
    return plan


def registry() -> dict:
    """读取原题单，若存在获批补位则逐条验证来源、原槽位、同档次序和漏标证据。"""
    plan = original()
    if not (HOME / "replacements").exists():
        return plan
    from replacements import current
    return current(plan)


if __name__ == "__main__":
    plan = register()
    for split in QUOTAS:
        print(split, len(plan[split]), dict(Counter(plan["catalog"][key]["tier"] for key in plan[split])))
