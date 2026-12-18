"""离线核验私有原件并发布白名单字段。只从本轮运行根生成前端和本地报告。"""

from datetime import datetime, timezone
from collections import Counter
import hashlib
import json
from pathlib import Path
from uuid import UUID
from runpy import run_path

from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.preflight import make_certificate
from agent_harness.evaluation.versions import PUBLIC, ROOT, export_report, read_report, validate_plan

DATA = ROOT / ".runtime/v4"  # 原始证书、检查结果和模型替身回执均保留在本机。
OUTPUT = ROOT / "output/versions-20261211"  # 只保存可分享报告。


def digest(path):
    """返回本机文件 path 的 SHA-256 字节摘要，不读取凭据。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def failure_detail(folder, original):
    """用批次目录 folder 和冻结题目 original 复核失败回执，仅返回可公开的计数或停止原因说明。"""
    key = original["instance_id"]
    protocol = json.loads((folder / "protocol.json").read_bytes())
    report = json.loads((folder / "report.json").read_bytes())
    if report["id"] != folder.name or protocol["frozen"][0]["record"] != original:
        raise ValueError("失败回执与题单不符")
    result = next((r for r in report["preflight"] if r["case_id"] == key), None)
    if result is None:
        return "容器准备或评分环境检查中止"
    observations = []
    for variant, label in (("baseline", "空补丁"), ("reference", "参考补丁")):
        score = result[variant]
        if score.get("official"):
            path = folder / "preflight" / key / variant / "official.json"
            official = json.loads(path.read_bytes())
            if official != score["official"]:
                raise ValueError("官方逐项评分与回执不符")
            tests = official["tests_status"]
            target = len(tests["FAIL_TO_PASS"]["success"])
            regression = len(tests["PASS_TO_PASS"]["success"])
            observations.append(f"{label}通过 {target} 项目标、{regression} 项回归")
        elif score.get("timed_out"):
            observations.append(f"{label}评分超时")
        elif score.get("reason") == "patch_apply_failed":
            observations.append(f"{label}无法应用")
        else:
            observations.append(f"{label}缺少完整评分")
    return "。".join(observations)


def publish():
    """复核材料、评分器与证书的一致性，返回本次发布的报告。文件缺失不补造结果。"""
    protocol = PUBLIC / "protocol.json"
    plan = json.loads(protocol.read_bytes())
    validate_plan(plan)
    script = run_path(str(PUBLIC / "probe.py"))
    read_junit = run_path(str(PUBLIC / "reliability.py"))["read_junit"]
    probe = json.loads((DATA / "probe.json").read_bytes())
    if (probe["archives"] != plan["archives"] or sorted(r["arm"] for r in probe["facts"]) != list("ABC")
            or any(r["status"] != "completed" or r["external_requests"] for r in probe["facts"])):
        raise ValueError("未取得三组同任务离线回执")
    for row in probe["facts"]:
        folder = DATA / "probe" / probe["run"] / ("run-" + row["arm"])
        log = (folder / "task/app.log").read_text(encoding="utf8")
        count = sum(line.startswith("ERROR") for line in log.splitlines())
        if (json.loads((folder / "receipt.json").read_bytes()) != row or log != script["SOURCE"]
                or (folder / "task/count.txt").read_text(encoding="utf8").strip() != str(count)):
            raise ValueError("回放回执或产物与原件不符")
    for arm, sha in plan["archives"].items():
        if digest(DATA / f"{arm}.zip") != sha:
            raise ValueError("被测源码归档已改变")
    reliability = json.loads((DATA / "reliability.json").read_bytes())
    statuses = DATA / "containers.json"
    states = json.loads(statuses.read_bytes()) if statuses.exists() else {}
    specs = json.loads((DATA / "specs.json").read_bytes())
    cases = {}
    for row in plan["cases"]:
        key = row["instance_id"]
        info = states.get(key, {})
        item = {k: info[k] for k in ("status", "report", "reason") if k in info}
        item.setdefault("status", "pending")
        item.update({k: specs[key][k] for k in ("script", "targets", "regressions")})
        case = DATA / "cases" / key
        if any(digest(case / f"{name}.json") != row[name + "_sha256"] for name in ("record", "suite")):
            raise ValueError("题目材料不符")
        spec = json.loads((case / "spec.json").read_bytes())
        original = json.loads((case / "record.json").read_bytes())
        if (plan["grader"] != "swebench==" + spec["version"] or spec["image"] != specs[key]["image"]
                or hashlib.sha256(spec["script"].encode()).hexdigest() != item["script"]
                or len(json.loads(original["FAIL_TO_PASS"])) != item["targets"]
                or len(json.loads(original["PASS_TO_PASS"])) != item["regressions"]):
            raise ValueError(f"{key} 的官方评分规格与原件不符")
        if item["status"] == "passed":
            folder = DATA / "runs/.evaluations" / str(UUID(item["report"]))
            path = folder / "preflight-certificate.json"
            cert = make_certificate(folder)
            env = cert["environments"][key]
            record = json.loads((folder / "protocol.json").read_bytes())["frozen"][0]["record"]
            if (cert != json.loads(path.read_bytes()) or env["grader_sha256"] != item["script"]
                    or env["image"] != spec["image"] or env["image_id"] != info["image_id"] or record != original):
                raise ValueError(f"{key} 的预检证书与题目不符")
            item.update(certificate=digest(path), image_id=env["image_id"])
        elif item["status"] == "failed" and item.get("report"):
            folder = DATA / "runs/.evaluations" / str(UUID(item["report"]))
            item["detail"] = failure_detail(folder, original)
        cases[key] = item
    # 相同断言在不同等待窗口下的结果并列记录，不从多轮中择优拼接。
    history = []
    for path in sorted((DATA / "checks").glob("*/results.json"), key=lambda p: p.stat().st_mtime):
        result = json.loads(path.read_bytes())
        if result["run"] != path.parent.name or result["cases"] != read_junit(path.with_name("junit.xml")):
            raise ValueError("可靠性回执与原始 JUnit 文件不符")
        history.append(dict(
            run=result["run"], counts=dict(Counter(r["status"] for r in result["cases"])),
            http_wait_seconds=result.get("http_wait_seconds", 2),
            job_wait_seconds=result.get("job_wait_seconds", 12),
            project_wait_seconds=result.get("job_wait_seconds", 10),
            failed=[r["name"] for r in result["cases"] if r["status"] != "passed"],
            junit=digest(path.with_name("junit.xml"))))
    if not history or result != reliability:
        raise ValueError("当前可靠性结果与归档次序不符")
    atomic_json(PUBLIC / "offline.json", dict(
        digest=digest(protocol), updated=datetime.now(timezone.utc).isoformat(), cases=cases,
        history=history,
        checks=[{k: r[k] for k in ("category", "name", "status", "seconds", "source")}
                for r in reliability["cases"]],
        probes=[{k: r[k] for k in ("arm", "tools", "scripted_turns")} for r in probe["facts"]]))
    report = read_report()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for fmt in ("md", "json", "csv"):
        (OUTPUT / f"report.{fmt}").write_text(export_report(report, fmt), encoding="utf8", newline="")
    return report


if __name__ == "__main__":
    print(export_report(publish(), "md").splitlines()[5])
