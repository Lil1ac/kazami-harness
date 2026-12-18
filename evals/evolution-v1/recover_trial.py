"""仅为已封存的首个留出 A 补做官方评分。原执行保持中断，不补发请求、不补记交付。"""

import hashlib
import json
import os
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from agent_harness.evaluation.engine import fingerprint, grading_artifacts
from agent_harness.evaluation.evolution.state import winner
from agent_harness.evaluation.repository import RepositoryEnvironment
from agent_harness.guidance import Strategy, digest

import prepare as prep
import roster as r
import worker


# 清单在结构化提议开发前封存，固定到这次中断；其他试次不得借用补评通道。
MANIFEST = "6a44cd6aa7e853d2a75a622a99d1c316e47059bd0839204724242a721db5981e"
PREVIOUS = "9fabb94d2aab51450ed09efc5367ecc224b0b06a640659686b9919ea25ba9e9b"  # 旧 A 签发协议。
WORK = "w5gpl2kkc"  # 中断时仍保留的原工作区父目录，禁止按最近修改时间选目录。
# 原清单跳过了三份镜像自带的 pyc。另锁定它们的相对路径及摘要，并核对原镜像导出表。
CACHES = "ad57ef11ef2b7296c02872bd65ca2bf85e2b8fd23587b9cec29f11b48991bcfc"
STOP = "artifact_collection_interrupted"  # 只描述事件流的中断位置，不推断原运行器的终态。


def _sealed(path: Path, manifest: dict) -> str:
    """将现场文件 path 和备份逐一与已锁定的 manifest 核对，返回原 SHA，缺失或异文时停止。"""
    key = path.relative_to(r.ROOT).as_posix()
    expected = manifest.get(key)
    r.require(expected and r.digest(path) == expected == r.digest(r.HOME / "before-structured" / key),
              "原试次文件与封存清单不一致")
    return expected


def _events(events: list[dict], slot: dict, ledger: list[dict]) -> tuple[dict, dict, float, int]:
    """逐轮对照 events、原 A 槽位 slot 和账本 ledger，返回用量、末次写入回执、已观察秒数和工具数。

    不从未结束的报告推算调用数。没有完整响应、出现额外工具请求或缺少写入摘要时拒绝补评。
    """
    run = slot["run_id"]
    r.require(events and all(e["seq"] == i and e["run_id"] == run for i, e in enumerate(events, 1))
              and events[-1]["type"] == "artifact_collection_started"
              and [e["type"] for e in events].count("artifact_collection_started") == 1,
              "原事件链缺失或中断位置不符")
    sequence, writes, tools = [], [], []
    for event in events:
        kind, data = event["type"], event["payload"]
        if kind in {"model_request_started", "model_http_attempt", "model_response", "assistant_message"}:
            turn = data["model_turn"]
            r.require(1 <= turn <= len(ledger), "模型轮次越界")
            record = ledger[turn - 1]
            sequence.append((turn, kind))
            if kind == "model_request_started":
                r.require(data["provider"] == "custom-ecnu" and data["requested_model"] == prep.MODEL
                          and data["purpose"] == "execution" and data["guidance_applied"] is False,
                          "原 A 请求服务或策略不符")
            elif kind == "model_http_attempt":
                r.require(data["attempt"] == 1, "原 A 发送次数不符")
            elif kind == "model_response":
                r.require(data["provider"] == "custom-ecnu" and record["model"] == data["response_model"]
                          and record["tokens"] == data["usage"]["total_tokens"]
                          and record["purpose"] == data["purpose"] == "execution", "原 A 回执与账本不符")
        elif kind == "tool_result":
            tools.append(data["call_id"])
            if data["name"] in {"write_file", "edit_file"} and data["result"]["ok"]:
                writes.append(data["result"]["data"])
    expected = [(i, kind) for i in range(1, len(ledger) + 1) for kind in
                ("model_request_started", "model_http_attempt", "model_response", "assistant_message")]
    r.require(ledger and sequence == expected and len(set(tools)) == len(tools)
              and tools == [e["payload"]["call_id"] for e in events if e["type"] == "tool_requested"],
              "请求或工具事件未全部闭合")
    r.require(writes and len({w["path"] for w in writes}) == 1 and writes[-1].get("sha256"),
              "无法将补丁唯一绑定到原始写入回执")
    usage = worker.receipts(dict(**slot, model_calls=len(ledger), http_attempts=len(ledger),
                                 known_tokens=sum(item["tokens"] for item in ledger), usage_complete=True,
                                 response_model=ledger[-1]["model"]), ledger)
    return usage, writes[-1], events[-1]["elapsed_ms"] / 1000, len(tools)


