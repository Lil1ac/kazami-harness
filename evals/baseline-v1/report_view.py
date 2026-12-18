"""结案后从公开协议和脱敏公告生成独立基线结果页。无调度、解封或修改公告的能力。"""

from html import escape
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from agent_harness.evaluation.study_versions import Publication, Trial
import registry as r
import analysis


ARMS = ("H0", "M")  # 仅正式题比较两个执行器，独立工单只评 H0。
Slot = tuple[str, str, str, int]  # 批次、题号、版本、轮次组成唯一执行位置，首试从 1 起。


def load_publication() -> tuple[Publication, dict[str, list[str]], dict[Slot, Trial]]:
    """核对公开公告后返回已解封数据、登记题单和回执索引。未结案、缺项或协议不符时拒绝生成。"""
    public, protocol = r.HERE / "published.json", r.HERE / "protocol.json"
    for path in (public, protocol):
        r.require(path.is_file() and path.resolve() == path and not path.is_symlink(), "缺少可信的公开文件")
    raw = r.read(public)
    # 封存期间仅检查公开状态与批次计数，不解析试次或读取题单、运行目录和控制标记。
    r.require(raw.get("state") == "complete" and raw.get("unsealed") is True, "实验未结案解封")
    batches = raw.get("batches", [])
    expected = {"formal": 72, "tickets": 12}
    r.require(len(batches) == 2 and {b["id"] for b in batches} == set(expected)
              and all(b["started"] == b["finished"] == expected[b["id"]] for b in batches)
              and raw.get("started") == 84, "两个批次尚未完整终结")
    r.require(raw.get("protocol") == r.digest(protocol), "公告与公开协议摘要不一致")
    cases = r.read(protocol)["cases"]
    formal, stable, tickets = cases["formal"], cases["stability"], cases["tickets"]
    r.require(len(formal) == len(set(formal)) == 28 and len(stable) == len(set(stable)) == 4
              and set(stable) <= set(formal) and len(tickets) == len(set(tickets)) == 12
              and not set(formal).intersection(tickets), "登记的题量或重复子集不符")
    try:
        data = Publication.model_validate(raw)
    except ValidationError:
        raise ValueError("公告字段不符合公开回执格式") from None
    for b in data.batches:
        required = (30, 28, 4, 3, set(ARMS)) if b.id == "formal" else (12, 12, 0, 1, {"H0"})
        r.require(b.kind == b.id and len(set(b.arms)) == len(b.arms)
                  and (b.planned, b.eligible, b.stable, b.repeats, set(b.arms)) == required, "批次登记不符")
    slots = {("formal", case, arm, n) for case in formal for arm in ARMS
             for n in ((1, 2, 3) if case in stable else (1,))}
    slots.update(("tickets", case, "H0", 1) for case in tickets)
    records = {(t.batch, t.case, t.arm, t.repeat): t for t in data.trials}
    r.require(len(data.trials) == len({t.report for t in data.trials}) == len(slots)
              and set(records) == slots, "回执重复、缺失或超出登记题单")
    r.require(all((not t.delivered or t.resolved) and (not t.resolved or t.valid) for t in data.trials)
              and sum(t.calls for t in data.trials) == data.calls, "质量判定或请求计数不一致")
    return data, cases, records


def ratio(count: int, total: int) -> str:
    """显示 count 命中数及 total 分母；没有可判数据时显示横线。"""
    return f"{count}/{total}" if total else "—"


def metric(label: str, a: int, b: int, total: int) -> str:
    """以相同的正整数 total 为分母，生成指标 label 的 H0 命中 a、M 命中 b 和百分点差。"""
    cells = []
    for arm, count in zip(ARMS, (a, b)):
        pct = count / total * 100
        cells.append(f'<td class="{arm}"><b>{ratio(count, total)}</b> <span>{pct:.1f}%</span>'
                     f'<i aria-hidden="true"><em style="width:{pct:.4f}%"></em></i></td>')
    delta = f"{(a - b) / total * 100:+.1f}" if a != b else "0.0"
    return f'<tr><th scope="row">{escape(label)}</th>{"".join(cells)}<td>{delta}</td></tr>'


def outcome(t: Trial) -> str:
    """从回执 t 独立区分无法评分、补丁未通过、仅补丁通过和正常交付，返回固定中文文案。"""
    if t.stop == "host_interrupted":
        return "主机中断，未评分"
    if not t.valid:
        return "不可判定"
    if t.delivered:
        return "正常交付"
    return "仅补丁通过" if t.resolved else "未通过"


