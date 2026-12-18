"""离线汇总独立基线。只处理统一解封且两批终结的公告，没有运行、评分或发布能力。"""

import argparse
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


def local_modules():
    """加载本批登记模块和共享统计函数，返回二者；隔离同名 registry 和搜索路径，避免串用旧协议。"""
    here = Path(__file__).resolve().parent
    paths = sys.path.copy()
    previous = {name: sys.modules.pop(name, None) for name in ("registry", "materials", "ticket_prepare")}
    try:
        sys.path.insert(0, str(here))
        import registry

        # 共享统计模块使用顶层 import registry。仅在加载此私有副本时提供本批种子和辅助函数。
        spec = spec_from_file_location("_baseline_metrics", here.parent / "study-v5/analysis_report.py")
        metrics = module_from_spec(spec)
        spec.loader.exec_module(metrics)
        return registry, metrics
    finally:
        sys.path[:] = paths
        for name, module in previous.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


r, metrics = local_modules()  # 本批只使用自己的登记路径。旧统计模块的加载、发布和写入入口都不调用。
STUDY, ARMS, CAPACITY = r.STUDY, r.ARMS, r.CAPS  # 统一取本轮实验名、分组顺序和各阶段试次上限。
# 与 ticket_prepare 的预检合同同序，每类连续三题。脱敏时不访问工单目录、题面或验收内容。
CATEGORIES = {"feature": "跨文件功能", "bugfix": "缺陷", "refactor": "重构", "resume": "接续预置半成品"}


def read_public(path):
    """返回固定公告或协议 path 的原始字节；拒绝路径重定向、缺失与异常体积。"""
    r.require(path.resolve() == path and path.is_file() and path.stat().st_size <= 8 * 1024 * 1024,
              "公告或协议文件缺失、越界或过大")
    return path.read_bytes()


def check_trial(trial, limits):
    """核验公开回执 trial 的计量和质量约束；limits 为冻结的单试次上限，矛盾时拒绝整份公告。"""
    r.require((not trial.delivered or trial.resolved) and (not trial.resolved or trial.valid)
              and (trial.verified is not None) == (trial.arm == "H0" and trial.batch == "formal")
              and (not trial.verified or trial.patch), "公开评分或复验状态矛盾")
    r.require(trial.calls <= limits["max_model_turns"] and trial.tools <= limits["max_tool_calls"]
              and sum(trial.responses.values()) <= trial.calls
              and (trial.cached is None) == (trial.uncached is None)
              and (trial.cached or 0) + (trial.uncached or 0) <= trial.tokens, "公开用量矛盾")


def released():
    """只读公告与协议，返回两阶段已核验的日程和公开回执；任何失败都会在首次访问试次目录之前退出。"""
    raw = read_public(r.HERE / "published.json")
    data = metrics.study.Publication.model_validate_json(raw, strict=True)
    r.require(data.unsealed and data.state == "complete" and data.active is None, "两阶段尚未统一解封")
    batches = {b.id: b for b in data.batches}
    r.require(tuple(b.id for b in data.batches) == r.PHASES, "必须同时发布正式题与独立工单")
    for phase, b in batches.items():
        r.require(b.arms == ARMS[phase] and b.started == b.finished == CAPACITY[phase],
                  "分组不符或仍有未终结槽位")

    protocol = read_public(r.HERE / "protocol.json")
    r.require(r.sha(protocol) == data.protocol == r.digest(r.PLAN), "协议与宿主登记不一致")
    plan = json.loads(protocol)
    r.require(plan["study"] == STUDY and plan["seed"] == r.SEED and plan["model"] == data.requested == r.MODEL
              and data.archives == {"H0": r.BASE} and plan["base"] == r.BASE and plan["limits"] == r.LIMITS
              and plan["arms"] == ARMS and plan["phases"] == CAPACITY
              and data.max_trials == plan["max_trials"] == data.started == len(data.trials) == sum(CAPACITY.values())
              and data.max_calls == plan["max_calls"] == data.max_trials * r.LIMITS["max_model_turns"]
              and data.calls <= data.max_calls
              and data.calls == sum(t.calls for t in data.trials), "协议身份、归档或总账不符")
    cases = plan["cases"]
    r.require(len(cases["formal"]) == len(set(cases["formal"])) == 28
              and len(cases["stability"]) == len(set(cases["stability"])) == 4
              and set(cases["stability"]) <= set(cases["formal"]), "正式题或稳定性子集不符")
    r.require(len({t.report for t in data.trials}) == len(data.trials), "公告报告重复")
    published = iter(data.trials)
    result, runs = {}, set()
    for phase, b in batches.items():
        details, slots = r.design(phase, b.arms, cases)
        r.require(b.model_dump(exclude={"started", "finished"}) == details and len(slots) == b.finished,
                  "分组或预检分母偏离登记")
        matched = []
        for slot in slots:
            trial = next(published)
            r.require((trial.batch, trial.case, trial.arm, trial.repeat)
                      == (phase, slot["case"], slot["arm"], slot["repeat"])
                      and slot["run"] not in runs, "公告与登记槽位错位或试次重复")
            check_trial(trial, plan["limits"])
            runs.add(slot["run"])
            matched.append((slot, trial))
        result[phase] = b, matched
    return data.protocol, result