def _original() -> dict:
    """只读核验旧账本、进度、协议和事件，返回原 A 的签发与用量证据，不访问补丁、试题或成绩。"""
    index = r.HOME / "before-structured/manifest.json"
    r.require(r.digest(index) == MANIFEST, "中断现场封存清单摘要不符")
    manifest = r.read(index)
    path = r.HOME / "study-ac-revised/journal.json"
    _sealed(path, manifest)
    old = r.read(path)
    active = old["value"]["active"]
    batch = active["batch"]
    slot, ledger = batch["active"], batch["ledger"]
    key, run = slot["case_id"], slot["run_id"]
    identity = fingerprint([PREVIOUS, "test", "A", 0, key, "A", None])
    r.require(fingerprint(old["value"]) == old["digest"] and old["value"]["protocol"] == PREVIOUS
              and active["identity"] == identity and active["phase"] == "test" and not batch["reason"]
              and slot == dict(case_id=key, run_id=str(uuid5(NAMESPACE_URL, identity)), strategy="A", repeat=0)
              and r.KEY.fullmatch(key) and batch["seconds"] > 0, "原留出 A 的身份或账本不符")
    execution = r.HOME / "executions" / run
    _sealed(execution / "progress.json", manifest)
    progress = r.read(execution / "progress.json")
    rid = progress["report"]
    folder = prep.report_folder(rid)
    report_sha = _sealed(folder / "report.json", manifest)
    _sealed(folder / "protocol.json", manifest)
    report, protocol = r.read(folder / "report.json"), r.read(folder / "protocol.json")
    r.require(progress["slot"] == slot and progress["active"] is True and progress["stop"] is None
              and progress["state"] == report["state"] == "incomplete" and not report["trials"]
              and report["id"] == rid and not report["stop_reason"]
              and all(report["active_trial"][k] == v for k, v in slot.items())
              and report["active_trial"]["execution_status"] == "running"
              and not any(p.exists() for p in (execution / "result.json", r.RUNS / run / "result.json",
                                              folder / (run + ".patch"), folder / "grades" / run)),
              "原试次已有终态或缺少中断凭据")
    r.require(report["experiment"]["split"] == "test" and report["experiment"] == protocol["experiment"]
              and report["mode"] == "real_model" and report["model_source"] == "model.chat"
              and report["provider"] == "custom-ecnu" and report["model"] == prep.MODEL == "ecnu-plus"
              and protocol["config"] == prep.config().freeze_models().model_dump(mode="json")
              and protocol["repository_guidance"] == {"A": dict(strategy=None, digest=None)}
              and protocol["schedule"] == report["schedule"] == [slot]
              and protocol["required_preflight"] == report["preflight_source_id"]
              and protocol["repository_environments"] == report["environments"]
              and fingerprint(protocol) == report["protocol_sha256"], "原 A 执行协议不符")
    path = r.RUNS / run / "events.jsonl"
    event_sha = _sealed(path, manifest)
    usage, write, elapsed, count = _events([json.loads(line) for line in path.read_bytes().splitlines()], slot, ledger)
    return dict(prior=dict(slot=slot, ledger=ledger, seconds=batch["seconds"]), manifest=manifest, identity=identity,
                usage=usage, write=write, elapsed=elapsed, tool_calls=count, certificate=progress["certificate"],
                preflight=report["preflight_source_id"], environment=report["environments"][key], events_sha256=event_sha,
                report=rid, report_sha256=report_sha)


def prior() -> dict:
    """返回原 A 的 slot、已结算 ledger 与原账本秒数 seconds，供开发前计入总预算，不触发补评。"""
    return _original()["prior"]