def paired_summary(comparable: list[tuple[Trial, Trial]]) -> str:
    """从同题均可判定的首试 comparable 计算区间及用量差异，返回说明。缺少可比组时不推断效果。"""
    if not comparable:
        return ""
    rows = [(a.model_dump(), b.model_dump()) for a, b in comparable]
    diff = analysis.metrics.bootstrap(rows, "delivered")
    low, high = diff["interval_pp"]
    caution = "区间包含零，现有样本不足以确认稳定优势。" if low <= 0 <= high else ""
    text = (f'<p>同题配对的交付率差为 {diff["delta_pp"]:+.2f} 个百分点。'
            f'按题重采样 {analysis.metrics.DRAWS:,} 次，95% 区间为 {low:+.2f} 至 {high:+.2f} 个百分点。{caution}</p>')
    costs = [(a, b) for a, b in comparable if a.complete and b.complete]
    if not costs:
        return text
    amounts = [sum(t.tokens for t in group) for group in zip(*costs)]
    elapsed = [median(t.seconds for t in group) for group in zip(*costs)]
    return text + (f'<p>在用量也完整的 {len(costs)} 对中，H0 和 M 分别消耗 {amounts[0]:,} 和 '
                   f'{amounts[1]:,} token，执行耗时中位数分别为 {elapsed[0]:.1f} 和 {elapsed[1]:.1f} 秒。</p>')


def first_attempts(pairs: list[tuple[Trial, Trial]]) -> str:
    """按题单顺序接收正式首试 pairs，每对固定为 H0、M。返回全启动分母和可判配对两种结果。"""
    total = len(pairs)
    comparable = [(a, b) for a, b in pairs if a.valid and b.valid]
    scores, contrasts = [], []
    for key, label in (("delivered", "正常交付"), ("resolved", "官方补丁通过"),
                       ("valid", "质量可判"), ("complete", "用量完整")):
        scores.append(metric(label, sum(getattr(a, key) for a, _ in pairs),
                             sum(getattr(b, key) for _, b in pairs), total))
        if key in ("delivered", "resolved") and comparable:
            wins = sum(getattr(a, key) and not getattr(b, key) for a, b in comparable)
            losses = sum(not getattr(a, key) and getattr(b, key) for a, b in comparable)
            contrasts.append(f"{label} {wins} 胜、{losses} 负、{len(comparable) - wins - losses} 平")
    comparison = (f"双方均可判定的 {len(comparable)} 对中，H0 相对 M 的" + "，".join(contrasts)
                  if comparable else "没有双方均可判定的题目，无法计算配对胜负")
    rows = "".join(f"<tr><th scope='row'>{escape(a.case)}</th><td>{outcome(a)}</td><td>{outcome(b)}</td></tr>"
                   for a, b in pairs)
    lost = sum(t.stop == "host_interrupted" for pair in pairs for t in pair)
    note = f"<p>其中 {lost} 次因主机中断未评分。保留在首试分母中，配对胜负仅统计双方均可评分的题。</p>" if lost else ""
    return f"""
    <section><h2>正式首试</h2>
    <p>原定 30 题，28 题通过环境预检。每组以全部 28 次首试为分母，缺用量或评分无效的试次仍保留。</p>
    <table class="scores"><thead><tr><th>指标</th><th class="H0">H0</th><th class="M">M</th>
    <th>H0 − M<br>百分点</th></tr></thead><tbody>{''.join(scores)}</tbody></table>
    {note}<p class="result">{comparison}。</p>{paired_summary(comparable)}
    <details><summary>逐题查看首试结果</summary><table><thead><tr><th>题号</th><th>H0</th><th>M</th></tr></thead>
    <tbody>{rows}</tbody></table></details></section>"""


def stability(stable: list[str], records: dict[Slot, Trial]) -> str:
    """在 records 中为 stable 预选题按组核对三次有效性，返回按题计算的交付稳定性表。"""
    lines = []
    for arm in ARMS:
        triples = [[records["formal", case, arm, n] for n in (1, 2, 3)] for case in stable]
        valid = [trio for trio in triples if all(t.valid for t in trio)]
        once = sum(any(t.delivered for t in trio) for trio in valid)
        always = sum(all(t.delivered for t in trio) for trio in valid)
        lines.append(f'<tr><th scope="row" class="{arm}">{arm}</th><td>{ratio(len(valid), len(stable))}</td>'
                     f'<td>{ratio(once, len(valid))}</td><td>{ratio(always, len(valid))}</td></tr>')
    return f"""
    <section><h2>交付稳定性</h2>
    <p>4 道预选题各跑三轮，含首试。每组只统计三轮均可判定的题目。</p>
    <table><thead><tr><th>版本</th><th>三轮可判</th><th>至少交付一次</th><th>三轮均交付</th></tr></thead>
    <tbody>{''.join(lines)}</tbody></table></section>"""