def load_phase(phase):
    """核验两批解封后只投影 phase 的回执，返回协议摘要、批次和白名单明细；不接受任意路径。"""
    r.require(phase in ARMS, "未知阶段")
    protocol, phases = released()
    batch, matched = phases[phase]
    rows = []
    for slot, trial in matched:
        # 槽位来自登记算法，逐份检查宿主回执与已发布字段相等，忽略任意额外文本。
        path = r.TRIALS / slot["run"] / "result.json"
        record = metrics.project(trial, path, slot["run"])
        for i in range(1, 4):
            record.pop(f"triggered_{i}")
        if phase == "tickets":
            # design 已核验 T01 到 T12 的连续编号。按编号分组，不能按打乱后的执行顺序分组。
            record["category"] = tuple(CATEGORIES)[(int(trial.case[1:]) - 1) // 3]
        rows.append(dict(batch=phase, arm=trial.arm, case=trial.case, repeat=trial.repeat, run=slot["run"],
                         stop=trial.stop, interrupted=trial.stop == "host_interrupted",
                         repo=metrics.repository(trial.case), started=True, **record))
    return protocol, batch, rows


def stability(rows):
    """从正式题 rows 计算 H0、M 的三轮交付次数及共同可判交集，缺任意一轮评分的题不补零。"""
    stable = sorted({t["case"] for t in rows if t["repeat"] > 1})
    groups = {}
    for arm in ARMS["formal"]:
        counts = {}
        for case in stable:
            trials = [t for t in rows if t["case"] == case and t["arm"] == arm and t["valid"]]
            if {t["repeat"] for t in trials} == {1, 2, 3}:
                counts[case] = sum(t["delivered"] for t in trials)
        groups[arm] = dict(cases=counts, n=len(counts), any3=sum(v > 0 for v in counts.values()),
                           all3=sum(v == 3 for v in counts.values()))
    current, reference = (groups[arm]["cases"] for arm in ARMS["formal"])
    common = sorted(current.keys() & reference.keys())
    paired = dict(cases=common, n=len(common),
                  any3=[sum(side[c] > 0 for c in common) for side in (current, reference)],
                  all3=[sum(side[c] == 3 for c in common) for side in (current, reference)])
    return dict(planned=metrics.PLANNED_STABLE, eligible=len(stable), groups=groups, comparisons={"M": paired})


def analyse(phase):
    """返回 phase 统计。正式主表和抽样只纳入首试，独立工单保留单臂分母，不构造虚拟对照。"""
    protocol, batch, rows = load_phase(phase)
    primary = [t for t in rows if t["repeat"] == 1]
    report = dict(study=STUDY, phase=phase, protocol=protocol, seed=r.SEED,
                  planned_cases=batch.planned, eligible_cases=batch.eligible, started=batch.started,
                  groups=[metrics.group(arm, primary, batch.planned) for arm in batch.arms],
                  comparisons=[], review=metrics.review(rows), trials=rows)
    if phase == "formal":
        extra = [t for t in rows if t["repeat"] > 1]
        report["draws"] = metrics.DRAWS
        report["comparisons"] = [metrics.compare(phase, primary, "H0", "M")]
        report["stability"] = stability(rows)
        report["additional"] = [metrics.group(arm, extra, metrics.PLANNED_STABLE * 2) for arm in batch.arms]
    else:
        report["categories"] = {
            key: metrics.group("H0", [t for t in primary if t["category"] == key], 3) for key in CATEGORIES
        }
    return report


def markdown(report):
    """由脱敏 report 生成中文报告；稳定性表明确标示 H0 对 M，工单只说明 H0 单臂结果。"""
    formal = report["phase"] == "formal"
    title = "正式首试与稳定性" if formal else "独立工单"
    lines = [f"# 独立基线 · {title}", "", f'协议 {report["protocol"]}。每组计划 {report["planned_cases"]} 题，'
             f'预检合格 {report["eligible_cases"]} 题，全批启动 {report["started"]} 次。', ""]
    if formal:
        lines += ["主表只计首试，H0 与原生 M 按同题同轮配对，差值按 H0 减 M 计算。"
                  "M 非流式，一条 Bash 动作可以包含多条命令，正常结束要求 Submitted。"
                  "H0 使用流式响应和结构化工具，单列入口复验。两组的工具次数不能视为等量工作。", ""]
    else:
        lines += ["工单只运行 H0，单列验收结果，不与公开仓库合并，不估计组间增益。", ""]
    groups = report["groups"]
    lost = [t for t in report["trials"] if t["interrupted"]]
    if lost:
        lines += [f'主机中断 {len(lost)} 次，已发送 {sum(t["calls"] for t in lost)} 次请求。'
                  "保留在启动分母中，无最终补丁，不纳入可评分配对。"
                  "这两次的工具数、时长和 token 仅为已落盘下限，涉及它们的汇总也按下限解读。", ""]
    lines += metrics.table("版本|计划|预检合格|启动|可评分|设施无效|其他不可评分|用量完整", [
        [g[k] for k in ("arm", "planned", "eligible", "started", "valid", "infrastructure", "ungraded", "complete")]
        for g in groups])
    lines += metrics.table("版本|交付|交付率|按计划下限|通过|通过率|按计划下限|入口复验|交付且复验通过", [
        [g["arm"], *[item for m in metrics.METRICS for item in (
            g[m], metrics.display(g["rates"][m], True), metrics.display(g["planned_lower_bounds"][m], True))],
         g["verified"], g["verified_delivery"]] for g in groups])
    lines += metrics.costs_table([(g["arm"], g["costs"]) for g in groups])
    lines += ["交付率和独立通过率按全部启动计。≥ 表示用量下限，— 表示不适用或不可估计。"
              "未提供真实账单，无法估计金额。响应同名不保证服务端版本固定。", ""]
    if formal:
        lines += [f'质量配对要求双方可评分，用量配对要求双方用量完整，双项可比取交集。'
                  f'按题重采样 {report["draws"]} 次，种子 {report["seed"]}。题号后 # 表示轮次。', ""]
        lines += [line.replace("候选", "H0").replace("对照", "M")
                  for line in metrics.comparison_lines(report["comparisons"][0])]
        stable = report["stability"]
        matched = stable["comparisons"]["M"]
        lines += ["## 稳定性", "", f'预选 {stable["planned"]} 题，预检合格 {stable["eligible"]} 题。'
                  "每题含首试共三轮，只统计三轮均可评分的题。", ""]
        lines += metrics.table("版本|三轮可判|至少一次交付|三次均交付|追加轮启动|追加轮可评分|追加轮用量完整", [
            [g["arm"], s["n"], s["any3"], s["all3"], g["started"], g["valid"], g["complete"]]
            for g in report["additional"] for s in [stable["groups"][g["arm"]]]])
        lines += metrics.table("共同可判题数|至少一次（H0 / M）|三次均交付（H0 / M）", [
            [matched["n"], *[" / ".join(map(str, matched[key])) for key in ("any3", "all3")]]])
    else:
        lines += ["## 分类型验收", ""]
        lines += metrics.table("类型|启动|可评分|设施无效|其他不可评分|用量完整|通过|交付|交付率", [
            [CATEGORIES[key], g["started"], g["valid"], g["infrastructure"], g["ungraded"], g["complete"],
             g["resolved"], g["delivered"], metrics.display(g["rates"]["delivered"], True)]
            for key, g in report["categories"].items()])
    review = report["review"]
    lines += ["## 复核入口", "", f'全批独立通过但未交付 {len(review["passed_undelivered"])} 次，'
              f'用量不完整 {len(review["incomplete"])} 次，完整用量 P95 为 {metrics.display(review["token_p95"])} token。'
              "参见[脱敏明细](analysis.csv)和[完整统计](analysis.json)。", ""]
    return "\n".join(lines)


def write_report(phase):
    """只替换 phase 固定输出目录的派生文件并返回目录；输入核验失败时不创建目录。"""
    report = analyse(phase)
    files = {"analysis.json": json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
             "analysis.md": markdown(report), "analysis.csv": metrics.csv_rows(report["trials"])}
    if report["comparisons"]:
        pair = report["comparisons"][0]
        summary = []
        for metric in metrics.METRICS:
            score = pair["quality"][metric]
            boot = score["bootstrap"]
            lo, hi = boot["interval_pp"] or (None, None)
            summary.append(dict(candidate="H0", reference="M", metric=metric, matched=pair["quality"]["n"],
                                metered=len(pair["metered"]["slots"]), cost_matched=len(pair["comparable"]["slots"]),
                                wins=len(score["wins"]), losses=len(score["losses"]), ties=score["ties"],
                                delta_pp=score["delta_pp"], cases=boot["cases"], lower_pp=lo, upper_pp=hi,
                                token_change=pair["comparable"]["token_change"],
                                duration_change=pair["comparable"]["duration_change"]))
        files["comparisons.csv"] = metrics.csv_rows(summary)
    target = r.ROOT / "output" / STUDY / phase
    r.require(target.resolve() == target, "输出目录越界")
    target.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        with NamedTemporaryFile(dir=target, delete=False) as stream:
            stream.write(content.encode("utf-8"))
        os.replace(stream.name, target / name)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=r.PHASES, help="统一解封后的阶段名")
    try:
        print(write_report(parser.parse_args().phase))
    except (KeyError, TypeError, OSError, ValueError):
        # 校验器的原始错误可能包含输入片段，命令行只给出脱敏提示。
        raise SystemExit("未导出，请核验统一解封、两阶段终结、协议摘要、回执及输出目录。") from None
