"""按已签发的工单对照日程独立复核公开验收和隐藏评分。只处理证据，不运行模型或重放工具。"""

from collections import Counter
import json
from pathlib import Path
from statistics import median
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import protocol as u
import seal
import quarantine
import ticket_receipts as tr
from paired_results import comparisons, paired_subset, totals, format_difference, write_bundle
from protocol import r, p, tp

OUT = u.ROOT / "output/issue-abc-v2"  # 发布脱敏回执和报告，保留运行原件在 .runtime。
LABELS = {"A":"旧版", "B":"新版普通", "C":"新版严格"}  # 所有数量均按首试计。
CATEGORY = {"feature":"跨文件功能", "bugfix":"缺陷修复", "refactor":"重构", "resume":"接续"}  # 原始题库分类。
FIELDS = {"delivered":"完整交付", "correct":"补丁通过", "supported":"有公开证据的正确交付"}


def ledger(path, count):
    """读取 path 下的网络账本，核对 count 次连接完整性和预算；返回服务独立上报的计量。"""
    records = [json.loads(line) for line in (path/"requests.jsonl").read_bytes().splitlines()]
    expected = list(range(1,count+1))
    r.require(0 < count <= 60 and all([v["n"] for v in records if k in v] == expected
                                    for k in ("started","wire","status","body_sha"))
              and all(x["status"]==200 and x["peer"] for x in records if "status" in x)
              and all(x["model"]==p.MODEL and x["stream"] and not x["guidance"] for x in records if x.get("started")),
              "请求轮次、端点计量或提示不符")
    return [x["account"] for x in records if x.get("account")]


