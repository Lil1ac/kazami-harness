"""在原 36 个冻结检查点比较 ECNU 的 off、hybrid、scoped，独立评分并逐请求记账。"""

import argparse
import asyncio
from collections import Counter
from itertools import permutations
import json
import os
from pathlib import Path
import random
import shutil
import ssl
import sys
import tomllib
from uuid import uuid4

import httpx
from filelock import FileLock

from agent_harness.config import prepare_task
from agent_harness.context.scopes import SCOPE_TOOLS
from agent_harness.evaluation.budget import BatchBudget, validate_billing_config
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.models import Experiment
from agent_harness.model_selection import CustomProvider, valid_model_key
from agent_harness.runtime.runner import run_task
from agent_harness.schemas import ContextPolicy, RunManifest
from agent_harness.storage.runs import RunStore
from agent_harness.tools.registry import ToolExecutor


ROOT = Path(__file__).resolve().parents[2]  # 仓库根，历史证据只读。
LEGACY = ROOT / "evals/context-expanded-20261117"
sys.path.insert(0, str(LEGACY))
import run as old
from continue_batch import BASE_TOOLS, OfflineFinish, configuration, history_parent, unified_patch
from replay import _input_content

BASE = ROOT / "output/context-expanded-20261117/batches/20261117-200648-905089"  # 上次完整批次。
OUT = ROOT / "output/context-scoped-ecnu-20261206/batch-02"  # Max 单独建账，全程沿用该目录。
ARMS = ("off", "hybrid", "scoped")  # 按意向处理，模型未开 scope 的 C 组仍保留。
LABEL = dict(zip(ARMS, "ABC", strict=True))  # 工作区路径等长。
PROVIDER = "custom-ecnu"
MODEL = "ecnu-max"  # 新批准的三组唯一模型。
CREDIT_LIMIT = 10_000  # 用户明确批准的峰时估算上限，禁止购买配额。


def available_microcredits() -> int:
    """从总额度扣除前一模型已用和未核销的完整预留；返回本批次可准入的百万分之一 credits。"""
    receipt = old.read_json(OUT.parent / "prior-cost-only.json")
    assert receipt["model"] == "ecnu-plus" and receipt["overall_limit_microcredits"] == CREDIT_LIMIT * 10**6
    assert receipt["known_microcredits"] == sum(r["known_microcredits"] for r in receipt["requests"])
    assert receipt["reserved_microcredits"] == sum(r["reserve_microcredits"] for r in receipt["requests"])
    return CREDIT_LIMIT * 10**6 - receipt["known_microcredits"] - receipt["reserved_microcredits"]


class TrialTools(ToolExecutor):
    """沿用历史评测的文件工具白名单，压缩工具由产品注册表按当前策略开放。"""

    def _enabled_names(self) -> list[str]:
        """返回本轮可用工具；仅为旧评测显式补上目录读取，禁止命令及评分器访问。"""
        if self.handoff:
            return []
        allowed = set(BASE_TOOLS) | {"read_context", *SCOPE_TOOLS}
        names = set(super()._enabled_names())
        return [name for name in (*BASE_TOOLS, "read_context", *SCOPE_TOOLS)
                if name in allowed and (name in names or name == "list_files")]


def config_for(case: dict, arm: str):
    """以旧题配置生成 arm 对应的当前 ECNU 配置；同组外的模型、提示、时间和工具预算一致。"""
    policy = ContextPolicy.model_validate(old.read_json(BASE / "protocol.json")["policy"])
    config = configuration(case, policy, "A" if arm == "off" else "B")
    preset = tomllib.loads((ROOT / "src/agent_harness/ecnu.toml").read_text(encoding="utf-8"))
    provider = CustomProvider.model_validate(preset["custom_providers"][PROVIDER])
    config = config.model_copy(update={"provider": PROVIDER, "requested_model": MODEL,
        "custom_providers": {PROVIDER: provider}, "context": config.context.model_copy(update={"compression": arm})})
    validate_billing_config(config, credits=True)
    return config.freeze_models()


