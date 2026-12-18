"""固定公开数据快照和全部候补队列。选题只看元数据、相似性及无模型证书。"""

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import json
import re
import sys
from uuid import uuid4

HERE = Path(__file__).resolve().parent  # 预登记和不含源码的公开索引。
ROOT = HERE.parents[1]  # 项目根目录，所有材料均按此目录定位。
HOME = ROOT / ".runtime/rsi-v1"  # 工作区、原始题面和正式封卷材料，仅本机使用。
SOURCE = Path("D:/Codex/Downloads/swe-fixed-verified.parquet")  # 与历史基线相同的本地 Verified 文件。
SWE = ROOT / ".runtime/swe-env/Scripts/python.exe"  # 独立 SWE-bench 评分器。
RUNS = HOME / "r"  # 官方双向证书及试次共用的运行根，不进入命令容器。
ORDER = HERE / "selection.json"  # 预检前冻结，未通过证书的任务不进入正式日程。
SEED = "kazami-rsi-20261214-v1"  # 用于散列排序，与模型输出无关。
DEV = ["django__django-16145", "django__django-16661", "pytest-dev__pytest-10081",
       "sympy__sympy-23413", "sphinx-doc__sphinx-8721", "astropy__astropy-14365"]  # 已公开的开发题，与 PR 隔离。
KEY = re.compile(r"[a-zA-Z0-9_.-]+__[a-zA-Z0-9_.-]+-\d+")  # 官方公开实例号只含固定字符。
SIZE = 120  # 仅首试的独立题目数。
QUOTA = {"long": 15, "short": 40, "medium": 65}  # 优先分配稀少长题，其次为短、中档。


def require(condition, message):
    """必要条件 condition 失败时抛出不含题面和凭据的 message，不能靠禁用 assert 跳过。"""
    if not condition:
        raise ValueError(message)


def read(path):
    """将 path 下的 UTF-8 JSON 解码后返回。"""
    return json.loads(path.read_bytes())


def digest(path):
    """分块计算 path 的 SHA-256，避免同时载入多个大文件。"""
    with path.open("rb") as stream:
        checksum = sha256()
        while block := stream.read(1048576):
            checksum.update(block)
        return checksum.hexdigest()


def put(path, data, *, update=False):
    """原子保存 JSON 数据 data 到 path，只有显式 update 的进度文件可变，返回文件摘要。"""
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not update:
        require(path.read_bytes() == raw, "冻结材料发生变化 " + path.name)
    else:
        tmp = path.with_name(uuid4().hex + ".tmp")
        tmp.write_bytes(raw)
        tmp.replace(path) if update else tmp.rename(path)
    return sha256(raw).hexdigest()


def rank(key):
    """对 key 返回带固定种子的十六进制排序值。"""
    return sha256(f"{SEED}/{key}".encode()).hexdigest()


def protected():
    """只读历史登记、已公开摘要和运行索引中的题号，返回不允许作为新题的集合。"""
    seen = set(DEV)
    for mask in ["evals/*/protocol.json", "evals/*/selection.json", "evals/*/published.json",
                 "evals/*/preregistration.md", "output/*/report.md", "output/*/results.csv",
                 "output/diagnosis-v1/delivery.csv", "evals/issue-replay/cases.json", "evals/*/development.json",
                 ".runtime/*/plan.json", "evals/*/offline.json", "evals/*/protocol*.md", "evals/bc-v1/*/protocol.json",
                 "output/repository-comparison-*/**/entry.json", ".runtime/*/trials/*/result.json"]:
        for path in ROOT.glob(mask):
            if not path.is_relative_to(HERE) and not path.is_relative_to(HOME):
                seen.update(KEY.findall(path.read_text(encoding="utf-8-sig")))
    return seen


def signature(row):
    """只用归一化公开描述、相同改动、失败用例集合及基线签名判重，不向执行器提供签名。"""
    repo = row["repo"]
    prompt = "".join(row["problem_statement"].casefold().split())
    edit = "\n".join(line for line in row["patch"].splitlines() if line.startswith(("+", "-")))
    tests = tuple(sorted(json.loads(row["FAIL_TO_PASS"])))
    return {(repo, k, v) for k, v in enumerate([row["base_commit"], prompt, edit, tests]) if v}


def tier(row):
    """返回 row 元数据对应的难度档，超过四小时的题归到长题。"""
    return {"<15 min fix": "short", "15 min - 1 hour": "medium"}.get(row["difficulty"], "long")


