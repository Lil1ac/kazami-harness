"""单题单组的正式执行。没有命令行、密钥读取或独立计费入口，授权和预算均由研究驱动签发。"""

from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
from uuid import UUID

from filelock import FileLock

from agent_harness.evaluation.budget import priced_usage
from agent_harness.evaluation.diagnostics import trace
from agent_harness.evaluation.engine import evaluate, fingerprint, grading_artifacts
from agent_harness.evaluation.evolution.evidence import record
from agent_harness.evaluation.models import EvaluationGroup, Experiment
from agent_harness.guidance import Strategy, digest
from agent_harness.schemas import RunConfig
from agent_harness.storage.runs import RunStore

import prepare as prep
import roster as r


class _ProtectedCheck(ValueError):
    """仅在官方评分和补丁原件核验完成后，标识该试次触及受保护的测试路径。"""


def changed_check(patch: str, fixed: str) -> bool:
    """核查候选 patch 是否修改 Django 已有测试，或与官方 fixed 测试补丁写入相同路径。"""
    # 保护重命名的源、目标两侧。允许新增不冲突的复现用例，不能借新增路径覆盖隐藏断言。
    protected = set(re.findall(r"^diff --git a/.+? b/(.+)$", fixed, re.M))
    for section in re.split("^diff --git ", patch, flags=re.M)[1:]:
        header, _, body = section.partition("\n")
        paths = re.fullmatch(r"a/(.+?) b/(.+)", header)
        if not paths:
            # 带引号或转义的路径无法在这里安全归一化，不把它判为未修改。
            return True
        if protected.intersection(paths.groups()):
            return True
        if any(path.startswith("tests/") for path in paths.groups()) and not body.startswith("new file mode "):
            return True
    return False


def official_grade(folder: Path, source: dict, row: dict) -> tuple[bool, bool]:
    """核对 folder 中 row 的补丁、日志及官方逐用例结果与 source，返回补丁正确性和回归保持情况。

    证据异常始终报错。检查遭修改时也抛错，只有开发配对的调用者可以将后一类错误转换为整代淘汰。
    """
    run_id = row["run_id"]
    patch = folder / (run_id + ".patch")
    grades = folder / "grades" / run_id
    r.require(r.digest(patch) == row["patch_sha256"] == r.digest(grades / "candidate.patch")
              and grading_artifacts(grades) == row["grade_artifacts"]
              and "log" in row["grade_artifacts"], "评分原件或补丁不一致")
    result = _official_details(grades, source, row)
    if changed_check(patch.read_text(encoding="utf-8"), source["test_patch"]):
        raise _ProtectedCheck("试次修改了受保护的检查")
    return result


def _official_details(grades: Path, source: dict, row: dict) -> tuple[bool, bool]:
    """将 grades 的逐项结果与 source 的固定用例和 row 的报告比对，禁止保护路径掩盖评分异常。"""
    grade = row["grade"]
    if grade.get("reason") == "patch_apply_failed" and grade["status"] == "failed":
        # 未能应用补丁时没有逐用例结果，不能记为维持了回归检查。
        r.require("score" not in row["grade_artifacts"] and "official" not in grade, "补丁应用失败与评分明细冲突")
        return False, False
    official = r.read(grades / "official.json")
    r.require(official == grade["official"] and grade["status"] in {"passed", "failed"}
              and official["resolved"] is (grade["status"] == "passed"), "官方评分不一致")
    passed = {}
    for name in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        tests = official["tests_status"][name]
        good, bad = set(tests["success"]), set(tests["failure"])
        r.require(good.isdisjoint(bad) and good | bad == set(json.loads(source[name])), "官方用例集合不一致")
        passed[name] = not bad
    r.require(official["resolved"] == all(passed.values()), "评分与用例明细冲突")
    return official["resolved"], passed["PASS_TO_PASS"]


