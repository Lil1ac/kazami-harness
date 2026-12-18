"""版本对照的只读视图。协议与公开回执均来自受控目录，HTTP 不接受任意文件路径。"""

from collections import Counter
import csv
import hashlib
import io
import json
from pathlib import Path
import sys

from .report import summarize
from .development import published_development

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))  # 打包后读随应用发布的静态记录。
PUBLIC = ROOT / "evals/versions"  # 不在此目录中保存仓库答案、日志或模型凭据。
STATES = {"pending": "未执行", "passed": "通过", "failed": "未通过", "download": "镜像获取失败"}  # 容器预检结果。


def validate_plan(plan):
    """校验 plan 中开发、正式和重复试次的精确集合及各组先手平衡，异常拒绝展示。"""
    cases = {r["instance_id"]: r for r in plan["cases"]}
    if (len(cases) != len(plan["cases"]) or len(cases) != 34 or set(cases) & set(plan["excluded"])
            or Counter(r["split"] for r in cases.values()) != {"dev": 4, "test": 30}
            or sum(r["stability"] for r in cases.values()) != 6
            or any(r["stability"] and r["split"] != "test" for r in cases.values())
            or set(plan["arms"]) != set("ABC") or plan["approved_model_requests"] != 0
            or plan["model"] is not None or plan["grader"] != "swebench==4.1.0"
            or len(set(plan["excluded"])) + plan["eligible"] != 500):
        raise ValueError("题目划分或离线授权不符")
    expected = {(key, arm, repeat) for key, row in cases.items() for arm in plan["arms"]
                for repeat in range(3 if row["stability"] else 1)}
    slots = plan["schedule"]
    if len(slots) != len(expected) or {(s["case"], s["arm"], s["repeat"]) for s in slots} != expected:
        raise ValueError("试次缺失、重复或越界")
    firsts = Counter()
    for i in range(0, len(slots), 3):
        group = slots[i:i + 3]
        if len({(s["case"], s["repeat"]) for s in group}) != 1:
            raise ValueError("同题各组必须相邻")
        row = group[0]
        if not row["repeat"] and cases[row["case"]]["split"] == "test":
            firsts[row["arm"]] += 1
    if firsts != dict.fromkeys("ABC", 10):
        raise ValueError("正式题先手不平衡")
    # 仅校验数量会放过先看正式题再校准、或将某题复测提到首试之前的错误。
    stages = [(cases[s["case"]]["split"], s["repeat"]) for s in slots[::3]]
    if stages != [("dev", 0)] * 4 + [("test", 0)] * 30 + [("test", 1)] * 6 + [("test", 2)] * 6:
        raise ValueError("校准、正式首试和稳定性阶段次序不符")


