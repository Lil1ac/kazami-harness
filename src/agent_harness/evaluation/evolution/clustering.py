"""在单项目的脱敏失败证据上做完全链接层次聚类。相似行为提供改进线索，不能直接推断失败根因。"""

from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from operator import itemgetter

from agent_harness.guidance import Observations, READ_TOOLS


THRESHOLD = 0.30  # 簇内任意两种轨迹允许的最大距离，固定在开发阶段，不根据留出成绩调节。
METHOD = "complete-link-v1"  # 与分析快照一同保存，特征、权重或阈值改变时更新。
_RUN = itemgetter("run")  # 私有运行号只用于本地回溯和稳定排序。
_RESULTS = {"行为检查失败", "历史 CI 失败", "补丁正确但未交付", "独立检查失败", "项目回归失败",
            "人工退回·验收遗漏", "人工退回·交付越界", "人工退回·回归问题", "人工退回·实现质量"}  # 模型可读的结果白名单。
_STOPS = {  # 只允许宿主定义的常见边界进入标签，其他停止信息不外发。
    "max_tool_calls": "工具额度耗尽",
    "max_model_turns": "模型轮次耗尽",
    "run_timeout": "执行超时",
    "max_model_input_tokens": "输入超限",
    "max_model_input_bytes": "输入超限",
}


def _project(row: dict) -> tuple[dict, frozenset]:
    """将私有记录 row 投影为匿名统计和相邻工具行为集合，连续事件不跨运行段。"""
    state, remaining, run = Observations(), None, None
    first_write, failed, reads, requests, tools, writes = None, 0, 0, 0, 0, 0
    previous, edges = None, defaultdict(int)
    for step in row["events"]:
        if step.get("run") != run:
            state, run, previous = Observations(), step.get("run"), None
        if step["event"] == "tool_result":
            name, ok = step.get("name"), step.get("ok")
            if type(ok) is not bool:
                continue
            kind = "定位" if name in READ_TOOLS else "写入" if name in {"edit_file", "write_file"} else "其他"
            current = kind, ok
            edges[previous, current] += 1
            previous = current
            before = state.writes
            state.observe(name, ok)
            tools += 1
            writes += state.writes - before
        elif (step["event"] == "model_request_started" and step.get("purpose") == "execution"
              and step.get("intervenable", True)):
            # 和实时触发保持一致，只在真正有机会干预的请求上统计连续失败和写后读取。
            requests += 1
            if state.writes and first_write is None:
                first_write = requests
            remaining = step.get("remaining_tools")
            failed, reads = max(failed, state.failures), max(reads, state.reads)
    result = row["reason"] or "通过"
    if row["reason"] and result not in _RESULTS:
        result = "其他失败"
    summary = dict(result=result, requests=requests, tools=tools, writes=writes,
                   first_request_after_write=first_write, max_lookup_failures=failed,
                   max_reads_after_write=reads, last_remaining_tools=remaining)
    # 同一对相邻行为最多计 12 次，与可表达的事件门槛一致。累加序号让集合交集恰为较小重复次数。
    sequence = frozenset((pair, i) for pair, n in edges.items() for i in range(min(n, 12)))
    return summary, sequence


def describe(row: dict) -> dict:
    """返回 row 可发给提议模型的统计摘要，不包含原文、工具实参、路径、工单或运行标识。"""
    return _project(row)[0]


@dataclass(frozen=True)
class _Pattern:
    """一条失败轨迹的可比特征。相同特征共用一个距离矩阵条目，重复试次仍保留各自回执。"""

    result: str  # 可核验的失败结果，跨结果不合并。
    edges: frozenset  # 前后工具种类与成功标记的组合，保留先后关系并压低重复调用的权重。
    writes: int  # 已成功写入的次数，零写入单独成层。
    first: float | None  # 写入后首次可干预请求在执行请求中的相对位置，None 表示未出现。
    requests: int  # 可干预执行请求数，排除摘要和交接。
    tools: int  # 有明确回执的工具调用数。
    remaining: int | None  # 最后一次可干预请求的工具余额，未记录时不推断为耗尽。
    tokens: int | None  # 已结算的 Token 数，未知不补零。
    stop: str | None  # 已识别的执行边界，缺少或未知时为 None。
    regression: bool | None  # 回归检查是否通过，未测为 None。
    verification: str | None  # 宿主验收状态，仅用于本地比较，不用原文生成标签。
    rewrote: bool | None  # 上次验证之后是否又修改过文件，未知为 None。