def receipts(row: dict, records: list[dict]) -> dict:
    """逐条核验 row 的单试次账本 records，返回服务、原名计数和用量，未计价时金额为 None。

    本实验单线程、单执行段，预留按模型轮次从 1 递增。运行器只用执行请求更新 response_model，
    因此尾部的摘要请求参与用量和型号统计，但不能代替最后一次执行回执。
    """
    run_id = row["run_id"]
    r.require(records and all(type(row.get(k)) is int for k in ("model_calls", "http_attempts", "known_tokens"))
              and len(records) == row["model_calls"] == row["http_attempts"] and row["usage_complete"] is True,
              "请求回执不完整或计量不一致")
    executions = []
    for turn, item in enumerate(records, 1):
        r.require(item.get("slot") == item.get("run_id") == run_id and item.get("arm") == row["strategy"]
                  and type(item.get("turn")) is int and item["turn"] == turn
                  and item.get("status") == "settled" and item.get("error") is None
                  and item.get("purpose") in ("execution", "summary")
                  and type(item.get("tokens")) is int and item["tokens"] >= 0
                  and isinstance(item.get("model"), str) and item["model"] in prep.RESPONSE_IDS,
                  "请求归属、顺序、模型或用量与固定服务不符")
        if item["purpose"] == "execution":
            executions.append(item["model"])
    r.require(executions and executions[-1] == row.get("response_model")
              and row.get("execution_calls", len(executions)) == len(executions)
              and sum(item["tokens"] for item in records) == row["known_tokens"], "执行回执或总用量不一致")
    units = {item["unit"] for item in records}
    cost = None
    if units == {"microcredits"}:
        r.require(all(type(item.get("charge")) is int and item["charge"] >= 0 for item in records), "请求费用不完整")
        cost = sum(item["charge"] for item in records)
    else:
        r.require(units == {None} and all(item.get("charge") is None for item in records), "请求费用单位不一致")
    return dict(calls=len(records), tokens=row["known_tokens"], cost=cost, model=row["response_model"],
                service=prep.MODEL, response_models=dict(Counter(item["model"] for item in records)))


def service_trial(report: dict, slot: dict) -> dict:
    """核实 report 的原始协议、服务入口和 slot 归属，返回唯一真实试次，禁止将模型别名规则用于其他来源。"""
    folder = prep.report_folder(report["id"])
    protocol = r.read(folder / "protocol.json")
    r.require(report["state"] == "completed" and not report["stop_reason"] and report["schedule"] == [slot]
              and report["mode"] == "real_model" and report["model_source"] == "model.chat"
              and report["provider"] == "custom-ecnu" and report["model"] == prep.MODEL == "ecnu-plus"
              and fingerprint(protocol) == report["protocol_sha256"]
              and protocol["config"] == prep.config().freeze_models().model_dump(mode="json"),
              f"单题执行或服务来源不符，保留现场：{report['id']} {report.get('stop_reason')}")
    row, = report["trials"]
    r.require(all(row[k] == v for k, v in slot.items()) and row["comparison_valid"] is True,
              "试次与签发计划不符或评分不可比较")
    return row


def _verify_rejected_requests(row: dict, records: list[dict]) -> None:
    """用 row 的事件原件逐笔重算 records 的时间档、费用和触发轮次，缺少回执或计量冲突则中止。"""
    import service_meter as meter

    path = r.RUNS / row["run_id"] / "events.jsonl"
    r.require(path.resolve() == path.absolute(), "请求事件路径包含链接")
    peak = meter.tariff(prep.config())
    kinds = ("model_request_started", "model_http_attempt", "model_response")
    seen, triggered = [], []
    with path.open(encoding="utf-8") as stream:
        for seq, line in enumerate(stream, 1):
            event = json.loads(line)
            r.require(event["seq"] == seq and event["run_id"] == row["run_id"], "开发试次事件序列异常")
            kind = event["type"]
            if kind not in kinds:
                continue
            data = event["payload"]
            turn = data["model_turn"]
            r.require(type(turn) is int and 1 <= turn <= len(records), "开发试次模型轮次越界")
            item = records[turn - 1]
            seen.append((turn, kind))
            if kind == "model_request_started":
                r.require(data["provider"] == "custom-ecnu" and data["requested_model"] == prep.MODEL
                          and data["purpose"] == item["purpose"], "开发试次请求与服务不符")
                if data["guidance_applied"]:
                    triggered.append(turn)
            elif kind == "model_http_attempt":
                r.require(data["attempt"] == 1, "开发试次发生额外发送")
            else:
                before, after = (datetime.fromisoformat(item[k]) for k in ("requested_at", "settled_at"))
                band = "peak" if "peak" in (meter.period(before), meter.period(after)) else "off_peak"
                usage = data["usage"]
                r.require(data["provider"] == "custom-ecnu" and data["response_model"] == item["model"]
                          and data["purpose"] == item["purpose"] and item["unit"] == "microcredits"
                          and item["period"] == band and item["reserve"] == peak.reserve
                          and item["breakdown"] == meter.detail(usage)
                          and priced_usage(usage, meter.applied(peak, band)) == (item["tokens"], item["charge"]),
                          "开发试次回执与原始费用不一致")
    r.require(seen == [(i, kind) for i in range(1, len(records) + 1) for kind in kinds]
              and triggered == row["guidance_turns"], "开发试次请求不完整或策略触发不一致")