def comparison(plan, trials):
    """从 plan 和已核对的引擎 trials 统计正式首试及重复稳定性。未知、无效和未执行均单列。"""
    validate_plan(plan)
    schedule = {(s["case"], s["arm"], s["repeat"]) for s in plan["schedule"]}
    index = {}
    for row in trials:
        key = (row["case_id"], row["strategy"], row["repeat"])
        if key not in schedule or key in index:
            raise ValueError("无法归属到唯一冻结试次")
        index[key] = row
    cases = [r["instance_id"] for r in plan["cases"] if r["split"] == "test"]
    stable = [r["instance_id"] for r in plan["cases"] if r["stability"]]
    primary = [r for (k, _, n), r in index.items() if k in cases and n == 0]

    def valid(row):
        """仅接纳 row 中有明确有效标记和外部评分的结果；空值表示未完成。"""
        return bool(row and row.get("comparison_valid") and not row.get("interrupted")
                    and (row.get("grade") or {}).get("status") in {"passed", "failed"})

    # 旧、新版本额外使用的入口复验必须另列，不把其中一组的增强标准强加给其他组。
    normalized = [dict(r, success=r["execution_status"] == "completed" and r["grade"]["status"] == "passed")
                  for r in primary if valid(r)]
    # 未结算的试次不可发布单位成功成本；积分和美元也不得直接相加。
    costs = [r.get("cost") for r in primary if r.get("cost")]
    credits = sum("known_microcredits" in c for c in costs)
    if credits and credits != len(costs):
        raise ValueError("同轮只允许同一种计价单位")
    summary = summarize(dict(
        budget={"limit_microcredits": None} if credits else {},
        cases=[dict(id=k) for k in cases],
        schedule=[dict(strategy=a) for k, a, n in schedule if k in cases and not n],
        experiment=dict(groups=[dict(id=k, executor="mini_swe_agent" if k == "A" else "agent_harness",
                                     context_policy="native" if k == "A" else "hybrid")
                                for k in plan["arms"]], repeats=1, seed=20261211),
        trials=normalized))
    for group in summary["groups"]:
        arm = group["strategy"]
        started = [r for r in primary if r["strategy"] == arm]
        group["known_tokens"] = sum(r["known_tokens"] for r in started)
        group["model_calls"] = sum(r["model_calls"] for r in started)
        group["tool_calls"] = sum(r.get("tool_calls", 0) for r in started)
        group["usage_complete"] = bool(started) and all(r["usage_complete"] for r in started)
        group["tokens_per_success"] = (group["known_tokens"] / group["successes"]
                                       if group["successes"] and group["usage_complete"] else None)
        group["cost_complete"] = bool(started) and all((r.get("cost") or {}).get("complete") for r in started)
        if costs:
            unit = "microcredits" if credits else "usd_picos"
            amount = sum((r.get("cost") or {}).get(f"known_{unit}", 0) for r in started)
            group[f"known_{unit}"] = amount
            for metric, number in (("resolved", group["patch_passes"]), ("delivery", group["successes"])):
                group[f"cost_per_{metric}_{unit}"] = amount / number if number and group["cost_complete"] else None
        repeats = []
        for key in stable:
            rows = [index.get((key, arm, i)) for i in range(3)]
            if all(valid(r) for r in rows):
                repeats.append([r["grade"]["status"] == "passed" for r in rows])
        group.update(invalid=len(started) - group["finished"], pending=len(cases) - len(started),
                     stable_tasks=len(repeats), any3=sum(map(any, repeats)) if repeats else None,
                     all3=sum(map(all, repeats)) if repeats else None,
                     verified=sum(r["success"] for r in started if valid(r) and r.get("entry"))
                     if any(valid(r) and r.get("entry") for r in started) else None)
    return summary


def read_report(directory=PUBLIC):
    """从 directory 读取同一协议的脱敏回执，返回展示数据。尚未发布时只显示题单。"""
    raw = (directory / "protocol.json").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    plan = json.loads(raw)
    validate_plan(plan)
    path = directory / "offline.json"
    data = json.loads(path.read_bytes()) if path.exists() else {"digest": digest}
    if data["digest"] != digest:
        raise ValueError("发布记录不属于当前题单")
    if path.exists() and set(data["cases"]) != {r["instance_id"] for r in plan["cases"]}:
        raise ValueError("已发布的题号与协议不符")
    cases = []
    for row in plan["cases"]:
        key = row["instance_id"]
        detail = data.get("cases", {}).get(key, {})
        if (detail.get("status", "pending") not in STATES
                or (detail.get("status") == "passed" and not all(
                    detail.get(field) for field in ("report", "certificate", "image_id", "script")))):
            raise ValueError("容器状态未知或缺少通过凭证")
        cases.append(dict(row, **detail, order="".join(
            s["arm"] for s in plan["schedule"] if s["case"] == key and not s["repeat"])))
    certified = {r["instance_id"] for r in cases if r.get("status") == "passed"}
    readiness = {
        "dev": sum(r["instance_id"] in certified and r["split"] == "dev" for r in cases),
        "formal": sum(r["instance_id"] in certified and r["split"] == "test" for r in cases),
        "stability": sum(r["instance_id"] in certified and r["stability"] for r in cases),
        "slots": sum(s["case"] in certified for s in plan["schedule"]),
    }
    development = published_development(directory / "development.json", digest, plan)
    actual_calls = sum(row["calls"] for row in development["trials"]) if development else 0
    return dict(digest=digest, cases=cases, arms=plan["arms"], archives=plan["archives"], development=development,
                excluded=len(plan["excluded"]), eligible=plan["eligible"], revision=plan["revision"],
                planned=len(plan["schedule"]), readiness=readiness, limits=plan["limits"], model_requests=actual_calls,
                checks=data.get("checks", []), probes=data.get("probes", []), history=data.get("history", []),
                summary=comparison(plan, []), updated=data.get("updated"))