def ticket_summary(tickets: list[Trial]) -> str:
    """仅汇总 tickets 中 H0 的独立工单，返回按全部工单计分的单独表格。"""
    cells = "".join(f"<td>{ratio(sum(getattr(t, field) for t in tickets), len(tickets))}</td>"
                    for field in ("delivered", "resolved", "valid", "complete"))
    lines = []
    for i, label in enumerate(analysis.CATEGORIES.values()):
        group = [t for t in tickets if (int(t.case[1:]) - 1) // 3 == i]
        lines.append(f"{escape(label)} {ratio(sum(t.delivered for t in group), len(group))}")
    return f"""
    <section><h2>独立工单</h2><p>12 道独立工单仅运行 H0，按工单验收计分，单独报告。</p>
    <table><thead><tr><th>版本</th><th>正常交付</th><th>验收通过</th><th>质量可判</th><th>用量完整</th></tr></thead>
    <tbody><tr><th scope="row" class="H0">H0</th>{cells}</tr></tbody></table>
    <p>{"，".join(lines)}。</p></section>"""


# 离线页面仅使用系统字体与内联样式。颜色标识执行器，百分比和分数始终保留为可读文字。
STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f4f7fa;color:#192e44;font:16px/1.65 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums}
main{max-width:960px;margin:auto;padding:40px 50px 32px;background:white}
header,nav{display:flex;align-items:center;gap:1rem;flex-wrap:wrap}
header{justify-content:space-between}
h1,h2,p{margin:0}h1{font-size:clamp(24px,4vw,34px)}h2{font-size:21px}
p,footer,summary,nav{font-size:14px;color:#485e73}p{margin:6px 0 12px}
a,summary{color:#155578;text-underline-offset:4px;cursor:pointer}
:focus-visible{outline:3px solid #be6e0a;outline-offset:4px}
section{padding:22px 0 26px;border-top:1px solid #d6dfe8}
table{width:100%;border-collapse:collapse;font-size:15px}
th,td{text-align:right;padding:10px 12px;overflow-wrap:anywhere}
th:first-child{text-align:left}thead{background:#f2f6fa;color:#425974;font-size:14px}
tbody tr+tr{border-top:1px solid #e1e8ee}
.H0{color:#00675f}.M{color:#60458e}
.scores{table-layout:fixed}.scores th:last-child{width:17%}
.scores td b{font-size:20px}.scores span{font-size:14px}i,em{display:block;height:5px;border-radius:2px}
i{background:#e8edf2;margin-top:5px}em{background:currentColor}
.result{margin:16px 0 8px;color:#192e44}details table{table-layout:fixed;margin-top:12px}
details th:first-child{width:48%}footer{border-top:1px solid #d6dfe8;padding-top:18px}
code{font-size:12px;overflow-wrap:anywhere}
@media(max-width:640px){main{padding:22px 14px}header{gap:6px}h1{font-size:clamp(21px,6.5vw,26px)}
th,td{padding:9px 4px;font-size:13px}.scores th:first-child{width:31%}.scores th:last-child{width:20%}
.scores td b{font-size:16px}.scores span{display:block;font-size:12px}section{padding:18px 0}}
@media print{main{padding:0}nav{display:none}table,tr,h2{break-inside:avoid}body{background:white}}
"""


def render() -> Path:
    """校验已公开的两份文件后原子生成本地 HTML，返回绝对路径。校验失败不写文件，不生成附件。"""
    data, cases, records = load_publication()
    pairs = [(records["formal", case, "H0", 1], records["formal", case, "M", 1]) for case in cases["formal"]]
    tickets = [records["tickets", case, "H0", 1] for case in cases["tickets"]]
    complete = sum(t.complete for t in data.trials)
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>AgentHarness 独立基线评测</title><style>{STYLE}</style></head>
<body><main><header><h1>AgentHarness 独立基线评测</h1>
<nav aria-label="导出公开结果">导出<a href="results.md" download target="_blank" rel="noopener">Markdown</a>
<a href="results.csv" download target="_blank" rel="noopener">CSV</a>
<a href="results.json" download target="_blank" rel="noopener">JSON</a></nav></header>
<p>H0 为 AgentHarness 冻结基线，M 为 mini-SWE-agent 2.4.6。正式成绩不含开发集。</p>
{first_attempts(pairs)}
{stability(cases["stability"], records)}
{ticket_summary(tickets)}
<footer>正常交付要求独立评分通过，且执行器按自身成功规则结束。<br>
请求模型 {escape(data.requested)}，共 {data.started} 次试验、{data.calls:,} 次模型请求，{complete} 次试验用量完整。
<br>协议 SHA-256 <code>{data.protocol}</code></footer></main></body></html>"""
    folder = r.ROOT / "output" / "baseline-v1"
    r.require(folder.resolve() == folder, "输出目录不可重定向")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "index.html"
    temp = NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False)
    pending = Path(temp.name)
    try:
        with temp:
            temp.write(page.encode("utf8"))
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    print(render())