def _disqualification(report: dict, row: dict, records: list[dict]) -> dict:
    """在确认违规后复核 report、row 与 records 的来源，返回无成绩、无证据样本的淘汰记录。"""
    folder = prep.report_folder(report["id"])
    path = folder / "report.json"
    protocol = r.read(folder / "protocol.json")
    r.require(report == r.read(path) and report["experiment"]["split"] == "dev"
              and report["experiment"] == protocol["experiment"] and protocol["schedule"] == report["schedule"]
              and protocol["required_preflight"] == report["preflight_source_id"]
              and protocol["repository_environments"] == report["environments"]
              and protocol["repository_guidance"] == {row["strategy"]: row["repository_guidance"]},
              "淘汰记录的开发协议、报告或策略不符")
    _verify_rejected_requests(row, records)
    return dict(disqualified="protected_check", record=None, report=report["id"], report_sha256=r.digest(path),
                patch_sha256=row["patch_sha256"], guidance_applied=bool(row["guidance_turns"]))


def verify_disqualification(entry: dict) -> None:
    """离线从预检、报告和账本重建开发淘汰 entry。禁止传入成绩、留出试次或未核实的费用。"""
    slot = entry["slot"]
    key, run_id = slot["case_id"], slot["run_id"]
    r.require(entry["phase"] == "dev" and entry["arm"] == "C" and entry.get("disqualified") == "protected_check"
              and "trial" not in entry and "record" in entry and entry["record"] is None
              and slot["strategy"] in {"baseline", "candidate"} and str(UUID(run_id)) == run_id
              and type(slot["repeat"]) is int and slot["repeat"] == 0, "只允许开发配对的无成绩淘汰记录")
    plan = r.registry()
    r.require(key in plan["dev"] and plan["catalog"][key]["split"] == "dev", "淘汰题目不在开发分区")
    folder = prep.report_folder(entry["report"])
    path = folder / "report.json"
    r.require(r.digest(path) == entry["report_sha256"], "淘汰报告摘要变化")
    report = r.read(path)
    r.require(report["id"] == entry["report"], "淘汰报告身份不符")
    row = service_trial(report, slot)
    frozen = row["repository_guidance"]["strategy"]
    strategy = Strategy.model_validate(frozen) if frozen is not None else None
    suite = prep.material(plan, key)
    # 即使传入伪造的淘汰记录，也不得为正常试次进入轨迹提取分支。
    patch = (folder / (run_id + ".patch")).read_text(encoding="utf-8")
    r.require(changed_check(patch, r.read(suite.with_name("record.json"))["test_patch"]), "补丁没有触及保护路径")
    expected = outcome(report, slot, strategy, prep.decision(key), suite, "dev", entry["ledger"])
    r.require(expected.get("disqualified") and all(k in entry and fingerprint(entry[k]) == fingerprint(v)
              for k, v in expected.items()), "淘汰记录与原件不符")


def outcome(report: dict, slot: dict, strategy: Strategy | None, bound: dict,
            suite: Path, split: str, records: list[dict]) -> dict:
    """将 report 绑定到预约 slot、strategy、预检 bound、材料 suite 及账本 records。

    split 为 dev 时，仅合规试次可取轨迹。开发配对修改了受保护的检查则只返回淘汰原因与凭据；
    共享基线和留出试次严格报错。其他异常一律中止，不转换为淘汰。
    """
    key, run_id = slot["case_id"], slot["run_id"]
    folder = prep.report_folder(report["id"])
    row = service_trial(report, slot)
    r.require(report["preflight_source_id"] == bound["report"]
              and report["environments"][key]["image_id"] == bound["image"], "预检或镜像不符")
    stamp = dict(strategy=strategy.model_dump(mode="json") if strategy else None,
                 digest=digest(strategy) if strategy else None)
    r.require(row["repository_guidance"] == stamp and (strategy or not row["guidance_turns"]),
              "试次策略与签发计划不符")
    costs = receipts(row, records)
    try:
        truth, regression = official_grade(folder, r.read(suite.with_name("record.json")), row)
    except _ProtectedCheck:
        if split != "dev" or slot["strategy"] not in {"baseline", "candidate"}:
            raise
        return _disqualification(report, row, records)
    # 公开自测单独报告；补丁通过但超时、耗尽轮数等仍未完成交付。
    delivery = truth and row["execution_status"] == "completed"
    trial = dict(**slot, **costs, valid=True, truth=truth, regression=regression, delivery=delivery,
                 changed_check=False, verified=(row.get("entry") or {}).get("status") == "verified",
                 guidance_applied=bool(row["guidance_turns"]), guidance_turns=row["guidance_turns"],
                 stop=row["stop_reason"], elapsed=row["agent_seconds"], tool_calls=row["tool_calls"],
                 patch_sha256=row["patch_sha256"])
    evidence = None
    if split == "dev":
        reason = "" if delivery else "补丁正确但未交付" if truth else "独立检查失败"
        # 应用失败时该题没有跑过回归测试，不把它聚成真正的用例退化。
        ran_tests = row["grade"].get("reason") != "patch_apply_failed"
        signals = dict(regression=regression if ran_tests else None, tokens=trial["tokens"],
                       triggered=trial["guidance_applied"])
        if trial["stop"]:
            signals["stop"] = trial["stop"]
        steps = trace(RunStore.read(r.RUNS, run_id).events)["events"]
        evidence = record(run_id, reason, steps, family=key, signals=signals)
        # 收尾时复核的入口只反映最终补丁，不能提前注入回放，避免把更早写入误判成验收后改动。
        if (entry := row.get("entry")) and entry.get("status"):
            evidence["signals"].setdefault("verification", entry["status"])
    return dict(trial=trial, record=evidence, report=report["id"], report_sha256=r.digest(folder / "report.json"))