def check_slot(item, plan):
    """对 plan 的 item 复算各类状态及费用，核验未越过发单上限，返回净化后的逐题指标。"""
    folder = u.HOME/"trials"/item["run"]
    run, data = folder/"r"/item["run"], folder/"artifacts"
    row = r.read(folder/"result.json")
    manifest, summary = r.read(run/"run.json"), r.read(run/"summary.json")
    task, cfg = manifest["task"], manifest["config"]
    key,arm = item["case"], item["arm"]
    cert = r.read(tp.PLAN)
    catalog = tp.validate_plan(cert)[key]
    r.require(not row["simulation"] and row["measured"] and all(row[k]==v for k,v in item.items())
              and row["run"] == summary["run_id"] == manifest["run_id"]
              and r.read(folder/"started.json")["plan"] == r.digest(u.PLAN)
              and tp.r.sha(task["prompt"].encode()) == catalog["issue_sha256"]
              and tp.r.sha(tp.canonical(r.read(data/"baseline.json"))) == catalog["baseline_sha256"]
              and cfg["requested_model"] == p.MODEL and cfg["custom_providers"][cfg["provider"]]["base_url"]
              == p.ENDPOINT.removesuffix("/chat/completions")
              and all(cfg["limits"][k] == v for k,v in p.LIMITS.items())
              and cfg["auto_repair"] == (arm == "B") and cfg["tools"] == tp.TOOLS,
              "协议、身份或预算不符")
    late = row["reason"]=="cleanup_unconfirmed" and quarantine.recorded(folder,row)
    r.require(row["grade_sha"]==r.digest(data/"grade.json") and row["ledger_sha"]==r.digest(folder/"requests.jsonl")
              and summary["cleanup_status"]==row["cleanup"]
              and (row["cleanup"] in ("complete","not_needed") or (late and row["cleanup"]=="unknown"))
              and summary["execution_status"]==row["execution"] and summary["usage_complete"]
              and summary["model_turns"]==summary["http_attempts"]==row["wire"]==row["calls"]
              and summary["tool_calls"]==row["tools"]<=40 and summary["repair_attempts"]==row["repairs"]<=2
              and summary["usage"]["total_tokens"]==row["tokens"], "请求、执行或清理终态不符")
    ledger(folder, row["calls"])
    events = [json.loads(line) for line in (run/"events.jsonl").read_bytes().splitlines()]
    replies = [event["payload"] for event in events if event["type"]=="model_response"]
    r.require(events[-1]["type"]=="run_finished" and len(replies)==row["calls"]
              and sum(e["usage"]["total_tokens"] for e in replies)==row["tokens"]
              and Counter(e.get("response_model") or "unknown" for e in replies)==row["models"]
              and (summary.get("verification") or {}).get("status") == row["smoke"]
              and (summary.get("issue_baseline") or {}).get("status") == row["baseline"], "模型事件或验证事实不符")
    if arm == "B":
        flow = task["issue_workflow"]
        accounts = ledger(folder/"intake", 1)
        r.require(row["intake_sha"]==r.digest(folder/"intake/requests.jsonl") and len(accounts)==1
                  and accounts[0]["usage"]["total_tokens"]==row["intake_tokens"]
                  and accounts[0]["model"]==row["intake_model"] and task["issue"]["verification_mode"]=="standard"
                  and not task["issue"]["commands"] and flow["source"]=="discovered" and flow["command"]==u.SMOKE
                  and row["bindings"]==0 and bool(row["manual"])==(row["intake"]!="extracted"), "普通策略或理解计量不符")
    else:
        r.require(not (folder/"intake/requests.jsonl").exists() and not task.get("issue_workflow")
                  and (arm=="A" or task["issue"]["verification_mode"]=="strict")
                  and task["issue"]["commands"]=={"行为":u.probe(key)}
                  and row["manual"]==row["bindings"]==1, "手工准备或绑定不符")
    for path in (data/"commands").glob("ah-ticket-*.json"):
        if not path.name.endswith(".removed.json"):
            removed = path.with_suffix(".removed.json")
            if late and not removed.exists():
                check = r.read(data/"late-cleanup.json")
                r.require(check["source"]==r.digest(path) and check["name"]==path.stem
                          and check["missing"] and not check["listed"] and check["run"]==item["run"], "事后清理核验失败")
            else:
                r.require(removed.is_file() and r.read(removed)=={"removed":path.stem}, "命令清理不明")
            r.require(r.read(path)==dict(image=plan["image"],name=path.stem), "命令身份不明")
    if row["valid"]:
        fp = r.read(data/"submission.json")
        grade = r.read(data/"grade.json")
        candidate = json.loads(tr.check_files(data, fp, catalog))["files"]
        valid, correct, _ = tr.evaluate_grade(grade,cert,key,fp)
        public = r.read(data/"public.json")
        r.require(valid and correct==row["correct"] and grade["receipt"]["reason"]==row["reason"]
                  and grade["receipt"]["checks"]==row["checks"] and all(row[k]==v for k,v in fp.items())
                  and r.digest(data/"public.json")==row["public_sha"] and public["status"]==row["public"],
                  "公开或独立验收与交付不符")
        if public["status"] == "passed":
            before,after = (r.read(data/"public"/(n+".json")) for n in ("before","after"))
            r.require(before["status"]=="failed" and after["status"]=="passed"
                      and all(x["code_before"] and x["code_before"]==x["code_after"] for x in (before,after)),
                      "差分通过缺少原件")
        base = r.read(data/"baseline.json")
        r.require(sorted(n for n in set(base)|set(candidate) if base.get(n)!=candidate.get(n))==row["changed"],
                  "发布候选缺失改动")
    else:
        r.require(quarantine.recorded(folder,row), "存在未核验的不可评分试次")
        hashes = r.read(data/"quarantine.json")["content"]
        root = Path(task["workspace"])
        r.require(root.resolve()==root and root.parent==u.HOME/"work" and all(
            (root/n).resolve().is_relative_to(root) and r.digest(root/n)==h for n,h in hashes.items()), "封存原件变化")
    clean = row["execution"]=="completed"
    gate = clean and row["smoke"]=="passed" and (arm=="B" or row["public"]=="passed") and row["valid"]
    r.require(row["gate"]==gate and row["supported"]==(gate and row["correct"])
              and row["delivered"]==(clean and row["correct"])
              and row["automatic"]==(not row["manual"] and row["delivered"]), "交付口径不符")
    row.update(category=catalog["category"], events_sha=r.digest(run/"events.jsonl"), result_sha=r.digest(folder/"result.json"),
               test_changes=any(n.startswith("test") or "/test" in n for n in row["changed"]))
    return row


def verify(partial=False):
    """核对签发与计量；partial 为真时仅局部查错，不生成正式报告，返回已核验的行。"""
    plan = seal.load()
    if not partial:
        r.require(r.read(u.HOME/"formal-finished.json")==dict(sha=r.digest(u.PLAN),slots=36)
                  and not u.STOP.exists(), "整批尚未结束")
    rows = [check_slot(item, plan) for item in plan["slots"]
            if not partial or (u.HOME/"trials"/item["run"]/"result.json").exists()]
    r.require(len(rows)<=36 and sum("intake_tokens" in v for v in rows)<=12, "上限异常")
    return rows