def make_protocol() -> dict:
    """校验历史源码、盲评分器和检查点哈希，写入新协议时冻结运行源码与分层交错的试次顺序。"""
    protocol = old.read_json(BASE / "protocol.json")
    checks = old.read_json(BASE / "preflight.json")
    sources = old.read_json(BASE / "sources.json")
    assert old.digest((BASE / "protocol.json").read_bytes()) == checks["protocol_sha256"]
    assert old.digest((BASE / "sources.json").read_bytes()) == protocol["source_protocol_sha256"]
    assert old.inventory(BASE / "grader") == protocol["grader_files"]
    assert old.inventory(BASE / "scorer-deps") == sources["scorer_dependencies"]
    for name, source in sources["repositories"].items():
        assert old.inventory(BASE / "bases" / name) == source["files"], name
    ids = {c["id"] for c in protocol["cases"]}
    assert len(ids) == 36 and ids == {row["id"] for row in checks["grades"]}
    assert all(r["baseline"]["status"] == "failed" and r["reference"]["status"] == "passed" for r in checks["grades"])
    rng = random.Random(20261206)
    bands = ("low", "near", "over")
    groups = {}
    for case_id in sorted(ids):
        c = old.read_json(BASE / "checkpoints" / (case_id + ".json"))
        assert c["checkpoint_sha256"] == checks["checkpoint_sha256"][case_id] == old.digest(_input_content(c["messages"], c["tools"]))
        groups.setdefault((c["category"], c["band"]), []).append(case_id)
    projects = sorted(sources["repositories"])
    assert len(groups) == 18 and all(len(values) == 2 for values in groups.values())
    for values in groups.values():
        rng.shuffle(values)
    orders = list(permutations(ARMS))
    schedule = []
    for cycle in range(6):
        for number, project in enumerate(projects):
            band = bands[(cycle + number) % 3]
            case_id = groups[project, band][cycle // 3]
            for arm in orders[(cycle + number) % 6]:
                schedule.append([case_id, arm])
    assert len(set(map(tuple, schedule))) == len(schedule) == 108
    tracked = list((ROOT / "src/agent_harness").rglob("*.py")) + list(LEGACY.glob("*.py"))
    tracked += list((ROOT / "evals/context-checkpoint-20261117").glob("*.py"))
    tracked += [Path(__file__), Path(__file__).with_name("resume.py"), Path(__file__).with_name("connectivity.py"),
                Path(__file__).with_name("grading.py"), ROOT / "src/agent_harness/ecnu.toml"]
    return {"model": MODEL, "cap_credits": CREDIT_LIMIT, "available_microcredits": available_microcredits(),
            "prior_cost_sha256": old.digest((OUT.parent / "prior-cost-only.json").read_bytes()), "old_protocol": checks["protocol_sha256"],
            "grader_image": old.SCORER_IMAGE, "checkpoints": checks["checkpoint_sha256"], "order": schedule,
            "source_sha256": {p.relative_to(ROOT).as_posix(): old.digest(p.read_bytes()) for p in sorted(tracked)},
            "scores": ["complete_delivery", "patch_passed", "input_limit", "execution_input_bytes", "tokens", "credits",
                       "scope_adoption", "verified_fold", "deduplication", "archive_read", "summary_calls"]}


async def trial(case: dict, arm: str, phase: str, run_id, key: str = "", guard=None) -> dict:
    """从相同历史执行单题指定组；preflight 用本地固定响应，live 使用受预算约束的 ECNU 官方请求。"""
    path = OUT / phase / case["id"] / LABEL[arm]
    runs = OUT / phase / "runs"
    base = BASE / "bases" / case["category"]
    workspace = path / "work"
    shutil.copytree(base, workspace)
    config = config_for(case, arm)
    parent, source = history_parent(case, config, workspace, runs)
    task = prepare_task(case["messages"][-1]["content"], workspace, python_executable=sys.executable)
    manifest = RunManifest(run_id=run_id, session_id=parent.session_id, parent_run_id=parent.run_id,
                           turn_index=2, task=task, config=config, history_source=source)
    executor = TrialTools(workspace, runs, config)
    expected = set(BASE_TOOLS) | ({"read_context"} if arm != "off" else set()) | (set(SCOPE_TOOLS) if arm == "scoped" else set())
    assert {t["function"]["name"] for t in executor.definitions} == expected
    live = phase == "live"
    transport = httpx.AsyncHTTPTransport(verify=ssl.create_default_context(), trust_env=False, retries=0) if live else None
    result = (await run_task(manifest, runs, key if live else "offline-placeholder", executor=executor, model_request_guard=guard,
                         model_client=None if live else OfflineFinish(), transport=transport)).result
    events = RunStore.read(runs, str(run_id)).events
    start = next(e.payload for e in events if e.type == "run_started")
    assert start["messages"][start["conversation_start"]:] == case["messages"][1:]
    checks = [e.payload for e in events if e.type == "context_checked" and e.payload.get("purpose") == "execution"]
    actions = Counter(e.payload["kind"] for e in events if e.type == "context_action")
    responses = Counter(e.payload.get("response_model") for e in events if e.type == "model_response")
    names = Counter(e.payload.get("name") for e in events if e.type == "tool_started")
    data = {"case": case["id"], "band": case["band"], "repository": case["category"], "arm": arm, "run_id": str(run_id),
        "state": result.execution_status, "stop": result.stop_reason, "turns": result.model_turns, "http": result.http_attempts,
        "tool_calls": result.tool_calls, "cleanup": result.cleanup_status, "tools": dict(names), "actions": dict(actions),
        "response_models": dict(responses), "summary_calls": sum(e.type == "context_compaction_started" for e in events),
        "checks": [{"bytes": c["input_bytes"], "allowed": c["allowed"]} for c in checks],
        "usage": result.usage.model_dump(), "usage_complete": result.usage_complete}
    if live:
        changed = await asyncio.to_thread(unified_patch, base, workspace, path / "candidate.patch")
        score = await asyncio.to_thread(old.grade, case, workspace, path, BASE)
        passed = score["status"] == "passed"
        data.update(grade=score["status"], patch_passed=passed, changed=changed, cost=guard.run_cost(str(run_id)),
                    delivered=bool(passed and changed and result.execution_status == "completed" and
                                   result.cleanup_status in {"complete", "not_needed"} and result.final_answer))
    else:
        assert result.http_attempts == 0 and checks and (result.execution_status == "completed" or
               result.stop_reason in {"max_model_input_bytes", "max_model_input_tokens"}), data
    return data


async def execute(phase: str) -> None:
    """预检冻结新协议；正式执行逐试次登记并可从完整试次边界续跑，不重复已分配的 108 个名额。"""
    protocol = make_protocol()
    protocol_file = OUT / "protocol.json"
    if protocol_file.is_file():
        if protocol != old.read_json(protocol_file):
            raise ValueError("本次协议指纹变化")
    elif phase == "preflight":
        atomic_json(protocol_file, protocol)
    else:
        raise ValueError("缺少新协议")
    path = OUT / (phase + ".json")
    state = old.read_json(path) if path.is_file() else {"state": "running", "trials": [], "active": None}
    if state["state"] == "complete":
        return
    if state["active"]:
        raise ValueError("上次试次尚未封账，须先核对独立记录")
    def save():
        """将当前调度和逐请求余额一起原子落盘。"""
        atomic_json(path, state)
    if phase == "live" and old.read_json(OUT / "preflight.json")["state"] != "complete":
        raise ValueError("离线预检未完成")
    guard, key = None, ""
    if phase == "live":
        key = os.environ.pop("CHATECNU_API_KEY", "") or (sys.stdin.readline().strip() if not sys.stdin.isatty() else "")
        if not valid_model_key(key):
            raise ValueError("ECNU 运行凭据未配置")
        first = old.read_json(BASE / "checkpoints" / (protocol["order"][0][0] + ".json"))
        tariff = validate_billing_config(config_for(first, "off"), credits=True)
        previous = state.get("budget")
        guard = BatchBudget(Experiment(max_cost_credits=CREDIT_LIMIT, max_model_calls=2160,
                            max_known_tokens=2160 * 262144), state, save, tariff)
        if previous is not None:
            state["budget"] = guard.state = previous
        else:
            guard.state["limit_microcredits"] = protocol["available_microcredits"]
        assert guard.state["limit_microcredits"] == available_microcredits() and guard.state["pricing_model"] == MODEL
    done = {(r["case"], r["arm"]) for r in state["trials"]}
    for name, arm in protocol["order"]:
        if (name, arm) in done:
            continue
        if guard is not None and guard.blocking_reason():
            state["state"] = guard.blocking_reason()
            save()
            return
        case = old.read_json(BASE / "checkpoints" / (name + ".json"))
        identifier = uuid4()
        state.update(active={"case": name, "arm": arm, "run_id": str(identifier)}, state="running")
        save()
        row = await trial(case, arm, phase, identifier, key, guard)
        state["trials"].append(row)
        state["active"] = None
        if phase == "live" and (row["grade"] == "error" or guard.stop_reason or
                               row["stop"] in {"model_authentication", "model_bad_request", "model_rate_limited"}):
            state["state"] = guard.stop_reason or row["stop"] or "grader_error"
            save()
            return
        save()
        print(phase, len(state["trials"]), name, arm, row["stop"], flush=True)
    state["state"] = "complete"
    save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("preflight", "live"))
    arguments = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    with FileLock(str(OUT / "batch.lock"), timeout=0):
        asyncio.run(execute(arguments.phase))
