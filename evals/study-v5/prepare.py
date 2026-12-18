"""study-v5 新开发题登记、离线复核、串行容器预检和不可变名单封存。绝不发起模型请求。"""

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

import materials as m


SOURCE = Path("D:/Codex/Downloads/swe-fixed-verified.parquet")  # 仅使用原协议固定的本地数据副本。
SEED = "study-v5-dev-20261212-01"  # 在新题成绩出现前固定，哈希排序不依赖文件顺序。
SHORT = "<15 min fix"  # 官方短题难度标签。
MEDIUM = "15 min - 1 hour"  # 官方中档难度标签。
LONG = "1-4 hours"  # 官方长题难度标签。
# 按现有 4 道原开发的仓库缺口设定八个层，后备层只在本层样本不足时补足预登记候补。
STRATA = (
    (("pytest-dev/pytest", SHORT), ("pytest-dev/pytest", MEDIUM)),
    (("astropy/astropy", MEDIUM),),
    (("scikit-learn/scikit-learn", MEDIUM),),
    (("pydata/xarray", MEDIUM),),
    (("pylint-dev/pylint", SHORT), ("pylint-dev/pylint", MEDIUM)),
    (("matplotlib/matplotlib", MEDIUM),),
    (("sympy/sympy", LONG), ("sphinx-doc/sphinx", LONG), ("pydata/xarray", LONG)),
    (("psf/requests", SHORT), ("sphinx-doc/sphinx", SHORT)),
)
# 3 道历史问题分别覆盖自测误判、脚本错误和收尾；另外 3 道新题分属短、中、长层。
ABLATION_HISTORY = ("django__django-16661", "sympy__sympy-23413", "sphinx-doc__sphinx-8721")
ABLATION_SLOTS = (0, 2, 6)  # 从零开始的抽样层编号，替补继承原层名额。
SPECS = m.DATA / "specs.json"  # 评分隔离解释器实际生成的逐题摘要。
H0_SRC = m.HOME / "H0/src"  # 预检只运行本轮改动前已封存的实现。


def guard():
    """若名单已固定或存在发单记录则拒绝继续准备，避免根据模型成绩替换题目。"""
    m.require(not m.ROSTER.exists() and not (m.HOME / "plan.json").exists()
              and not any((m.HOME / "trials").glob("*/requests.jsonl")), "题单已经封存或推理已启动")


def past_ids(plan):
    """从原协议 plan 和既有公开题单索引收集历史题号，返回去重集合，不读取正式题面。"""
    seen = set(plan["excluded"]) | {row["instance_id"] for row in plan["cases"]}
    # 原协议已汇总旧运行目录；仅补充其他批次的公开登记文件和本次启动后的已曝光编号。
    for pattern in ("*/protocol.json", "*/selection.json"):
        for path in sorted((m.ROOT / "evals").glob(pattern)):
            if path != m.SELECTION:
                seen.update(m.KEY.findall(path.read_text(encoding="utf8")))
    return seen


def number_near(key, others):
    """对同仓库的 key 和 others 采用保守的相邻两号排除，返回是否有疑似关联提交。"""
    name, _, number = key.rpartition("-")
    return any(f"{name}-{n}" in others for n in range(int(number) - 2, int(number) + 3))


def sample(rows, excluded):
    """只从 rows 的公开元数据抽取八组各一主两备，排除 excluded、同提交与相邻实例号。"""
    def rank(row):
        """按固定种子与 row 的编号返回稳定排序键，和官方评分及猜测的成功概率无关。"""
        return sha256(f'{SEED}/{row["instance_id"]}'.encode()).hexdigest()

    seen = set(excluded)
    used = {r["base_commit"] for r in rows if r["instance_id"] in seen}
    pool = [r for r in rows if r["base_commit"] not in used and not number_near(r["instance_id"], seen)]
    groups = []
    for slot, strata in enumerate(STRATA):
        group = []
        for repo, difficulty in strata:
            ordered = sorted((r for r in pool if (r["repo"], r["difficulty"]) == (repo, difficulty)), key=rank)
            for row in ordered:
                key = row["instance_id"]
                if row["base_commit"] in used or number_near(key, seen):
                    continue
                group.append(key)
                used.add(row["base_commit"])
                seen.add(key)
                if len(group) == 3:
                    break
            if len(group) == 3:
                break
        m.require(len(group) == 3, f"第 {slot} 层预登记候补不足")
        groups.append(group)
    return groups, len(pool)


