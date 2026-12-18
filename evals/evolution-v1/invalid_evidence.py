"""只读复核 Django 留出题的官方漏标。证据不足时保留原题，不执行测试、不修改评分。"""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.models import Experiment, Suite, preset_groups
from agent_harness.evaluation.protocols import environment_contract

import prepare as prep
import roster as r


START = ": '>>>>> Start Test Output'"  # 仅解析官方脚本标出的测试区间，排除安装输出与历史差异。
END = ": '>>>>> End Test Output'"  # 区间必须唯一且完整。
NAME = r"test\w* \((?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*\)"  # Django unittest 的方法和完整测试类名。
# 旧版 Django 将迁移进度写往 stdout，首项测试写往 stderr，合流时可能位于同一行。
RESULT = re.compile(rf"^(?:  Applying [\w.]+\.\.\.)?({NAME}) \.\.\. (ok|ERROR|FAIL)$", re.M)
TRACE = re.compile(rf"^(ERROR|FAIL): ({NAME})$", re.M)  # 逐项错误详情，必须与执行行一一对应。
INFRA = re.compile(
    r"(?m)^(?:[\w.]+\.)?(?:ImportError|ModuleNotFoundError|FileNotFoundError|PermissionError|OSError|"
    r"IOError|MemoryError|TimeoutError|Connection\w*Error|OperationalError|SystemExit|KeyboardInterrupt)\b"
    r"|No space left on device|Cannot allocate memory|Connection refused|[Tt]imed out|Segmentation fault"
)  # 有明显环境或资源故障时，不根据断言以外的现象推定官方漏标。


def _source(plan: dict, key: str, report_id: str, folder: Path, report: dict) -> tuple[dict, dict, str]:
    """核对 plan 内 key 的原材料，以及 report_id 对应 folder 的 report 和协议，返回题目、预检行、官方脚本。"""
    suite_path = prep.material(plan, key)
    source = r.read(suite_path.with_name("record.json"))
    suite = Suite.model_validate(r.read(suite_path)).model_dump(mode="json")
    case, = suite["cases"]
    protocol = r.read(folder / "protocol.json")
    config = prep.config().freeze_models().model_dump(mode="json")
    experiment = Experiment(split="test", groups=preset_groups(["hybrid_budgeted"])).model_dump(mode="json")
    r.require(plan["catalog"][key]["split"] == case["split"] == "test" and case["backend"] == "swebench"
              and case["id"] == source["instance_id"] == suite["name"] == report["name"] == key
              and case["project"] == source["repo"] == plan["catalog"][key]["repo"] == r.PROJECT
              and case["prompt"] == source["problem_statement"] and case["source"] == "record.json"
              and suite["version"] == report["suite_version"] == r.SEED and suite["provenance"] == report["provenance"]
              and report["cases"] == [case] and protocol["suite"] == suite
              and protocol["frozen"] == [dict(case, record=source)]
              and fingerprint(protocol) == report["protocol_sha256"], "无效题报告与冻结题目不一致")
    r.require(protocol["experiment"] == report["experiment"] == experiment and protocol["config"] == config
              and environment_contract(source, config, sources=protocol["runtime_hashes"]) == environment_contract(source, config),
              "预检执行或评分环境已变化")
    row, = report["preflight"]
    total, = report["summary"]["groups"]
    slot, = report["schedule"]
    r.require(report["id"] == report_id and report["state"] == "stopped" and report["stop_reason"] == "invalid_case"
              and report["mode"] == "preflight" and report["model_source"] is None and report["trials"] == []
              and report["active_trial"] is None and not report.get("preflight_error")
              and not report.get("preflight_reuse") and not report.get("budget")
              and not report.get("external_model_requests") and not protocol.get("required_preflight")
              and all(total[k] == 0 for k in ("finished", "model_calls", "known_tokens", "summary_calls"))
              and report["schedule"] == protocol["schedule"] and slot["case_id"] == row["case_id"] == key
              and str(UUID(slot["run_id"])) == slot["run_id"] and not (r.RUNS / slot["run_id"]).exists()
              and row["baseline_valid"] is False, "仅接受本题无模型调用的独立 invalid_case 预检")
    probe = Path(row["workspace_probe"])
    r.require(row["workspace_verified"] is True and probe.parent.parent == r.HOME / "w"
              and re.fullmatch("check-[0-9a-f]{12}", probe.name), "缺少隔离工作区预检证据")
    env = report["environments"][key]
    materials = folder / "environments" / key
    spec = r.read(materials / "spec.json")
    script = spec["script"]
    r.require(protocol["repository_environments"] == report["environments"] == {key: env}
              and r.read(materials / "record.json") == source and env["base_commit"] == source["base_commit"]
              and env["repository"] == source["repo"] and env["kind"] == "docker" and env["network"] == "none"
              and env["image"] == spec["image"] == prep.tag(key) and re.fullmatch("sha256:[0-9a-f]{64}", env["image_id"])
              and env["grader"] == "swebench==4.1.0" and spec["version"] == "4.1.0"
              and sha256(script.encode()).hexdigest() == env["grader_sha256"]
              and source["test_patch"] and source["test_patch"] in script and source["patch"],
              "断网镜像、评分脚本或题目材料无效")
    return source, row, script