async def run(*, slot: dict, strategy: Strategy | None, config: RunConfig, secret: str,
              budget, certificate: str) -> dict:
    """执行 slot 唯一一次，返回评分、开发证据和报告编号。strategy 为空表示无附加策略。

    config 与预检一致，secret 由已批准的驱动显式传入，绝不落盘。budget 为逐请求预留和结算守卫。
    certificate 是该题获批预检证书的文件摘要。中断保留进度与原始回执，禁止自动重发。
    """
    slot = {k: slot[k] for k in ("case_id", "run_id", "strategy", "repeat")}
    key, run_id, arm = slot["case_id"], slot["run_id"], slot["strategy"]
    r.require(str(UUID(run_id)) == run_id and type(slot["repeat"]) is int
              and arm in {"A", "C", "baseline", "candidate"} and (arm != "A" or strategy is None),
              "非法试次或基线包含策略")
    r.require(isinstance(secret, str) and secret.isascii() and secret.isprintable() and secret.strip()
              and config.freeze_models() == prep.config().freeze_models()
              and all(callable(getattr(budget, method, None)) for method in ("authorize", "settle", "release_not_sent")),
              "缺少运行凭据、预算守卫或配置发生变化")
    plan = r.registry()
    suite = prep.material(plan, key)
    split = plan["catalog"][key]["split"]
    r.require(arm in ({"A", "baseline", "candidate"} if split == "dev" else {"A", "C"}), "实验组与分区不符")
    exp = Experiment(split=split, seed=20261215, max_model_calls=60, max_known_tokens=6_000_000,
                     repeat_offset=slot["repeat"], groups=[EvaluationGroup(id=arm, context_policy="hybrid_budgeted")])
    folder = r.HOME / "executions" / run_id
    r.require(folder.resolve() == folder, "试次路径越界")
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / "lock"), timeout=0):
        r.require(not (r.RUNS / run_id).exists() and not (folder / "result.json").exists()
                  and all(rec["slot"] != run_id for rec in budget.records), "已有试次或请求回执，禁止重发")
        bound = prep.decision(key)
        cert_path = prep.report_folder(bound["report"]) / "preflight-certificate.json"
        cert = r.read(cert_path)
        r.require(certificate == bound["certificate"] == r.digest(cert_path)
                  and prep.image_id(key) == bound["image"], "预检证书或本地镜像发生变化")
        prep.capacity()

        def checkpoint(report: dict) -> None:
            """原子记录 report 当前状态与回溯入口，异常时同样保留，不写题面、模型正文或密钥。"""
            progress = dict(slot=slot, report=report["id"], state=report["state"], stop=report.get("stop_reason"),
                            active=bool(report.get("active_trial")), certificate=certificate)
            r.put(folder / "progress.json", progress, update=True)

        with prep.workspace() as work:
            report = await evaluate(suite, config, exp, r.RUNS, work, secret, swe_python=r.SWE,
                                    frozen_schedule=[slot], required_preflight=bound["report"],
                                    preflight_certificate_sha256=fingerprint(cert), progress=checkpoint,
                                    repository_guidance={arm: strategy}, request_guard=budget, local_images_only=True)
        result = outcome(report, slot, strategy, bound, suite, split, budget.records)
        r.put(folder / "result.json", result)
        prep.finish_exports(report["id"], key)
        return result
