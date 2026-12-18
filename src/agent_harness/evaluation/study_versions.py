"""读取 study-v5 的脱敏发布副本并计算分组对照。仅人工暂停标记可写，接口没有发单能力。"""

from collections import defaultdict
import csv
import hashlib
import io
from ipaddress import ip_address
import json
from pathlib import Path
import sys
from threading import Lock
from typing import Annotated, Literal

from pydantic import Field

from agent_harness.schemas import DataModel
from .development import ModelName
from .versions import ROOT

STUDY = "study-v5"  # 固定子目录，同时作为本批人工控制标记的作用域。
BLIND = {"formal", "tickets"}  # 留出题和独立工单全部结束前仅公开批次计数。
CONTROL_LOCK = Lock()  # 串行化同一服务收到的暂停和恢复，禁止操作安全标记。

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]  # 协议、归档和补丁的 SHA-256。
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,159}$")]  # 禁止文件路径、正文与 CSV 公式。
Count = Annotated[int, Field(ge=0)]  # 条目数、用量等允许为零的计数。
Positive = Annotated[int, Field(ge=1)]  # 从一开始的轮次或已出现的响应数。


class StudyAction(DataModel):
    """只能针对指定协议增删人工暂停标记，不接受路径、命令或其他实验参数。"""

    protocol: Digest  # 页面加载时读到的协议摘要，拒绝过时的控制请求。
    action: Literal["pause", "resume"]  # 暂停后等待在途任务，恢复仅撤销人工标记。


class Batch(DataModel):
    """独立批次的执行计划与进度。盲测期间不提供逐题执行情况。"""

    id: Key  # 同一协议内唯一的登记编号。
    kind: Literal["calibration", "development", "ablation", "formal", "tickets"]  # 校准、机制、消融、正式、工单。
    arms: list[Key] = Field(min_length=1)  # 本批实际参评组，按登记顺序展示。
    planned: Count  # 每组计划题量，不含追加试次。
    eligible: Count  # 每组已满足执行条件的题量。
    repeats: Positive  # 同题同组最多执行的轮数，包含首试。
    stable: Count = 0  # 正式题中允许追加重复的题量。消融对所有题重复。
    started: Count  # 全组已进入推理的试次数，包含执行中和未完整回执。
    finished: Count  # 全组已终结试次数，包含无效数据。


class Trial(DataModel):
    """只接纳无正文的逐次回执。质量独立可判时，缺失用量仍可参加质量对照。"""

    batch: Key  # 所属批次编号。
    case: Key  # 仅使用题号；不读取题面、用户工单和隐藏检查。
    arm: Key  # 冻结执行器编号。
    repeat: Positive  # 同一批、题、组内的轮次，1 为首试。
    report: Key  # 可追溯至宿主证据的唯一回执编号。
    valid: bool  # 质量是否可判，独立于用量完整性。
    resolved: bool  # 独立评分是否通过。
    delivered: bool  # 独立评分通过且执行器按原生方式正常交付。
    verified: bool | None  # 最终补丁入口复验；无此协议时为 None。
    stop: Key  # 执行结束原因代码，不接受自由文本。
    calls: Positive  # 实际生成请求，额外建连单列。
    complete: bool  # 本次全部生成请求的用量是否齐全。
    tokens: Count  # 已知总 token，缺失回执时仅表示下限。
    tools: Count  # 实际接纳工具数。
    seconds: float = Field(ge=0, allow_inf_nan=False)  # 执行器阶段秒数，排除容器准备和独立评分。
    responses: dict[ModelName, Positive]  # 逐请求的实际响应名及次数，未报告名称不推算。
    patch: Digest | None  # 已核对的最终补丁指纹，无补丁时为 None。
    reconnects: Count | None = None  # 额外建连次数，未计量时留空。
    peak: Count | None = None  # 单个请求输入峰值，单位为 token。
    cached: Count | None = None  # 已知输入缓存命中量，单位为 token。
    uncached: Count | None = None  # 已知未命中量，单位为 token。
    rereads: Count | None = None  # 同版本同范围重复读取次数，不适用时留空。