def group(rows):
    """对单组 rows 汇总准备、公开检查、独立结果与费用，不把未执行测试算成通过。"""
    result = {key:sum(v[key] for v in rows) for key in (*FIELDS,"automatic","gate","manual","bindings","questions",
                                                       "valid","coverage_prompt","repairs","test_changes")}
    result.update(n=len(rows), usage=totals(rows), intake=Counter(v["intake"] for v in rows),
                  elapsed=median(v["elapsed"] for v in rows), reasons=Counter(v["reason"] for v in rows),
                  stop=Counter(str(v["stop"]) for v in rows), baseline=Counter(str(v["baseline"]) for v in rows),
                  smoke=Counter(str(v["smoke"]) for v in rows), public=Counter(v["public"] for v in rows),
                  repaired=sum(v["repairs"]>0 for v in rows), repair_pass=sum(v["repairs"]>0 and v["delivered"] for v in rows),
                  false_pass=[v["case"] for v in rows if v["gate"] and v["valid"] and not v["correct"]],
                  false_block=[v["case"] for v in rows if not v["gate"] and v["delivered"]])
    for field in ("target","regression"):
        checks = [v["checks"][field] for v in rows if field in v["checks"] and v["checks"][field]["total"]>0]
        result[field] = dict(observed=len(checks), passed=sum(x["passed"]==x["total"] for x in checks),
                             tests=sum(x["total"] for x in checks), successes=sum(x["passed"] for x in checks))
    return result


def aggregate(rows, paused=False):
    """汇总三组 rows；paused 仅在主动暂停且无未决发单时允许缺项，未执行试次绝不补零。"""
    slots = seal.load()["slots"]
    ended = {v["run"] for v in rows}
    pending = [v for v in slots if v["run"] not in ended]
    if paused:
        r.require((u.HOME/"frozen.pause").exists() and not u.STOP.exists()
                  and all(not (u.HOME/"trials"/v["run"]).exists() for v in pending)
                  and all(any(v["arm"]==arm for v in rows) for arm in LABELS), "暂停时有未核准终态或缺少整组")
    else:
        r.require(len(rows)==36 and not pending, "正式日程缺失")
    groups = {arm:group([v for v in rows if v["arm"]==arm]) for arm in LABELS}
    pairs = {}
    for name, subset in (("all",rows), ("scorable",paired_subset(rows)), ("same_model",paired_subset(rows,same_model=True))):
        pairs[name] = comparisons(subset, ("BA","CA","BC"), FIELDS, u.SEED)
    shared = {key for key in {v["case"] for v in rows} if sum(v["case"]==key for v in rows)==len(LABELS)}
    shared_groups = {arm:group([v for v in rows if v["case"] in shared and v["arm"]==arm]) for arm in LABELS}
    scope = [v for v in rows if v["arm"]=="B" and v["reason"]=="out_of_scope"]
    boundaries = dict(rejected=len(scope), before_tests=sum(not v["checks"] for v in scope),
                      tests=sum(v["test_changes"] for v in scope), reminded=sum(v["coverage_prompt"] for v in scope))
    return dict(schedule=r.digest(u.PLAN), recovery=r.digest(u.HERE/"recovery-seal.json"), usage=totals(rows),
                shared_groups=shared_groups, scope=boundaries,
                groups=groups, pairs=pairs, cases=sorted({v["case"] for v in rows}),
                ended=len(rows), scheduled=len(slots), not_started=pending)