def register():
    """冻结快照、历史排除与候补池，在私有目录保留每题独立评分所需的全部材料。"""
    import pyarrow.parquet as pq
    legacy = read(ROOT / "evals/versions/protocol.json")
    require(digest(SOURCE) == legacy["dataset_sha256"], "本地 Verified 快照已变化")
    rows = {r["instance_id"]: r for r in pq.read_table(SOURCE).to_pylist()}
    require(len(rows) == 500 and set(DEV) <= rows.keys(), "缺少开发题或快照不完整")
    old = protected() & rows.keys()
    blocked = set().union(*(signature(rows[k]) for k in old))
    pool = {}
    for key in sorted(rows, key=rank):
        name, _, num = key.rpartition("-")
        require(KEY.fullmatch(key), "题号格式错误")
        if any(f"{name}-{i}" in old for i in range(int(num)-2, int(num)+3)):
            continue
        facts = signature(rows[key])
        if facts & blocked:
            continue
        blocked.update(facts)
        pool[key] = rows[key]
    catalog = {}
    for key in [*DEV, *pool]:
        row = rows[key]
        base = HOME / "cases" / key
        split = "dev" if key in DEV else "test"
        suite = dict(name=key, version=SEED, provenance=legacy["revision"], cases=[
            dict(id=key, project=row["repo"], category=row["difficulty"], split=split,
                 prompt=row["problem_statement"], backend="swebench", source="record.json")])
        catalog[key] = dict(repo=row["repo"], version=row["version"], tier=tier(row), split=split,
                            base=row["base_commit"], record=put(base/"record.json", row), suite=put(base/"suite.json", suite))
    plan = dict(seed=SEED, snapshot=digest(SOURCE), registration=digest(HERE/"preregistration.md"),
                previous=len(old), exclude=rank("|".join(sorted(old))), dev=DEV, catalog=catalog)
    put(HOME / "registration.json", dict(sha=put(ORDER, plan)))
    return plan


def registry():
    """返回指纹一致的公开候选登记，阻止旧测试集被换题。"""
    require(digest(ORDER) == read(HOME / "registration.json")["sha"], "题目登记漂移")
    order = read(ORDER)
    require(order["registration"] == digest(HERE/"preregistration.md"), "预登记变化")
    return order


def choose(order, invalid=()):
    """按 order 给定的散列优先级、难度和仓库配额选题，仅排除无模型预检确认无效的 invalid。"""
    pool = {k:r for k,r in order["catalog"].items() if k not in invalid and r["split"] == "test"}
    result, counts = [], Counter()
    # 先给稀有的非 Django 长题预留位置。其余 48 个 Django 席位按难度比例分摊。
    def take(level, django, n):
        """从指定 level 和仓库子集中均衡取至多 n 题，返回实际取到的数量。"""
        if n < 1:
            return 0
        buckets = defaultdict(list)
        for key, r in pool.items():
            if (level is None or r["tier"] == level) and ((r["repo"] == "django/django") == django):
                buckets[r["repo"]].append(key)
        done = 0
        while buckets and done < n:
            # 用全局累计数在同档仓库之间做轮转，不能按预检耗时或成功难度更换优先级。
            repo = min((counts[repo], rank(buckets[repo][0]), repo) for repo in buckets)[2]
            key = buckets[repo].pop(0)
            if not buckets[repo]:
                del buckets[repo]
            result.append(key)
            counts[repo] += 1
            del pool[key]
            done += 1
        return done

    for tier_name, n in QUOTA.items():
        other = take(tier_name, False, n if tier_name == "long" else (26 if tier_name == "short" else 44))
        dj = take(tier_name, True, min(n-other, 48-counts["django/django"]))
        take(tier_name, False, n-other-dj)
    take(None, False, SIZE-len(result))
    take(None, True, SIZE-len(result))
    require(len(result) == SIZE and len(pool) >= 24, "不足主试或消融预留")
    # 分层内的优先级上面已冻结，实际拉镜像时让同版本连续以复用依赖层。
    data = order["catalog"]
    return sorted(result, key=lambda k: (data[k]["repo"], data[k]["version"], rank(k))), list(pool)


if __name__ == "__main__":
    plan = register() if not ORDER.exists() else registry()
    ids, extra = choose(plan)
    print(len(ids),len(extra),Counter(plan["catalog"][k]["repo"] for k in ids),Counter(plan["catalog"][k]["tier"] for k in ids))