def _tracebacks(body: str, failed: dict, paths: set[str]) -> None:
    """核对 body 中 failed 各项是否确实在官方测试 paths 内失败，拒绝缺失详情和非业务异常。"""
    headers = list(TRACE.finditer(body))
    r.require(len(headers) == len(failed) and {m[2]: m[1] for m in headers} == failed
              and not INFRA.search(body), "测试失败详情不完整或存在基础设施错误")
    for i, header in enumerate(headers):
        # 每条 traceback 必须对应在测试补丁涉及的文件中实际执行的方法。未知异常由人工复核。
        stop = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        block = body[header.end():stop]
        method = header[2].split()[0]
        frames = re.findall(r'^  File "/testbed/(tests/[^"]+\.py)", line \d+, in (\w+)$', block, re.M)
        exceptions = re.findall(r"^(\w+Error)(?::.*)?$", block, re.M)
        allowed = {"AssertionError"} if header[1] == "FAIL" else {
            "LookupError", "KeyError", "IndexError", "AttributeError", "TypeError", "ValueError",
        }
        r.require("Traceback (most recent call last):" in block and exceptions and exceptions[-1] in allowed
                  and any(path in paths and name == method for path, name in frames),
                  "未定位到官方测试用例中的可核验失败")


def _results(log: str, script: str, paths: set[str], reference: bool) -> dict:
    """解析 log 中由 script 执行的完整测试，返回用例状态表。reference 为真要求参考版本全部通过。"""
    prefix, section = log.split("+ " + START + "\n")
    body, _ = section.split("+ " + END + "\n")
    command = script.split(START + "\n")[1].split("\n" + END)[0]
    r.require(paths and all(f"Applied patch {path} cleanly." in prefix for path in paths)
              and command.startswith("./tests/runtests.py ") and body.startswith("+ " + command + "\n"),
              "测试补丁未完整应用或测试命令不符")
    runs = re.findall(r"^Ran (\d+) tests? in [0-9.]+s$", body, re.M)
    rows = RESULT.findall(body)
    statuses = dict(rows)
    r.require(len(runs) == 1 and len(statuses) == len(rows) == int(runs[0]) > 0, "测试记录重复、不完整或格式不明")
    failed = {name: value for name, value in rows if value != "ok"}
    _tracebacks(body, failed, paths)
    counts = Counter(failed.values())
    parts = [f"{label}={counts[k]}" for k, label in (("FAIL", "failures"), ("ERROR", "errors")) if counts[k]]
    expected = "OK" if reference else "FAILED (" + ", ".join(parts) + ")"
    r.require(bool(failed) != reference and re.findall(r"^(?:OK|FAILED)\b.*$", body, re.M) == [expected],
              "原版失败或参考版本通过的运行结论不一致")
    return statuses


def _variant(directory: Path, source: dict, grade: dict, script: str, reference: bool) -> tuple[dict, dict]:
    """校验 directory 的原始 grade、source 与 script，按 reference 区分两版，返回测试状态与文件摘要。"""
    files = dict(log_sha256="test_output.txt", candidate_sha256="candidate.patch",
                 script_sha256="eval.sh", official_sha256="official.json")
    hashes = {field: r.digest(directory / name) for field, name in files.items()}
    official = r.read(directory / "official.json")
    log = (directory / "test_output.txt").read_bytes().decode("utf-8")
    patch = source["patch"] if reference else ""
    r.require(hashes["candidate_sha256"] == sha256(patch.encode()).hexdigest()
              and hashes["script_sha256"] == sha256(script.encode()).hexdigest()
              and grade["status"] == "passed" and grade["reason"] is None and grade["exit_code"] == 0
              and not grade.get("timed_out") and not grade.get("output_limit_exceeded")
              and grade["stderr"] == "" and log.endswith("\n") and grade["stdout"] == log[:-1][-8000:]
              and grade["official"] == official and official["resolved"] is True
              and official["patch_is_None"] is False and official["patch_exists"] is True
              and official["patch_successfully_applied"] is True, "评分原件、补丁、脚本或进程状态不符")
    paths = set(re.findall(r"^\+\+\+ b/(tests/[^ \n]+\.py)$", source["test_patch"], re.M))
    statuses = _results(log, script, paths, reference)
    listed = {k: json.loads(source[k]) for k in ("FAIL_TO_PASS", "PASS_TO_PASS")}
    expected = {k: dict(success=listed.get(k, []), failure=[])
                for k in ("FAIL_TO_PASS", "PASS_TO_PASS", "FAIL_TO_FAIL", "PASS_TO_FAIL")}
    r.require(listed["FAIL_TO_PASS"] and official["tests_status"] == expected
              and all(statuses.get(name) == "ok" for group in listed.values() for name in group),
              "计分用例回执与官方名单或原始日志不符")
    return statuses, hashes


def verify(plan: dict, key: str, report_id: str) -> dict:
    """只读验证 plan 中 key 的 report_id。返回可复算的文件和漏标用例摘要；缺件、歧义或环境问题均拒绝补位。"""
    try:
        folder = prep.report_folder(report_id)
        report = r.read(folder / "report.json")
        source, row, script = _source(plan, key, report_id, folder, report)
        checks = folder / "preflight" / key
        base, before = _variant(checks / "baseline", source, row["baseline"], script, False)
        fixed, after = _variant(checks / "reference", source, row["reference"], script, True)
        missing = {name for name, status in base.items() if status != "ok" and fixed.get(name) == "ok"}
        listed = set(json.loads(source["FAIL_TO_PASS"]) + json.loads(source["PASS_TO_PASS"]))
        r.require(base.keys() == fixed.keys() and missing and missing.isdisjoint(listed),
                  "未证实同一批检查存在未计分的失败转通过")
        catalog = plan["catalog"][key]
        return dict(report_id=report_id, report_sha256=r.digest(folder / "report.json"),
                    protocol_sha256=r.digest(folder / "protocol.json"),
                    record_sha256=catalog["record"], suite_sha256=catalog["suite"],
                    baseline=before, reference=after, tests=len(base),
                    unscored_sha256=sorted(sha256(name.encode()).hexdigest() for name in missing))
    except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("无效题证据不完整或非明确漏标，禁止补位") from exc
