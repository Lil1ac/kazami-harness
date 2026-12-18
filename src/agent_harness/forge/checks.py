"""把 GitHub 三类检查按受检版本和重跑批次收敛，旧失败只保留作历史。"""

import re
from .github import clean, RemoteError
from .store import digest, get, put, notice


def classify(text):
    """只把 text 中明确的编译、静态检查或断言证据列为可返修，环境错误优先。"""
    for name, pattern in (
        ("权限或凭据", r"permission denied|unauthori[sz]ed|forbidden|authentication failed"),
        ("网络故障", r"connection (reset|refused)|network error|timed? ?out|could not resolve"),
        ("依赖或环境", r"no matching distribution|module.?not.?found|command not found|npm ci|install dependencies"),
        ("断言失败", r"assertionerror|assertion failed|failed .*::|expected .+ (?:but|got)|assert_equal"),
        ("类型错误", r"error ts\d+|incompatible types|type mismatch"),
        ("编译错误", r"syntaxerror|compilation failed|error (?:cs|c|e)\d{3,}"),
        ("代码规范", r"\b(?:eslint|ruff|flake8)\b.+(?:error|[a-z]\d{3})"),
    ):
        if re.search(pattern, text, re.I):
            return name
    return "待人工判断"


async def checks(client, repo, sha, merge=None):
    """按 repo、sha 查询检查和状态。merge 为已核对的临时合并版本，缺权限不会伪造成功。"""
    prefix = f"/repos/{repo}"
    result, gaps = [], []
    for target in dict.fromkeys(filter(None, (sha, merge))):
        for kind, url, field in (("check", f"/commits/{target}/check-runs", "check_runs"),
                                 ("status", f"/commits/{target}/statuses", None),
                                 ("actions", "/actions/runs", "workflow_runs")):
            try:
                items = await client.pages(prefix + url, {"head_sha": target} if kind == "actions" else {}, field)
            except RemoteError as error:
                if error.status in (403, 404) and error.code != "forge_limit":
                    gaps.append(kind)
                    continue
                raise
            for item in items:
                tested = item.get("head_sha") or item.get("sha") or target
                if tested != target:
                    continue
                state = item.get("conclusion") or item.get("state") or item.get("status") or "unknown"
                name = clean(item.get("context") or item.get("name"), 180)
                attempt = int(item.get("run_attempt") or 1)
                output = item.get("output") or {}
                detail = clean("\n".join(filter(None, [item.get("description"), output.get("title"),
                                                       output.get("summary"), output.get("text")])), 4000)
                if state in ("failure", "error") and kind == "actions":
                    try:
                        jobs = await client.pages(prefix + f"/actions/runs/{int(item['id'])}/attempts/{attempt}/jobs", field="jobs")
                        detail = clean("\n".join(f"{job['name']} / {step['name']}" for job in jobs
                                         for step in job.get("steps", []) if step.get("conclusion") == "failure"), 4000)
                    except RemoteError:
                        detail = "无法读取失败步骤，请到 GitHub 查看日志。"
                if state in ("failure", "error") and kind == "check" and output.get("annotations_count"):
                    try:
                        notes = await client.call(prefix + f"/check-runs/{int(item['id'])}/annotations", {"per_page": 20})
                        detail = clean(detail + "\n" + "\n".join(f"{a.get('path')}:{a.get('start_line')} {a.get('message')}" for a in notes), 5500)
                    except RemoteError:
                        gaps.append("annotations")
                result.append(dict(kind=kind, name=name, target=tested, head=sha, check=int(item["id"]),
                                   attempt=attempt, state=state, detail=detail, source=(item.get("app") or {}).get("id") or item.get("workflow_id"),
                                   started=item.get("started_at") or item.get("run_started_at") or item.get("created_at"),
                                   finished=item.get("completed_at") or item.get("updated_at"),
                                   url=clean(item.get("html_url") or item.get("target_url"), 600),
                                   reason=classify(detail) if state in ("failure", "error") else ""))
    return result, sorted(set(gaps))


def record_checks(db, pr, items, gaps, alert):
    """在 db 内为 pr 追加 items，gaps 标出缺失能力，alert 控制同一失败的通知。"""
    issue, project = pr["issue"], pr["project"]
    latest = {}
    # 只把同一提交与有效合并版本的已知批次参与比较，防止慢请求晚到后旧失败复活。
    for key in pr.get("checks", []):
        old = get(db, "ci_checks", key)
        if old and old["head"] == pr["head"] and old["target"] in {pr["head"], pr.get("merge")}:
            latest[(old["target"], old["kind"], old["source"], old["name"])] = old
    for item in items:
        if item["head"] != pr["head"] or item["target"] not in {pr["head"], pr.get("merge")}:
            continue
        key = digest(issue, pr["number"], item["target"], item["kind"], item["check"], item["attempt"])
        previous = get(db, "ci_checks", key)
        if previous and previous["state"] not in ("pending", "queued", "in_progress", "waiting", "requested") and (
                item["state"] in ("pending", "queued", "in_progress", "waiting", "requested")
                or (previous.get("finished") or "") > (item.get("finished") or "")):
            item = previous
        row = put(db, "ci_checks", key, dict(item, issue=issue, project=project, run=pr["run"]))
        group = (row["target"], row["kind"], row["source"], row["name"])
        if group not in latest or (row["check"], row["attempt"]) >= (latest[group]["check"], latest[group]["attempt"]):
            latest[group] = row
    active = sorted(latest.values(), key=lambda x: x["id"])
    failed = [x for x in active if x["state"] in ("failure", "error")]
    states = {x["state"] for x in active}
    summary = ("失败" if failed else "检查不全" if gaps else "暂无检查" if not active else "通过" if states == {"success"}
               else "执行中" if states & {"in_progress", "queued", "pending", "waiting", "requested"} else "需核对")
    # 同一提交重跑时，新批次或挂起检查使上次返修许可失效。
    version = digest(issue, pr["head"], pr["base_sha"], [(x["id"], x["state"], x["detail"]) for x in active], gaps)
    eligible = (bool(failed) and not gaps and not states - {"failure", "error", "success", "neutral", "skipped"}
                and any(x["reason"] in {"断言失败", "编译错误", "类型错误", "代码规范"} for x in failed)
                and not any(x["reason"] in {"依赖或环境", "权限或凭据", "网络故障"} for x in failed))
    signature = digest(sorted((x["name"], x["reason"], re.sub(r"\b[0-9a-f]{7,40}\b", "", x["detail"][:500])) for x in failed))
    if failed:
        put(db, "ci_evidence", version, dict(issue=issue, project=project, run=pr["run"], head=pr["head"],
            signature=signature, failures=[x["id"] for x in failed], eligible=eligible), insert=True)
        if alert:
            notice(db, issue, version, "CI 检查失败", failed[0]["name"] + " · " + failed[0]["reason"], pr["run"])
    return dict(pr, ci=summary, checks=[x["id"] for x in active], evidence=version, gaps=gaps, eligible=eligible)