def register(source):
    """用本地 source 物化预先选定的开发候选，冻结清单摘要；重放不覆盖任何已有材料。"""
    import pyarrow.parquet as pq

    guard()
    plan, _ = m.legacy()
    m.require(m.digest(source) == plan["dataset_sha256"], "数据源 SHA-256 与旧协议不一致")
    columns = ["instance_id", "repo", "base_commit", "difficulty"]
    rows = pq.read_table(source, columns=columns).to_pylist()
    ids = {r["instance_id"] for r in rows}
    m.require(len(rows) == len(ids) == 500, "Verified 数据集不完整")
    seen = past_ids(plan) & ids
    groups, pool_count = sample(rows, seen)
    selected = [key for group in groups for key in group]
    # 只有选中的新开发题允许展开题面和参考材料。正式与历史题不进入该查询结果。
    records = pq.read_table(source, filters=[("instance_id", "in", selected)]).to_pylist()
    lookup = {r["instance_id"]: r for r in records}
    m.require(set(lookup) == set(selected) and not set(selected) & seen, "开发候选越界")
    candidates = []
    for key in selected:
        m.tag_for(key)
        record = lookup[key]
        row = {k: record[k] for k in columns}
        folder = m.DATA / "cases" / key
        row["record_sha256"] = m.put(folder / "record.json", record)
        suite = dict(name=key, version=SEED, provenance=plan["revision"],
                     cases=[dict(id=key, project=row["repo"], category=row["difficulty"], split="dev",
                                 prompt=record["problem_statement"], backend="swebench", source="record.json")])
        row["suite_sha256"] = m.put(folder / "suite.json", suite)
        candidates.append(row)
    original = [r["instance_id"] for r in plan["cases"] if r["split"] == "dev"]
    # 日后自动替补仅沿同一已登记列表前进，禁止读取新成绩后重抽。
    public = dict(seed=SEED, previous=m.PROTOCOL, offline=m.INDEX, revision=plan["revision"],
                  dataset_sha256=plan["dataset_sha256"], excluded_count=len(seen),
                  excluded_sha256=sha256("\n".join(sorted(seen)).encode()).hexdigest(),
                  pool_count=pool_count, rule="排除历史披露、相同基线提交、同仓库相邻两号；按层内固定摘要排序。",
                  reserve_rule="各层第一个为首选，随后两题为顺序候补。只对预检无效或确认的环境障碍递补，发单后不换题。",
                  original_dev=original, groups=groups, candidates=candidates,
                  ablation_history=ABLATION_HISTORY, ablation_slots=ABLATION_SLOTS,
                  ablation_rule="旧题覆盖误判、脚本失败与收尾；新增短中长各一，使用从零开始的抽样层位置。")
    selection_hash = m.put(m.SELECTION, public)
    m.put(m.DATA / "registration.json", dict(selection_sha256=selection_hash,
                                             h0_sha256=m.digest(m.HOME / "H0.json")))
    return selection_hash


def check():
    """只读核验 32 份历史合格证书和新抽样规格，返回原题单、旧索引、新题单及新规格索引。"""
    plan, index = m.legacy()
    previous = {row["instance_id"] for row in plan["cases"]}
    ready = Counter()
    for row in plan["cases"]:
        key = row["instance_id"]
        if index[key]["status"] == "passed":
            m.verify(m.LEGACY, row, index[key])
            ready[row["split"]] += 1
            ready["stability"] += int(row["stability"])
    m.require(ready == {"dev": 4, "test": 28, "stability": 4}, "既有 32 个可用题的预检集合发生变化")
    selected = m.selection()
    candidates = {r["instance_id"]: r for r in selected["candidates"]}
    groups = selected["groups"]
    ids = [key for group in groups for key in group]
    m.require(len(groups) == 8 and all(len(group) == 3 for group in groups) and
              len(set(ids)) == len(ids) == len(candidates) and set(ids) == set(candidates)
              and not set(ids) & (previous | set(plan["excluded"])), "抽样重复、越界或与正式题重叠")
    m.require(tuple(selected["ablation_history"]) == ABLATION_HISTORY
              and tuple(selected["ablation_slots"]) == ABLATION_SLOTS
              and selected["original_dev"] == [r["instance_id"] for r in plan["cases"] if r["split"] == "dev"],
              "旧开发题或消融集合变化")
    facts = m.read(SPECS)
    m.require(set(facts) == set(ids), "独立评分规格不全")
    for key, row in candidates.items():
        folder = m.DATA / "cases" / key
        for filename, record in (("record", row), ("suite", row), ("spec", facts[key])):
            m.require(m.digest(folder / f"{filename}.json") == record[filename + "_sha256"], f"{key} 材料漂移")
        spec = m.read(folder / "spec.json")
        m.require(facts[key]["image"] == spec["image"] == m.tag_for(key) and spec["version"] == "4.1.0"
                  and sha256(spec["script"].encode()).hexdigest() == facts[key]["script"], f"{key} 评分规格变化")
    return plan, index, selected, facts


