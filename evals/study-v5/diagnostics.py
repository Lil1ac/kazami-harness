"""从已公开的仓库试次提取定位、编辑、入口复现和终止证据。保持原始日志和正式留出边界。"""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
from analysis_report import load_phase
from receipts import events


def classify(data):
    """按独立复验返回的 data 区分观察协议、脚本异常和行为未触发；只返回固定代号。"""
    if not data:
        return "no_result"
    if data.get("status") == "passed":
        return "no_defect"
    if data.get("status") == "failed":
        return "defect"
    output = data.get("output", "")
    for name in ("ModuleNotFoundError", "ImportError", "SyntaxError", "NameError", "AssertionError",
                 "TypeError", "ValueError", "AttributeError", "KeyError", "IndexError"):
        if name + ":" in output or output.rstrip().endswith(name):
            return name
    reason = data.get("reason")
    return reason if reason in {"process_error", "observation_count", "observation_json",
                                "observation_exit", "observation_shape"} else "other"


def internal(folder, row):
    """从内部执行器的 folder 和原始行 row 返回工具序号、时间、入口分类和重复探索次数。"""
    entry = row.get("entry") or {}
    checked = entry.get("progress") or []
    source = next((v["tools"] for v in checked if v["state"] == "source"), None)
    # 以实际送评文件作为定位参照，不使用官方答案。临时复现脚本与备份不计入首次有效定位。
    paths = set(entry.get("files") or []) - set(entry.get("repro_paths") or []) - {"harness-repro.py"}
    paths = {p for p in paths if not p.endswith((".bak", ".backup", ".orig"))}
    result = dict(first_touch=None, first_touch_ms=None, first_source_write=None, first_source_ms=None,
                  source_detected_by=source, tools_left_at_source=40 - source if source is not None else None,
                  first_valid_reproduction_ms=None, first_verified_ms=None, registered=0, invalid=0,
                  drop_retrievals=0, repeated_commands=0, repeated_searches=0, observable_source=source is not None,
                  selected_files=len(paths), changed_after_verification=False, unmeasurable_reads=0)
    index = 0
    commands = {}
    seen = set()
    reasons = Counter()
    for event in events(folder / "r" / row["run_id"] / "events.jsonl"):
        p = event["payload"]
        if event["type"] == "tool_started":
            try:
                argv = json.loads(p["arguments_json"])
            except (KeyError, ValueError, TypeError):
                continue
            if isinstance(argv, dict):
                commands[p["call_id"]] = argv
        if event["type"] != "tool_result":
            continue
        reply = p["result"]
        if (reply.get("error") or {}).get("code") == "skipped_limit":
            continue
        index += 1
        name = p["name"]
        data = reply.get("data") or {}
        ms = event.get("elapsed_ms")
        args = commands.get(p["call_id"])
        if name in ("run_command", "search_files") and args:
            marker = name, r.sha(json.dumps(args, sort_keys=True).encode())
            if marker in seen:
                result["repeated_commands" if name == "run_command" else "repeated_searches"] += 1
            seen.add(marker)
        if name == "run_command" and (args or {}).get("argv", [])[:1] == ["harness-reproduce"]:
            result["registered"] += 1
            category = classify(data.get("baseline"))
            if reply["ok"] and category == "defect" and not data.get("next_action"):
                if result["first_valid_reproduction_ms"] is None:
                    result["first_valid_reproduction_ms"] = ms
            else:
                result["invalid"] += 1
                reasons["missing_entry" if category == "defect" else category] += 1
        if name == "run_command" and data.get("status") == "verified" and reply["ok"]:
            if result["first_verified_ms"] is None:
                result["first_verified_ms"] = ms
            if data.get("patch_sha256") and row.get("patch_sha256") != data["patch_sha256"]:
                result["changed_after_verification"] = True
        if not reply["ok"]:
            continue
        if name == "read_file" and (not data.get("sha256") or not data.get("path")
                                   or type(data.get("offset")) is not int or type(data.get("bytes_read")) is not int):
            result["unmeasurable_reads"] += 1
        if name == "read_context":
            result["drop_retrievals"] += 1
        if name == "read_file" and data.get("path") in paths and result["first_touch"] is None:
            result.update(first_touch=index, first_touch_ms=ms)
        if (name in ("write_file", "edit_file") and data.get("path") in paths
                and result["first_source_write"] is None):
            result.update(first_source_write=index, first_source_ms=ms)
    result["invalid_categories"] = " ".join(f"{k}={v}" for k, v in sorted(reasons.items()))
    result["observed_tools"] = index
    return result


def analyse(phase, *, published_only=False):
    """从已公开的仓库批次 phase 返回诊断表路径。published_only 允许仅导出已终结项，未启动项留在主表。"""
    _, _, rows = load_phase(phase)
    table = []
    for item in rows:
        if published_only and not item["started"]:
            continue
        r.require(item["started"] and phase != "tickets", "只接受已执行完毕的仓库批次")
        root = r.TRIALS / item["run"]
        receipt = r.read(root / "result.json")
        public = receipt["public"]
        folder = root / "r/.evaluations" / public["report"]
        r.require(r.digest(folder / "report.json") == receipt["stats"]["report_sha256"], "报告摘要变化")
        row, = r.read(folder / "report.json")["trials"]
        data = dict(run=item["run"], case=item["case"], arm=item["arm"], repeat=item["repeat"],
                    report=public["report"], stop=public["stop"], resolved=public["resolved"],
                    delivered=public["delivered"], verified=public["verified"], tools=public["tools"],
                    patch_bytes=row.get("patch_bytes"), input_peak_bytes=row.get("input_bytes_peak"),
                    requested_first_submit=None, native_actions=None, native_format_errors=None)
        if item["arm"] == "M":
            trajectory = folder / (item["run"] + ".trajectory.json")
            r.require(r.digest(trajectory) == row["trajectory_sha256"], "原生轨迹变化")
            messages = r.read(trajectory)["messages"]
            actions = [a for m in messages for a in (m.get("extra") or {}).get("actions", [])]
            data.update(native_actions=len(actions), native_format_errors=sum(
                (m.get("extra") or {}).get("interrupt_type") == "FormatError" for m in messages),
                requested_first_submit=next((i for i, a in enumerate(actions, 1)
                    if "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in a.get("command", "")), None))
        else:
            data.update(internal(root, row))
        table.append(data)
    r.require(bool(table), "没有已发布的诊断项")
    target = r.ROOT / "output/study-v5" / phase / "diagnostics.csv"
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in table for k in row)))
        writer.writeheader()
        writer.writerows(table)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=r.PHASES[:-1])
    parser.add_argument("--published-only", action="store_true", help="只诊断已发布的终结项，不影响主表分母")
    args = parser.parse_args()
    print(analyse(args.phase, published_only=args.published_only))