def describe(rows, report):
    """把 rows 及 report 写为可读的对照说明，突出交付、人工接管、公开检查漏报和适用范围。"""
    groups = report["groups"]
    b = groups["B"]
    lines = ["# Kazami 12 张独立工单的三组实测", "",
             f"新版普通模式完整交付 **{b['delivered']}/{b['n']}**，其中无需人工补全且正确交付 **{b['automatic']}/{b['n']}**。"
             f"旧版和新版严格模式分别交付 {groups['A']['delivered']}/{groups['A']['n']} 和 {groups['C']['delivered']}/{groups['C']['n']}。"
             "结果仅说明本次固定工单的表现。", "",
             "## 实际结果", "",
             "| 模式 | 可评分 | 独立通过 | 完整交付 | 有公开证据的正确交付 | 公开检查放行 | 放行后独立失败 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    if report["not_started"]:
        pending = "、".join(v["case"]+" "+LABELS[v["arm"]] for v in report["not_started"])
        lines[2:2] = [f"**阶段汇总** · 已结束 {report['ended']}/{report['scheduled']} 次。{pending}未启动。"
                      "各组分母只含实际启动的试次。配对比较只用两组都已运行的工单。", ""]
    for arm,g in groups.items():
        n = g["n"]
        lines.append(f"| {arm} {LABELS[arm]} | {g['valid']}/{n} | {g['correct']}/{n} | {g['delivered']}/{n} | "
                     f"{g['supported']}/{n} | {g['gate']}/{n} | {len(g['false_pass'])} |")
    boundaries = report["scope"]
    lines += ["", f"普通组有 {boundaries['rejected']} 次交付超出题面限定的修改范围，其中 {boundaries['tests']} 次涉及测试文件。"
              f"{boundaries['before_tests']} 次在运行隐藏目标和回归前已被拒绝，无法据此判断相应业务实现是否正确。"
              f"其中 {boundaries['reminded']} 次出现执行后额外的补测提醒，不能将所有越界归因于该提醒。",
              "", "独立通过要求本地隐藏评分通过。完整交付还要求执行器正常完成、清理确认。公开放行是指满足本次预设的公开审核条件，"
              "不代表已经人工审核、合并或发布。普通组只看已发现的回归，另外两组还要求公开行为示例由失败转为通过。", "",
              "| 模式 | 公开回归通过 | 公开行为示例通过 | 隐藏目标全过 / 有结果 | 隐藏回归全过 / 有结果 | 提示补测 | 实际改测试 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm,g in groups.items():
        lines.append(f"| {LABELS[arm]} | {g['smoke'].get('passed',0)}/{g['n']} | {g['public'].get('passed',0)}/{g['n']} | "
                     f"{g['target']['passed']}/{g['target']['observed']} | {g['regression']['passed']}/{g['regression']['observed']} | "
                     f"{g['coverage_prompt']} | {g['test_changes']} |")
    lines += ["", "空补丁、越界改动或无法送评不推定任何隐藏检查通过。普通组的额外行为示例只在运行结束后测量，未反馈给模型。", "",
              "## 人工准备与返修", "",
              f"普通组自动提取成功 {b['intake'].get('extracted',0)} 题，模型要求澄清 {b['intake'].get('questions',0)} 题、"
              f"共 {b['questions']} 个问题，结构不可用 {b['intake'].get('invalid',0)} 题。"
              f"评测程序用预设字段模拟人工补全 {b['manual']} 题后继续。三组每题均使用完整原题。"
              "理解阶段只保存请求摘要、用量与结果分类。现有记录无法区分回复格式问题、客户端解析异常和字段校验失败。", "",
              "| 模式 | 手工整理或补全 | 逐项绑定 | 自动返修题数 | 返修总次数 | 返修后完整交付 | 执行中位秒数 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm,g in groups.items():
        lines.append(f"| {LABELS[arm]} | {g['manual']} | {g['bindings']} | {g['repaired']} | {g['repairs']} | "
                     f"{g['repair_pass']} | {g['elapsed']:.1f} |")
    lines += ["", "人工准备采用预先整理的公开字段和绑定数，未实测人的操作时间。若抽取不可用或需澄清，补全后的结果计入总交付，"
              "不计入无需人工补全的交付。返修指项目回归失败后由框架追加的修复轮，模型在一次循环内自行重试命令不计入。", "",
              "## 逐题核对", "", "| 题号 | 类别 | A 旧版 | B 新版普通 | C 新版严格 | 普通组理解 |",
              "| --- | --- | --- | --- | --- | --- |"]
    errors = {"target":"目标未过", "regression":"回归未过", "out_of_scope":"越界修改", "no_changes":"空补丁", "cleanup_unconfirmed":"清理中断",
              "invalid_input":"不可评分"}
    states = {"extracted":"自动提取", "invalid":"结构无效后补全", "questions":"澄清后补全"}
    for key in report["cases"]:
        table = {v["arm"]:v for v in rows if v["case"]==key}
        status = []
        for v in (table.get(arm) for arm in "ABC"):
            if not v:
                status.append("未启动")
                continue
            label = "交付" if v["delivered"] else "仅补丁通过" if v["correct"] else errors.get(v["reason"],v["reason"])
            status.append(label + ("，公开放行" if v["gate"] and not v["correct"] else ""))
        category = next(iter(table.values()))["category"]
        stage = states[table["B"]["intake"]] if "B" in table else "未启动"
        lines.append(f"| {key} | {CATEGORY[category]} | " + " | ".join(status) + f" | {stage} |")
    isolated = [v["case"]+v["arm"] for v in rows if v["reason"]=="invalid_input"]
    if isolated:
        lines += ["", "、".join(isolated)+" 留有二进制编译缓存，原样归档。评分器只接受 UTF-8，按不可评分保留在计划分母中，"
                  "不算通过。没有为此追加模型请求。隔离核验只调整调度器对上述终态的识别，未改变三组输入、预算和模型执行代码。"]
    late = [v["case"]+v["arm"] for v in rows if v["reason"]=="cleanup_unconfirmed"]
    if late:
        lines += ["", "、".join(late)+" 在等待容器清理回执时中断，事后确认容器已不存在。保留原始失败和用量，未重跑，未计入可评分子集。"]
    restored = [v["case"]+v["arm"] for v in rows if v.get("public_recovered")]
    if restored:
        lines += ["", "、".join(restored)+" 在独立评分完成后中断。仅对已封存的原候选恢复公开差分，未重新调用模型。"
                  "中断试次按运行记录估算修复耗时，未计入停机等待。"]
    lines += ["", "## 同题差异", "", "以下用量比较只覆盖三组都实际运行的工单，包含理解请求。", "",
              "| 模式 | 完整交付 | 请求 | Token |", "| --- | ---: | ---: | ---: |"]
    for arm,g in report["shared_groups"].items():
        bill = g["usage"]
        lines.append(f"| {LABELS[arm]} | {g['delivered']}/{g['n']} | {bill['wires']+bill['intake_calls']} | "
                     f"{bill['tokens']+bill['intake_tokens']:,} |")
    lines += ["", "| 子集 | 比较 | 指标 | 配对 | 进 | 退 | 差值（百分点） | 95% 区间 | 双侧 p |",
              "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name,pairs in report["pairs"].items():
        label = {"all":"全体","scorable":"三组均可评分","same_model":"同名且可评分"}[name]
        for pair in pairs:
            if name!="all" and pair["field"]!="delivered":
                continue
            lines.append(f"| {label} | {pair['contrast']} | {FIELDS[pair['field']]} | {format_difference(pair)} |")
    lines += ["", "按题整对重采样 10,000 次，精确双侧 McNemar 检验。三组同时改变工单准备、公开验证和运行版本，"
              "不能把差异全部归于其中一处。12 题来自既有独立合成集，不代表所有真实仓库。", "",
              "## 用量", "", "| 模式 | 修复请求 | 理解请求 | 修复 Token | 理解 Token | 总 Token |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for arm,g in groups.items():
        use = g["usage"]
        lines.append(f"| {LABELS[arm]} | {use['wires']} | {use['intake_calls']} | {use['tokens']:,} | "
                     f"{use['intake_tokens']:,} | {use['tokens']+use['intake_tokens']:,} |")
    use = report["usage"]
    lines += ["", f"累计 {use['wires']+use['intake_calls']:,} 次模型请求，{use['tokens']+use['intake_tokens']:,} 个 Token。"
              f"使用 ecnu-plus，服务返回模型名及次数为 {use['models']}。没有可核实的货币账单，未估算金额。", "",
              "[实验设计](../../evals/issue-abc-v2/preregistration.md) · [统计数据](analysis.json) · [逐次明细](trials.csv) · [文件校验](SHA256SUMS)"]
    return "\n".join(lines)


if __name__=="__main__":
    partial = "--partial" in sys.argv
    paused = "--paused" in sys.argv
    rows = verify(partial or paused)
    if partial:
        print("核验",len(rows),totals(rows))
    else:
        report = aggregate(rows,paused)
        print(write_bundle(OUT,report,rows,describe(rows,report)),report["usage"])