def verified_history(row):
    """返回登记行 row 已有的最终预检决定，未执行或仅有基础设施错误时返回 None。"""
    key = row["instance_id"]
    folder = m.DATA / "decisions" / key
    if not (folder / "decision.json").exists():
        return None
    decision = m.read(folder / "decision.json")
    m.require(decision["case"] == key, "预检归属变化")
    if decision["status"] == "passed":
        m.verify(m.DATA, row, decision)
    else:
        m.require(decision["status"] == "rejected" and decision["reason"] in ("invalid_case", "missing_manifest"),
                  "只有已确认的基线无效或镜像不存在可递补")
    return decision


def choose_available(selection, decisions):
    """根据 selection 预登记顺序及 decisions 中已有的终态返回合格题和各层下一题，不能跳过未检题。"""
    chosen, todo = [], []
    for group in selection["groups"]:
        for key in group:
            info = decisions.get(key)
            if info is None:
                todo.append(key)
                break
            if info["status"] == "passed":
                chosen.append(key)
                break
            m.require(info["status"] == "rejected", "存在未解决的预检异常")
        else:
            raise ValueError("某层候补耗尽，需登记缺口，不能自行增补未知题")
    return chosen, todo


def roster(plan, index, selected, decisions):
    """按 plan、旧证书 index、新题单 selected 和复核后的 decisions 返回无正文名单，缺口不伪造为通过。"""
    chosen, todo = choose_available(selected, decisions)
    m.require(not todo and len(chosen) == 8, "新开发题尚未预检完成")
    formal = [r["instance_id"] for r in plan["cases"] if r["split"] == "test"]
    stable = [r["instance_id"] for r in plan["cases"] if r["stability"]]
    passed = [k for k in formal if index[k]["status"] == "passed"]
    ablation = list(selected["ablation_history"]) + [chosen[i] for i in selected["ablation_slots"]]
    dev = selected["original_dev"] + chosen
    m.require(len(set(dev)) == 12 and len(set(ablation)) == 6 and set(ablation) <= set(dev)
              and not set(formal) & set(dev), "开发与正式隔离失败")
    return dict(dev=dev, ablation=ablation, formal=passed, stability=[k for k in stable if k in passed],
                planned_formal=formal, planned_stability=stable, unavailable=[k for k in formal if k not in passed],
                selection_sha256=m.digest(m.SELECTION), specs_sha256=m.digest(SPECS), protocol_sha256=m.PROTOCOL,
                offline_sha256=m.INDEX, certificates={k: decisions[k] for k in chosen},
                rejected={k: v for k, v in decisions.items() if v["status"] == "rejected"})


def load_h0():
    """校验并加载 H0 预检运行时，返回配置、实验和官方引擎入口；不得从活动工作区导入。"""
    meta = m.read(m.HOME / "H0.json")
    for name, expected in meta["files"].items():
        if name.startswith("src/agent_harness/"):
            m.require(m.digest(m.HOME / "H0" / name) == expected, "预检执行器与 H0 不符")
    sys.path.insert(0, str(H0_SRC))
    import agent_harness
    from agent_harness.config import load_config
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.models import Experiment, preset_groups

    m.require(Path(agent_harness.__file__).resolve().is_relative_to(H0_SRC.resolve()), "预检实现来源不符")
    cfg = load_config(None, {}, defaults=dict(
        memory=dict(use=False, capture=False), tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        permission_policy=dict(command="allow", verification="allow"),
        limits=dict(max_model_turns=60, max_tool_calls=40, max_http_attempts_per_turn=1, run_timeout_seconds=1200)))
    return cfg, Experiment(split="dev", groups=preset_groups(["off"])), evaluate