def _tree(folder: Path) -> dict[str, str]:
    """返回 folder 内普通文件的相对路径和摘要，遇到重定向、特殊文件或目录不可读时停止。"""
    r.require(folder.resolve(strict=True) == folder, "工作树目录重定向")
    files = {}
    pending = [folder]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for item in entries:
                path = Path(item.path)
                r.require(not item.is_symlink() and not item.is_junction(), "工作树含链接")
                if item.is_dir(follow_symlinks=False):
                    pending.append(path)
                else:
                    r.require(item.is_file(follow_symlinks=False), "工作树含特殊文件")
                    files[path.relative_to(folder).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _snapshot(facts: dict) -> tuple[Path, set[str]]:
    """根据中断证据 facts 校验原工作树及备份，返回只读备份路径和镜像自带文件集合。"""
    slot, manifest = facts["prior"]["slot"], facts["manifest"]
    directory = prep.report_folder(facts["report"]) / "environments" / slot["case_id"]
    _sealed(directory / "image-files.z", manifest)
    generated = set((directory / "image-files.z").read_bytes().decode().split("\0")) - {""}
    work = r.HOME / "w" / WORK / slot["run_id"]
    prefix = work.relative_to(r.ROOT).as_posix() + "/"
    expected = {name.removeprefix(prefix): value for name, value in manifest.items() if name.startswith(prefix)}
    backup = r.HOME / "before-structured" / work.relative_to(r.ROOT)
    current = _tree(work)
    extras = {name: current[name] for name in current.keys() - expected.keys()}
    cache_sha = hashlib.sha256(json.dumps(sorted(extras.items()), separators=(",", ":")).encode()).hexdigest()
    r.require(expected and extras.keys() <= generated and cache_sha == CACHES and current == expected | extras
              and _tree(backup) == expected, "原工作树、镜像缓存或备份已变化")
    write = facts["write"]
    r.require(expected.get(write["path"]) == write["sha256"] and write["path"] not in generated,
              "原始工作树和末次写入回执不一致")
    return backup, generated


def _frozen(protocol: str) -> tuple[Path, str]:
    """检查新账本 protocol 与已保留的 C 策略，返回唯一补评目录和冻结决定摘要，不创建文件。"""
    root = r.HOME / "study-rounds"
    journal = r.read(root / "journal.json")
    path = root / "winners.json"
    freeze = r.read(path)
    state = freeze["branches"]["C"]
    r.require(journal["digest"] == fingerprint(journal["value"])
              and journal["value"]["protocol"] == freeze["protocol"] == protocol != PREVIOUS
              and protocol and state["best"] > 0 and state["plan"]["baseline"] is None,
              "尚未按新协议冻结有效 C，禁止打开留出补评")
    selected = winner(state)
    r.require(selected and freeze["signatures"] == {"A": None, "C": digest(Strategy.model_validate(selected))},
              "冻结 C 与开发入选策略不一致")
    folder = root / "recovery"
    r.require(folder.resolve() == folder, "补评目录不得重定向")
    return folder, r.digest(path)


def _check_patch(patch: str, backup: Path, write: dict) -> None:
    """核实 patch 仅新增 write 指向的单个文件且逐行等于 backup 原件，未知格式或路径歧义时停止。"""
    name = write["path"]
    source = (backup / name).read_bytes()
    r.require(hashlib.sha256(source).hexdigest() == write["sha256"] and len(source) == write["bytes_written"],
              "封存文件与写入摘要不一致")
    # 对这次唯一的新增文件做逐字校验。禁止手工选路径、拼补丁或沿用较早的公开自测候选。
    lines = source.decode("utf-8").replace("\r\n", "\n").split("\n")
    ending = "" if lines[-1] == "" else "\\ No newline at end of file\n"
    if not ending:
        lines.pop()
    header = (rf"diff --git a/{re.escape(name)} b/{re.escape(name)}\nnew file mode 100644\n"
              rf"index 0+\.\.[0-9a-f]+\n--- /dev/null\n\+\+\+ b/{re.escape(name)}\n"
              rf"@@ -0,0 \+1,{len(lines)} @@\n")
    match = re.match(header, patch)
    r.require(match and patch[match.end():] == "".join("+" + line + "\n" for line in lines) + ending,
              "导出补丁与封存的唯一新增文件不一致")


async def _score(folder: Path, backup: Path, generated: set[str], facts: dict, source: dict, binding: dict) -> None:
    """只在新 folder 中用原镜像导出 backup 并官方评分，写入绑定 binding 的独立原件，无模型入口。

    generated 是旧镜像自带路径，facts 是中断证据，source 是预检核准的官方记录。异常保留现场并阻断重跑。
    """
    key = facts["prior"]["slot"]["case_id"]
    run = facts["prior"]["slot"]["run_id"]
    prep.capacity()
    r.require(prep.image_id(key) == facts["environment"]["image_id"], "补评镜像已变化")
    folder.mkdir(exist_ok=False)
    env = RepositoryEnvironment(source, folder / "environment", prep.config().freeze_models(), r.SWE)
    actual = await env.prepare(facts["environment"], local_images_only=True)
    r.require(actual == facts["environment"] and env.generated == generated, "重新导出的官方环境不一致")
    # patch 仅归档工作树并挂载可信基线。无需启动试次容器、重放工具或修改原 .git。
    env.baselines[str(backup.resolve())] = env.baseline
    path = folder / (run + ".patch")
    patch = await env.patch(backup, path)
    _check_patch(patch, backup, facts["write"])
    r.require(not worker.changed_check(patch, source["test_patch"]), "补评候选修改了受保护的检查")
    evidence = folder / "grades" / run
    grade = await env.grade(patch, evidence)
    row = dict(**binding, patch_sha256=r.digest(path), grade=grade, grade_artifacts=grading_artifacts(evidence))
    worker.official_grade(folder, source, row)
    r.put(folder / "supplement.json", row)


def _inputs(protocol: str) -> tuple:
    """仅在 protocol 对应的 C 已冻结后核对工作树、官方材料及预检，返回补评输入和独立绑定信息。"""
    folder, frozen = _frozen(protocol)
    facts = _original()
    slot = facts["prior"]["slot"]
    key = slot["case_id"]
    plan = r.registry()
    r.require(plan["test"][0] == key, "补评仅限原首道留出 A")
    bound = prep.decision(key)
    r.require(bound["report"] == facts["preflight"] and bound["certificate"] == facts["certificate"]
              and bound["image"] == facts["environment"]["image_id"], "原试次预检或镜像与已冻结材料不符")
    backup, generated = _snapshot(facts)
    source = r.read(prep.material(plan, key).with_name("record.json"))
    binding = dict(**slot, protocol=protocol, winners_sha256=frozen, manifest_sha256=MANIFEST,
                   report=facts["report"], report_sha256=facts["report_sha256"], events_sha256=facts["events_sha256"],
                   execution_status="interrupted", stop_reason=STOP, external_model_requests=0,
                   environment=facts["environment"], write_sha256=facts["write"]["sha256"])
    return folder, backup, generated, facts, source, binding


def _result(folder: Path, backup: Path, facts: dict, source: dict, binding: dict) -> dict:
    """复核 folder 的补评和 binding、backup、facts、source，返回独立补丁得分；原试次永不计成功交付。"""
    path = folder / "supplement.json"
    row = r.read(path)
    r.require(all(row[k] == v for k, v in binding.items()), "补评记录与中断证据或本次定版不符")
    patch = folder / (row["run_id"] + ".patch")
    r.require(r.digest(patch) == row["patch_sha256"], "补评补丁摘要变化")
    _check_patch(patch.read_text(encoding="utf-8"), backup, facts["write"])
    r.require(r.digest(folder / "grades" / row["run_id"] / "eval.sh") == facts["environment"]["grader_sha256"],
              "补评脚本与原预检指纹不符")
    truth, regression = worker.official_grade(folder, source, row)
    trial = dict(**facts["prior"]["slot"], **facts["usage"], valid=True, truth=truth, regression=regression,
                 delivery=False, verified=False, changed_check=False, guidance_applied=False, guidance_turns=[],
                 stop=STOP, execution_status="interrupted", elapsed=facts["elapsed"], tool_calls=facts["tool_calls"],
                 patch_sha256=row["patch_sha256"])
    return dict(trial=trial, record=None, report=facts["report"], report_sha256=facts["report_sha256"],
                recovery_sha256=r.digest(path))


async def recover(protocol: str) -> dict:
    """为新协议 protocol 的首个留出 A 补评，返回独立结果；重复调用仅读已有原件，半成品保留待核。"""
    folder, backup, generated, facts, source, binding = _inputs(protocol)
    if not folder.exists():
        await _score(folder, backup, generated, facts, source, binding)
    r.require((folder / "supplement.json").is_file(), "补评中断，请保留原件核查，禁止重复执行")
    return _result(folder, backup, facts, source, binding)


def verify(entry: dict) -> str:
    """从封存原件重建 entry 的试次、补评和计费信息，完全一致时返回服务名；不执行模型或评分。"""
    protocol = r.read(r.HOME / "study-rounds/journal.json")["value"]["protocol"]
    folder, backup, _, facts, source, binding = _inputs(protocol)
    expected = dict(**_result(folder, backup, facts, source, binding), **facts["prior"],
                    identity=facts["identity"], phase="test", arm="A")
    r.require(all(k in entry and fingerprint(entry[k]) == fingerprint(v) for k, v in expected.items()),
              "补评条目、交付状态或原始账本被改写")
    return prep.MODEL