def _pattern(row: dict) -> _Pattern | None:
    """从失败 row 读取行为与可选验收信号。没有可用事件时返回 None，避免一批空轨迹自成一簇。"""
    stats, edges = _project(row)
    if not edges and not stats["requests"]:
        return None
    first = stats["first_request_after_write"]
    signals = row.get("signals", {})
    return _Pattern(
        stats["result"], edges, stats["writes"], first / stats["requests"] if first else None,
        stats["requests"], stats["tools"], stats["last_remaining_tools"],
        signals.get("tokens"), _STOPS.get(signals.get("stop")), signals.get("regression"),
        signals.get("verification"), signals.get("wrote_after_verification"),
    )


def _gap(a, b) -> float:
    """计算非负数 a 和 b 的相对差，缩放到 0 至 1。单侧缺失按半差处理，两侧缺失不计差异。"""
    if a == b:
        return 0.0
    if a is None or b is None:
        return 0.5
    return abs(a - b) / max(a, b, 1)


def _distance(a: _Pattern, b: _Pattern) -> float:
    """返回 a 与 b 的加权距离。工具顺序用 Jaccard 距离，其余量纲归一；跨层距离固定为 1。"""
    if a.result != b.result or bool(a.writes) != bool(b.writes):
        return 1.0
    union = a.edges | b.edges
    sequence = 1 - len(a.edges & b.edges) / len(union) if union else 0.0
    changes = (_gap(a.writes, b.writes) + (a.regression != b.regression)
               + (a.verification != b.verification) + (a.rewrote != b.rewrote)) / 4
    budget = (_gap(a.first, b.first) + _gap(a.remaining, b.remaining) + _gap(a.tokens, b.tokens)
              + _gap(a.requests, b.requests) + _gap(a.tools, b.tools)) / 5
    # 各维度内部取均值，避免 Token 量级淹没时序。固定舍入精度消除阈值边界浮点误差。
    return round(0.35 * sequence + 0.25 * changes + 0.25 * budget + 0.15 * (a.stop != b.stop), 8)


def _link(patterns: list[_Pattern]) -> tuple[list[list[int]], list[list[float]]]:
    """对有序 patterns 凝聚聚类，返回各簇的特征下标和原始距离矩阵。以稳定下标裁决等距选择。"""
    size = len(patterns)
    matrix = [[0.0] * size for _ in patterns]
    groups = {i: [i] for i in range(size)}
    heap = []
    for i, left in enumerate(patterns):
        for j in range(i + 1, size):
            distance = matrix[i][j] = matrix[j][i] = _distance(left, patterns[j])
            if distance <= THRESHOLD:
                heap.append((distance, i, j))
    heapify(heap)
    current = [row.copy() for row in matrix]
    while heap:
        distance, i, j = heappop(heap)
        if i not in groups or j not in groups or current[i][j] != distance:
            continue  # 旧边由后续合并失效，不需要扫描整个堆删除。
        groups[i].extend(groups.pop(j))
        for k in groups:
            if k == i or current[i][k] >= current[j][k]:
                continue
            # 完全链接取两簇间的最远距离，防止只靠一个中间样本把两端差异过大的轨迹串起来。
            updated = current[i][k] = current[k][i] = current[j][k]
            if updated <= THRESHOLD:
                heappush(heap, (updated, min(i, k), max(i, k)))
    return list(groups.values()), matrix


def _label(pattern: _Pattern, row: dict) -> str:
    """以代表样本 row 和对应特征 pattern 的可观测事实命名，避免外带原始原因、工具名或文件名。"""
    stats = describe(row)
    if pattern.rewrote:
        behavior = "验证后再次写入"
    elif pattern.stop:
        behavior = pattern.stop
    elif pattern.regression is False:
        behavior = "回归未通过"
    elif stats["max_lookup_failures"] >= 2:
        behavior = "连续定位失败"
    elif not pattern.writes:
        behavior = "未成功写入"
    elif stats["max_reads_after_write"] >= 2:
        behavior = "写入后连续定位"
    elif pattern.first is None:
        behavior = "写入后无可干预请求"
    else:
        behavior = "写入后继续执行"
    return f"{pattern.result} · {behavior}"


def _loss(row: dict) -> bool:
    """仅在开发配对明确判定 row 退化时返回 True，不以普通失败推断退化。"""
    return row.get("signals", {}).get("loss") is True