async def preflight_case(engine, key, fact, image):
    """用 H0 的 engine 对 key 执行双向仓库校验，核对 fact 与 image，返回证书索引或明确的拒绝原因。"""
    from agent_harness.evaluation.preflight import make_certificate

    cfg, experiment, evaluate = engine
    report = await evaluate(m.DATA / "cases" / key / "suite.json", cfg, experiment, m.DATA / "runs",
                            m.DATA / "w", "", preflight_only=True, swe_python=m.SWE)
    rid = report["id"]
    folder = m.DATA / "runs/.evaluations" / rid
    m.require(report["mode"] == "preflight" and not report["trials"] and not report.get("active_trial")
              and not (report.get("budget") or {}).get("calls_admitted", 0), "非零模型预检")
    if report["state"] != "preflight_passed":
        reason = report.get("stop_reason")
        if reason != "invalid_case":
            raise RuntimeError(f"{key} 预检中断，复核报告 {rid}（{reason}）后按原题恢复")
        return dict(case=key, status="rejected", reason=reason, report=rid)
    certificate = make_certificate(folder)
    file = folder / "preflight-certificate.json"
    m.require(certificate == m.read(file), f"{key} 预检原件变化")
    env = certificate["environments"][key]
    m.require(env["image"] == fact["image"] and env["image_id"] == image and env["grader_sha256"] == fact["script"],
              f"{key} 实际环境不匹配")
    return dict(case=key, status="passed", report=rid, image_id=image, script=fact["script"], certificate=m.digest(file))


def next_case(engine, row, fact):
    """对已登记的 row 按 fact 预检，退出时回收本题镜像，清理确认后才写决定并返回脱敏记录。"""
    guard()
    key = row["instance_id"]
    folder = m.DATA / "decisions" / key
    started = time.monotonic()
    marker = folder / f"start-{uuid4().hex}.json"
    m.put(marker, dict(case=key, start=time.time(), image=fact["image"]))
    try:
        image = m.lifecycle(key)
    except m.MissingManifest:
        decision = dict(case=key, status="rejected", reason="missing_manifest")
    else:
        try:
            m.operational()
            decision = asyncio.run(preflight_case(engine, key, fact, image))
        finally:
            m.lifecycle(key, image, release=True)
    decision.update(seconds=round(time.monotonic() - started, 2), attempt=marker.name)
    m.put(folder / "decision.json", decision)
    return verified_history(row)


def run(action, limit):
    """执行 action 指定的离线核对、容器预检或最终名单封存，limit 仅限制本次新增预检次数。"""
    plan, index, selected, facts = check()
    rows = {r["instance_id"]: r for r in selected["candidates"]}
    decisions = {k: value for k, row in rows.items() if (value := verified_history(row)) is not None}
    chosen, todo = choose_available(selected, decisions)
    print("原证书 32/32，新增规格", len(facts), "已通过", len(chosen), "下一批", todo, flush=True)
    if action == "check":
        if m.ROSTER.exists():
            m.require(roster(plan, index, selected, decisions) == m.read(m.ROSTER), "已封存名单变化")
        return
    guard()
    if action == "seal":
        result = roster(plan, index, selected, decisions)
        print("名单摘要", m.put(m.ROSTER, result))
        return
    m.require(action == "preflight" and limit > 0, "未知命令或限制非正数")
    engine = load_h0()
    for _ in range(limit):
        if not todo:
            break
        key = todo[0]
        print("开始预检", key, flush=True)
        decisions[key] = next_case(engine, rows[key], facts[key])
        print("预检结果", decisions[key], flush=True)
        chosen, todo = choose_available(selected, decisions)
    print("新增合格", len(chosen), "待预检", todo, flush=True)


def main():
    """解析唯一操作命令，修改私有登记的操作串行执行，默认无自动推理路径。"""
    from filelock import FileLock

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["register", "check", "preflight", "seal"])
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--limit", type=int, default=24)
    args = parser.parse_args()
    if args.action == "check":
        run("check", args.limit)
        return
    with FileLock(str(m.HOME / "material.lock"), timeout=0):
        if args.action == "register":
            print("新题登记摘要", register(args.source))
        else:
            run(args.action, args.limit)


if __name__ == "__main__":
    main()

