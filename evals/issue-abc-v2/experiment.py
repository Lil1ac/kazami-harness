"""独立运行单个公开工单。模型会话关闭、候选冻结之后才访问本地盲测接口。"""

from collections import Counter
import json
from pathlib import Path
import sys
import time
from uuid import UUID, uuid4

import httpx

import protocol as u
from protocol import r, p, tp
import adapter as a
import ticket_worker as tw
import ticket_receipts as tr
from meter import Meter


class Transport(Meter):
    """沿用 HTTPS 端点、用量和提示检查，统一屏蔽宿主绝对目录。"""

    def __init__(self, folder, limit, work):
        """为 folder 登记 limit 次逻辑上限；只对工作区 work 和运行器固定路径做脱敏。"""
        super().__init__(folder, limit, u.STOP)
        self.aliases = [(work, "/testbed"), (Path(sys.executable), "python"), (u.ROOT, "/project")]

    async def handle_async_request(self, request):
        """将 request 最终序列化后的路径匿名化并交给原计量器，只记录脱敏后实际发出的摘要。"""
        content = request.content
        for path, alias in self.aliases:
            for raw in (str(path), path.as_posix()):
                content = content.replace(json.dumps(raw)[1:-1].encode(), alias.encode())
        if content != request.content:
            headers = request.headers.copy()
            headers["Content-Length"] = str(len(content))
            request = httpx.Request(request.method, request.url, headers=headers, content=content,
                                    extensions=request.extensions)
        return await super().handle_async_request(request)


def receipt(folder, calls):
    """核验 folder 下全部 calls 次请求，从签发、真实发头、HTTPS 到响应关闭按序一一对应。"""
    path = folder / "requests.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    ids = list(range(1, calls + 1))
    return dict(sha=r.digest(path), wire=sum(bool(ev.get("wire")) for ev in rows),
                ok=all([ev["n"] for ev in rows if kind in ev] == ids
                       for kind in ("started", "wire", "status", "body_sha"))
                   and all(ev["status"] == 200 and ev["peer"] for ev in rows if "status" in ev))


def metrics(result, events):
    """将 result 与原始 events 逐项交叉核对，返回可发布的修复阶段行为和计量总数。"""
    answers = [e.payload for e in events if e.type == "model_response"]
    usage = [event.get("usage") or {} for event in answers]
    total = sum(cost.get("total_tokens", 0) for cost in usage)
    baseline = getattr(result, "issue_baseline", None)
    return dict(execution=result.execution_status, stop=result.stop_reason, cleanup=result.cleanup_status,
                smoke=result.verification.status if result.verification else None,
                baseline=baseline.status if baseline else None,
                coverage_prompt=getattr(result, "issue_coverage_requested", False),
                repairs=result.repair_attempts, models=Counter(v.get("response_model") or "unknown" for v in answers),
                calls=result.model_turns, tools=result.tool_calls, tokens=total,
                inputs=sum(c.get("prompt_tokens", 0) for c in usage), outputs=sum(c.get("completion_tokens", 0) for c in usage),
                measured=result.usage_complete and 0 < len(answers) == result.model_turns <= 60
                         and result.tool_calls <= 40 and total == result.usage.total_tokens,
                commands=sum(e.type == "tool_result" and e.payload.get("name") == "run_command" for e in events))


async def execute(item, folder, secret, fake=None):
    """对唯一 item 在 folder 用 secret 运行原生流程；fake 非空只允许离线自测目录，不接触真实模型。"""
    started = time.monotonic()
    key, arm = item["case"], item["arm"]
    simulation = fake is not None
    r.require(item in u.schedule() and folder.resolve() == folder and
              (folder.parent == u.HOME / "smoke" if simulation else folder == u.HOME/"trials"/item["run"]),
              "未登记的工作槽位")
    r.require(not any(folder.rglob("requests.jsonl")) and not (folder/"result.json").exists(), "拒绝重复请求")
    plan = r.read(tp.PLAN)
    u.check(key, plan)
    runs, directory, work = folder/"r", folder/"artifacts", u.HOME/"work"/uuid4().hex
    directory.mkdir(parents=True)
    (folder / "intake").mkdir()
    prompt, baseline = u.material(key)
    commit = a.initialize(work, baseline)
    r.put(directory / "baseline.json", baseline)
    cfg = tw.settings(p.config())
    env = tw.TicketEnvironment(directory / "commands", cfg, plan["image"])
    a.install(env, work)
    image = await env.control(["image", "inspect", "--format", "{{.Id}} {{.Os}}", plan["image"]])
    r.require(image["stdout"].strip() == plan["image"] + " linux", "评测镜像发生变化")
    intake = fake if simulation else Transport(folder / "intake", 1, work)
    transport = fake if simulation else Transport(folder, 60, work)
    issue, info = await a.make_issue(item, prompt, cfg, intake, secret)
    task, cfg = a.task_config(arm, work, issue, cfg)
    manifest = tw.RunManifest(run_id=UUID(item["run"]), task=task, config=cfg)
    if arm == "B" and not simulation:
        r.require(intake.codes == [200] and intake.account and receipt(folder/"intake", 1)["ok"],
                  "工单理解用量无法核验")
        info.update(intake_tokens=intake.account["usage"]["total_tokens"], intake_model=intake.account["model"],
                    intake_sha=r.digest(folder/"intake"/"requests.jsonl"))
    r.put(folder / "intake.json", info)
    r.require(not u.STOP.exists() or simulation, "安全暂停")
    executor = tw.RepositoryExecutor(env, work, runs, cfg)
    begin = time.monotonic()
    outcome = await tw.run_task(manifest, runs, secret, executor=executor, transport=transport,
                                project_manager=a.Baseline(item["run"], commit), local_progress_enabled=False)
    ended = time.monotonic()
    del secret
    result = outcome.result
    events = tw.RunStore.read(runs, item["run"]).events
    values = metrics(result, events)
    if not simulation:
        proof = receipt(folder, values["calls"])
        values.update(wire=proof["wire"], ledger_sha=proof["sha"], measured=values["measured"] and proof["ok"])
    r.put(folder / "execution.json", values)
    # 先封存原始交付，不允许公开示例或隐藏评分对模型工作树做任何改动。
    fp, grade = tw.submit(directory, env, result, work, baseline, plan, key)
    r.put(directory / "grade.json", grade)
    r.require(fp and not env.rejected and not env.failed, "候选冻结失败")
    scorable, correct, _ = tr.evaluate_grade(grade, plan, key, fp)
    candidate = json.loads(tr.check_files(directory, fp, tp.validate_plan(plan)[key]))["files"]
    delta = await a.differential(env, directory / "public", item, cfg, baseline, candidate)
    r.put(directory / "public.json", delta)
    changes = sorted(name for name in set(candidate) | set(baseline) if candidate.get(name) != baseline.get(name))
    clean = result.execution_status == "completed" and result.cleanup_status in ("complete", "not_needed")
    passed = clean and values["smoke"] == "passed" and (arm == "B" or delta["status"] == "passed")
    row = dict(**item, **info, **values, **fp, changed=changes, public=delta["status"], reason=grade["receipt"]["reason"],
               checks=grade["receipt"]["checks"], valid=scorable, correct=correct, delivered=clean and correct,
               gate=passed, supported=passed and correct, automatic=not info["manual"] and clean and correct,
               simulation=simulation, grade_sha=r.digest(directory/"grade.json"), public_sha=r.digest(directory/"public.json"),
               elapsed=ended-begin, preparation=begin-started, grading=time.monotonic()-ended)
    r.put(folder/"result.json", row)
    return row