def export_report(report, fmt):
    """将公开 report 生成为 fmt 指定的 JSON、逐题或开发集 CSV 及 Markdown；不导出内部日志。"""
    if fmt == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    cases = report["cases"]
    if fmt == "trials":
        trials = (report.get("development") or {}).get("trials", [])
        stream = io.StringIO()
        if trials:
            writer = csv.DictWriter(stream, fieldnames=list(trials[0]))
            writer.writeheader()
            for trial in trials:
                writer.writerow(dict(trial, responses=json.dumps(trial["responses"], ensure_ascii=False)))
        return "\ufeff" + stream.getvalue()
    if fmt == "csv":
        stream = io.StringIO()
        columns = ["instance_id", "repo", "difficulty", "split", "stability", "order", "targets",
                   "regressions", "status", "reason", "detail", "report", "certificate", "script"]
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(cases)
        return "\ufeff" + stream.getvalue()
    checks = report["checks"]
    ready = report["readiness"]
    lines = ["# AgentHarness 版本评测", "",
             f"协议 \x60{report['digest']}\x60", "",
             f"4 道开发题，30 道正式题，其中 6 道预选重复。原计划 {report['planned']} 次。离线预检不调用模型。",
             f"容器预检通过 {sum(r.get('status') == 'passed' for r in cases)}/{len(cases)}。"
             f"可靠性用例通过 {sum(r['status'] == 'passed' for r in checks)}/{len(checks)}。", "",
             f"已获证书的开发题 {ready['dev']}/4、正式题 {ready['formal']}/30、稳定性题 {ready['stability']}/6，"
             f"共覆盖 {ready['slots']}/{report['planned']} 个计划试次。正式集待测。", ""]
    if report.get("development"):
        dev = report["development"]
        lines += ["## 开发集真实模型记录", "", f"请求模型 {dev['requested']}，合计 {report['model_requests']} 次请求。"
                  "首试、补测、诊断和优化对照分开统计。B′ 指额外采用空角色字段适配的旧版。", "",
                  "|批次|题号|版本|轮次|响应名及次数|补丁|交付|入口复验|已知 token|",
                  "|---|---|---|---:|---|---|---|---|---:|"]
        for item in dev["trials"]:
            arm = "B′" if item["arm"] == "B" and item["batch"] != "dev" else item["arm"]
            values = ["通过" if item[k] else "未通过" for k in ("resolved", "delivered", "verified")]
            if arm == "A":
                values[-1] = "无此项"
            models = "、".join(f"{name} × {n}" for name, n in item["responses"].items()) or "—"
            lines.append(f"|{item['batch']}|{item['case']}|{arm}|{item['repeat']}|{models}|{'|'.join(values)}|"
                         f"{'' if item['complete'] else '≥'}{item['tokens']}|")
        lines += ["", "## 离线预检", ""]
    for arm, title in report["arms"].items():
        lines.append(f"- {arm} 组 {title} {report['archives'].get(arm, '')}")
    lines += ["", "|题号|划分|首轮顺序|目标 / 回归|容器预检|", "|---|---|---|---|---|"]
    for r in cases:
        lines.append(f"|{r['instance_id']}|{r['split']}{' · 重复' if r['stability'] else ''}|{r['order']}|"
                     f"{r.get('targets', '—')} / {r.get('regressions', '—')}|{STATES[r.get('status', 'pending')]}|")
    lines += [""] + [f"- {r['instance_id']} · {r['detail']}。" for r in cases if r.get("detail")]
    lines += ["", "## 可靠性用例", ""]
    for number, row in enumerate(report["history"], 1):
        lines.append(f"- 第 {number} 轮通过 {row['counts'].get('passed', 0)}/{sum(row['counts'].values())}，"
                     f"HTTP、恢复、项目轮询上限分别为 {row['http_wait_seconds']}、{row['job_wait_seconds']}、"
                     f"{row['project_wait_seconds']} 秒。")
    lines.extend(["", "以下逐项列出最后一轮，各轮单独保存，不合并成绩。", ""])
    lines.extend(f"- {r['category']} · {r['status']} · \x60{r['name']}\x60" for r in checks)
    return "\n".join(lines) + "\n"