class Publication(DataModel):
    """当前实验唯一公开文件的严格字段表。拒绝携带原始模型记录、提示词或附加键。"""

    protocol: Digest  # 宿主冻结协议摘要。
    requested: Literal["ecnu-plus"]  # 本研究批准的请求别名。
    state: Literal["ready", "running", "paused", "stopped", "complete"]  # 调度状态，人工标记单列。
    unsealed: bool  # 终结后宿主是否已明确解封留出结果，不能通过 HTTP 修改。
    active: Key | None  # 当前批次编号，无活动批次时为空。
    max_trials: Positive  # 本协议总试次上限。
    max_calls: Positive  # 本协议总生成请求上限。
    calls: Count  # 含在途的累计生成请求数。
    started: Count  # 含盲测的全部已启动试次数。
    archives: dict[Key, Digest]  # 已冻结的执行器版本与其源码摘要。
    batches: list[Batch]  # 按登记顺序列出启用批次，未启用者不构造假数据。
    trials: list[Trial]  # 已公开且终结的试次，盲测解封前不含留出结果。


def roster(b: Batch, plan: dict) -> tuple[set[str], set[str]]:
    """由登记协议 plan 独立推导 b 可用的题号和允许重复的子集，拒绝以开发名义发布留出题。"""
    caps, cases = plan["phases"], plan["cases"]
    if b.id not in caps or len(set(b.arms)) != len(b.arms):
        raise ValueError("批次未登记或组别重复")
    repeats, stable = 1, set()
    if b.id == "calibration":
        correct = b.kind == b.id and b.arms == ["M"]
        selected = set(cases["dev"][:caps[b.id]])
    elif b.id.startswith("dev") and b.id[3:].isdigit():
        n = int(b.id[3:])
        correct = (b.kind == "development" and 1 <= n <= len(caps) and len(b.arms) == 2 and b.arms[1] == f"H{n}"
                   and b.arms[0] in {f"H{i}" for i in range(n)})
        selected = set(cases["dev"])
    elif b.id == "ablation":
        correct = (b.kind == b.id and b.arms[0] == "Full" and len(b.arms) >= 2
                   and set(b.arms[1:]) <= {"Drop1", "Drop2", "Drop3"})
        selected, repeats = set(cases["ablation"]), 2
    elif b.id == "formal":
        correct = b.kind == b.id and b.arms == ["H0", "Hstar", "M"]
        selected, stable, repeats = set(cases["formal"]), set(cases["stability"]), 3
    elif b.id == "tickets":
        correct = b.kind == b.id and b.arms == ["H0", "Hstar"]
        selected = {f"T{i:02d}" for i in range(1, caps[b.id] // 2 + 1)}
    else:
        raise ValueError("未知实验")
    if (not correct or b.eligible != len(selected) or b.repeats != repeats or b.stable != len(stable)
            or b.started > caps[b.id] or not b.eligible <= b.planned):
        raise ValueError("批次与预登记方案不符")
    return selected, stable if b.kind == "formal" else selected


def check_records(data: Publication, plan: dict) -> dict[str, list[Trial]]:
    """对照 plan 交叉核对 data 的计量、题组与保密边界。返回按批次分组的回执，异常时整份拒绝。"""
    cases = plan["cases"]
    if (plan["study"] != STUDY or data.max_trials != plan["max_trials"] or data.max_calls != plan["max_calls"]
            or data.requested != plan["model"] or data.archives.get("H0", plan["base"]) != plan["base"]
            or set(cases["dev"]) & set(cases["formal"]) or not set(cases["ablation"]) <= set(cases["dev"])
            or not set(cases["stability"]) <= set(cases["formal"])):
        raise ValueError("登记题单或运行上限不符")
    batches = {b.id: b for b in data.batches}
    slots = {b.id: roster(b, plan) for b in data.batches}
    if (len(batches) != len(data.batches) or data.active is not None and data.active not in batches
            or data.started != sum(b.started for b in data.batches) or data.started > data.max_trials
            or not sum(t.calls for t in data.trials) <= data.calls <= data.max_calls
            or data.unsealed and data.state != "complete"):
        raise ValueError("批次、解封状态或累计用量不符")
    index = set()
    reports = set()
    rows = defaultdict(list)
    for t in data.trials:
        batch = batches.get(t.batch)
        if batch is None or batch.kind in BLIND and not data.unsealed:
            raise ValueError("试次未登记或尚未解封")
        primary, repeated = slots[t.batch]
        slot = t.batch, t.case, t.arm, t.repeat
        if (t.arm not in batch.arms or slot in index or t.report in reports
                or t.case not in (primary if t.repeat == 1 else repeated) or t.repeat > batch.repeats):
            raise ValueError("试次重复或超出已登记范围")
        if (t.delivered and not t.resolved or not t.valid and t.resolved
                or t.calls > plan["limits"]["max_model_turns"] or t.tools > plan["limits"]["max_tool_calls"]
                or t.verified is not None and (t.arm == "M" or batch.kind == "tickets")
                or t.verified and not t.patch or sum(t.responses.values()) > t.calls
                or (t.cached is None) != (t.uncached is None)
                or (t.cached or 0) + (t.uncached or 0) > t.tokens):
            raise ValueError("评分或用量矛盾")
        index.add(slot)
        reports.add(t.report)
        rows[t.batch].append(t)
    for b in data.batches:
        extra = b.stable if b.kind == "formal" else b.eligible
        capacity = (b.eligible + extra * (b.repeats - 1)) * len(b.arms)
        published = rows[b.id]
        sealed = b.kind in BLIND and not data.unsealed
        if (not b.finished <= b.started <= capacity or len(published) != (0 if sealed else b.finished)
                or data.state == "complete" and b.started != b.finished):
            raise ValueError("题量、组别或完成计数不符")
    return rows


def group_summary(arm: str, rows: list[Trial], formal: bool) -> dict:
    """汇总 arm 的已终结 rows，formal 为真时主表只计首试，三轮稳定性按题单列。"""
    current = [r for r in rows if r.arm == arm]
    primary = [r for r in current if not formal or r.repeat == 1]
    stable = []
    if formal:
        by_case = defaultdict(list)
        for r in current:
            if r.valid:
                by_case[r.case].append(r)
        stable = [group for group in by_case.values() if {t.repeat for t in group} == {1, 2, 3}]
    return dict(
        arm=arm, observed=len(primary), valid=sum(r.valid for r in primary),
        resolved=sum(r.resolved for r in primary), delivered=sum(r.delivered for r in primary),
        verified=sum(r.verified is True for r in primary) if any(r.verified is not None for r in primary) else None,
        verified_delivery=sum(r.delivered and r.verified is True for r in primary)
        if any(r.verified is not None for r in primary) else None,
        complete=sum(r.complete for r in primary), calls=sum(r.calls for r in primary),
        tools=sum(r.tools for r in primary), tokens=sum(r.tokens for r in primary),
        stable=len(stable), any3=sum(any(t.delivered for t in group) for group in stable),
        all3=sum(all(t.delivered for t in group) for group in stable),
    )


def compare(arm: str, reference: str, rows: list[Trial], formal: bool) -> dict:
    """将 arm 与 reference 在同批 rows 中按题号和轮次配对，formal 为真时排除追加复测，返回胜负与分母。"""
    by_slot = {(r.arm, r.case, r.repeat): r for r in rows if r.valid and (not formal or r.repeat == 1)}
    pairs = []
    for (group, case, repeat), current in by_slot.items():
        other = by_slot.get((reference, case, repeat))
        if group == arm and other:
            pairs.append((current, other))

    def outcomes(field: str) -> dict:
        """按 field 布尔成绩返回逐次胜负、平局数以及相对参考组的百分点差。"""
        wins, losses = [], []
        for current, other in pairs:
            a, b = getattr(current, field), getattr(other, field)
            if a != b:
                (wins if a else losses).append(dict(case=current.case, repeat=current.repeat))
        return dict(wins=wins, losses=losses, ties=len(pairs) - len(wins) - len(losses),
                    delta_pp=round(100 * (len(wins) - len(losses)) / len(pairs), 2) if pairs else None)

    cost = [(a, b) for a, b in pairs if a.complete and b.complete]
    return dict(arm=arm, reference=reference, matched=len(pairs), cost_matched=len(cost),
                tokens=sum(a.tokens for a, _ in cost) if cost else None,
                reference_tokens=sum(b.tokens for _, b in cost) if cost else None,
                delivered=outcomes("delivered"), resolved=outcomes("resolved"))


def batch_view(batch: Batch, rows: list[Trial], unsealed: bool) -> dict:
    """按 batch 类型汇总已发布 rows，未获 unsealed 授权的留出批次只返回计数和封存状态。"""
    sealed = batch.kind in BLIND and not unsealed
    result = dict(**batch.model_dump(), sealed=sealed, groups=[], comparisons=[])
    if sealed:
        return result
    formal = batch.kind == "formal"
    result["groups"] = [group_summary(arm, rows, formal) for arm in batch.arms]
    candidate = {"formal": "Hstar", "tickets": "Hstar", "ablation": "Full"}.get(batch.kind, batch.arms[-1])
    if candidate in batch.arms:
        result["comparisons"] = [compare(candidate, other, rows, formal) for other in batch.arms if other != candidate]
    return result


def publication() -> tuple[Publication, dict[str, list[Trial]]] | None:
    """核对固定目录下的登记文件原始摘要并返回公告与已分组记录，尚未发布时返回 None。"""
    directory = ROOT / "evals" / STUDY
    path, protocol = directory / "published.json", directory / "protocol.json"
    for file in (path, protocol):
        if file.resolve() != file or file.is_symlink():
            raise ValueError("发布路径不符")
        if not file.exists():
            return None
        if not file.is_file() or file.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("发布文件类型或大小异常")
    raw = protocol.read_bytes()
    data = Publication.model_validate_json(path.read_bytes())
    if data.protocol != hashlib.sha256(raw).hexdigest():
        raise ValueError("登记协议的摘要与公告不符")
    return data, check_records(data, json.loads(raw))


def local_control(project_dir: Path, client: str, protocol: str) -> Path | None:
    """环回 client 在源码根 project_dir 控制匹配 protocol 的本机实验时返回运行目录，否则只读。"""
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        return None
    try:
        if not ip_address(client).is_loopback:
            return None
    except ValueError:
        return None
    folder = ROOT / ".runtime" / STUDY
    if (Path.cwd() != ROOT or project_dir.resolve() != ROOT or not folder.is_dir()
            or folder.resolve() != folder or folder.is_symlink() or folder.is_junction()):
        return None
    # 拷贝了其他机器的公开摘要也不能据此控制本机运行中的批次。
    plan = folder / "plan.json"
    if (not plan.is_file() or plan.resolve() != plan or plan.is_symlink()
            or plan.stat().st_size > 8 * 1024 * 1024 or hashlib.sha256(plan.read_bytes()).hexdigest() != protocol):
        return None
    return folder


def pause_state(directory: Path | None, study: Publication) -> dict:
    """检查 directory 的两种暂停标记和 study 的操作权限，非本地或未授权目录不触碰宿主文件。"""
    state = dict(enabled=False, manual=False, safety=False)
    if directory is None:
        return state
    manual = directory / "manual.pause"
    safety = directory / "safety.pause"
    state["safety"] = safety.exists() or safety.is_symlink() or safety.is_junction()
    state["manual"] = manual.exists() or manual.is_symlink() or manual.is_junction()
    if state["safety"] or study.state not in ("running", "paused", "ready"):
        return state
    # 外部或跨协议暂停不能从页面解除，也不把标记原文回显给浏览器。
    if state["manual"]:
        if (manual.is_symlink() or not manual.is_file() or manual.stat().st_nlink != 1
                or manual.stat().st_size > 256 or manual.read_bytes() != marker(study.protocol)):
            return state
    elif study.state == "paused":
        return state
    state["enabled"] = True
    return state


def marker(protocol: str) -> bytes:
    """返回仅属于 study-v5 和指定 protocol 的固定人工标记字节，不接受用户输入正文。"""
    return json.dumps(dict(study=STUDY, protocol=protocol), sort_keys=True).encode("utf8")


def read_study(project_dir: Path, client: str) -> dict | None:
    """按 project_dir 和访问端 client 判断本机操作权限，返回已校验的独立批次视图或未发布的 None。"""
    published = publication()
    if published is None:
        return None
    data, records = published
    view = data.model_dump()
    view["batches"] = [batch_view(b, records[b.id], data.unsealed) for b in data.batches]
    view["control"] = pause_state(local_control(project_dir, client, data.protocol), data)
    return view


def control_study(project_dir: Path, client: str, body: StudyAction) -> dict:
    """按 project_dir、client 和 body 的协议执行单次人工暂停或释放，无法确认作用域时拒绝操作。"""
    with CONTROL_LOCK:
        directory = local_control(project_dir, client, body.protocol)
        published = publication()
        if not directory or not published or body.protocol != published[0].protocol:
            raise ValueError("实验范围不符")
        data, _ = published
        state = pause_state(directory, data)
        if not state["enabled"] or state["manual"] != (body.action == "resume"):
            raise ValueError("暂停状态已变化或未获得操作权限")
        path = directory / "manual.pause"
        if body.action == "pause":
            with path.open("xb") as handle:
                handle.write(marker(data.protocol))
        else:
            path.unlink()
        return pause_state(directory, data)


def render_study(data: dict, fmt: Literal["csv", "json", "md"]) -> str:
    """把 read_study 校验过的 data 渲染成 fmt，CSV 只列已公开试次，所有导出排除本机控制状态。"""
    public = {key: value for key, value in data.items() if key != "control"}
    if fmt == "json":
        return json.dumps(public, ensure_ascii=False, indent=2)
    rows = public["trials"]
    if fmt == "csv":
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=["protocol", *Trial.model_fields])
        writer.writeheader()
        for r in rows:
            writer.writerow(dict(r, protocol=public["protocol"], responses=json.dumps(r["responses"], ensure_ascii=False)))
        return "\ufeff" + stream.getvalue()

    lines = ["# Coding Agent 实验", "", f"协议 `{data['protocol']}`，请求模型 {data['requested']}。",
             f"启动 {data['started']}/{data['max_trials']} 次，已发出 {data['calls']}/{data['max_calls']} 个请求。", ""]
    for arm, digest in data["archives"].items():
        lines.append(f"- {arm} 源码摘要 `{digest}`")
    for b in data["batches"]:
        lines.extend(["", f"## {b['id']} · {b['kind']}", "",
                      f"每组预检 {b['eligible']}/{b['planned']} 题，已启动 {b['started']} 次，已终结 {b['finished']} 次。", ""])
        if b["sealed"]:
            lines.append("留出结果未解封。")
            continue
        if b["kind"] == "formal":
            lines.append("主表只计首试，三次均正常交付按三轮均可判定的题数统计。")
            lines.append("")
        lines.extend(["|版本|已终结|可判定|正常交付|补丁通过|入口复验|完整用量|已知 token|三次均正常交付|",
                      "|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
        for g in b["groups"]:
            verified = "—" if g["verified"] is None else str(g["verified"])
            stable = f'{g["all3"]}/{g["stable"]}' if g["stable"] else "—"
            tokens = ("" if g["complete"] == g["observed"] else "≥") + str(g["tokens"])
            lines.append(f'|{g["arm"]}|{g["observed"]}|{g["valid"]}|{g["delivered"]}|{g["resolved"]}|'
                         f'{verified}|{g["complete"]}|{tokens}|{stable}|')
        lines.append("")
        for pair in b["comparisons"]:
            for metric, name in (("delivered", "正常交付"), ("resolved", "补丁通过")):
                score = pair[metric]
                lines.append(f'- {pair["arm"]} 对 {pair["reference"]} 的{name}共 {pair["matched"]} 对，'
                             f'{len(score["wins"])} 胜、{len(score["losses"])} 负、{score["ties"]} 平。')
                for group, label in (("wins", "胜"), ("losses", "负")):
                    if score[group]:
                        items = "、".join(f'`{t["case"]}` 第 {t["repeat"]} 轮' for t in score[group])
                        lines.append(f'  - {label}于 {items}。')
    if rows:
        lines.extend(["", "## 公开试次", "", "|批次|题号|版本|轮次|可判定|正常交付|补丁通过|入口复验|终态|请求|已知 token|回执|",
                      "|---|---|---|---:|---|---|---|---|---|---:|---:|---|"])
        for r in rows:
            flags = "|".join({True: "是", False: "否", None: "—"}[r[k]]
                             for k in ("valid", "delivered", "resolved", "verified"))
            lines.append(f'|{r["batch"]}|{r["case"]}|{r["arm"]}|{r["repeat"]}|{flags}|{r["stop"]}|'
                         f'{r["calls"]}|{"" if r["complete"] else "≥"}{r["tokens"]}|{r["report"]}|')
    return "\n".join(lines) + "\n"