def _group(indices, patterns, buckets, matrix) -> dict | None:
    """从 indices、特征 patterns、原记录分桶 buckets 和原距离 matrix 选中心，单题族返回 None。"""
    rows = []
    families = defaultdict(set)
    for i in indices:
        for row in buckets[patterns[i]]:
            rows.append(row)
            families[row["family"]].add(i)
    if len(families) < 2:
        return None
    # 每道题总权重为一，同题内只给不同特征分配权重，重复运行不能挤掉其他题的中心。
    weights = defaultdict(float)
    for variants in families.values():
        for i in variants:
            weights[i] += 1 / len(variants)

    def centrality(i: int) -> tuple:
        """按下标 i 与同簇各题族的加权总距离择优，等距时优先展示有明确退化证据的真实记录。"""
        distance = sum(matrix[i][j] * weights[j] for j in indices)
        return round(distance, 8), not any(map(_loss, buckets[patterns[i]])), i

    center = patterns[min(indices, key=centrality)]
    representative = max(buckets[center], key=_loss)
    losses = [row for row in rows if _loss(row)]
    return dict(label=_label(center, representative), count=len(rows), families=len(families),
                representative=representative["run"], members=sorted(row["run"] for row in rows),
                losses=len(losses), loss_families=len({row["family"] for row in losses}),
                triggered=sum(row.get("signals", {}).get("triggered") is True for row in rows))


def _priority(group: dict) -> tuple:
    """返回 group 的升序排序键，先看出现退化的独立题数，再看覆盖题数，同分按代表编号排序。"""
    return -group["loss_families"], -group["families"], group["representative"]


def analyze(records: list[dict]) -> dict:
    """分析同项目的来源或开发记录 records，返回可序列化的簇快照；输入必须已排除留出题和无效评分。

    runs 包括成功对照，failed 只算失败，unassigned 包含单题族与证据不足的失败。
    target 是本快照优先处理的簇编号，无跨题簇时为 None。members 与 representative 为私有运行号。
    """
    failures = [row for row in records if row["reason"]]
    buckets = defaultdict(list)
    for row in sorted(failures, key=_RUN):
        if row.get("family") and (pattern := _pattern(row)) is not None:
            buckets[pattern].append(row)
    patterns = list(buckets)
    indices, matrix = _link(patterns)
    clusters = []
    for group in indices:
        if cluster := _group(group, patterns, buckets, matrix):
            clusters.append(cluster)
    clusters.sort(key=_priority)
    for index, cluster in enumerate(clusters, 1):
        cluster["id"] = f"C{index}"
    return dict(method=METHOD, threshold=THRESHOLD, runs=len(records), failed=len(failures),
                unassigned=len(failures) - sum(c["count"] for c in clusters), clusters=clusters,
                target=clusters[0]["id"] if clusters else None)


def _diverse(ordered: list[dict]) -> list[dict]:
    """保持 ordered 的相对优先级，去重运行并使同题重复试次排在其他独立题之后。"""
    selected, repeats, seen = [], [], set()
    for row in {r["run"]: r for r in ordered}.values():
        family = row.get("family") or row["run"]
        (repeats if family in seen else selected).append(row)
        seen.add(family)
    return selected + repeats


def select_samples(records: list[dict], analysis: dict) -> list[dict]:
    """按 records 的分析快照 analysis 选择至多 10 个失败和 4 个成功原记录，调用方须先脱敏再发送。

    有簇时优先覆盖代表、未归组失败及不同工单。无跨题簇时保留原有抽样顺序，仍优先呈现退化。
    """
    failures = [row for row in records if row["reason"]]
    passed = [row for row in records if not row["reason"]]
    clusters = analysis["clusters"]
    if not clusters:
        return sorted(failures, key=_loss, reverse=True)[:10] + passed[:4]
    by_run = {row["run"]: row for row in sorted(failures, key=_RUN)}
    representatives = [by_run[c["representative"]] for c in clusters]
    assigned = {run for c in clusters for run in c["members"]}
    singletons = [row for run, row in by_run.items() if run not in assigned]
    singletons.sort(key=_loss, reverse=True)
    # 保留目标簇的中心和一个未归组案例，其余优先覆盖退化和不同簇，最后按需求填充重复题。
    others = representatives[1:] + singletons[1:] + list(by_run.values())
    ordered = representatives[:1] + singletons[:1] + sorted(others, key=_loss, reverse=True)
    selected = _diverse(ordered)[:10]
    return sorted(selected, key=_loss, reverse=True) + _diverse(sorted(passed, key=_RUN))[:4]
