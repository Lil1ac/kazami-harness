import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router';
import { request, errorMessage } from '../api';
import { base } from './labData';
import { charge } from './evolution';
import {
  statuses,
  term,
  type Task,
  type Trial,
  type Comparison,
  type Analysis,
} from './reviewPolicy';

/** 把比例 n 转成一位小数的百分数，保留真实的零。 */
function percent(n: number) {
  return (n * 100).toFixed(1) + '%';
}

/** data 中的重复试次按独立工单折叠，不用总调用数替代覆盖范围。 */
export function Patterns({ data }: { data: Analysis }) {
  return (
    <details>
      <summary>失败模式 · {data.families} 个题族</summary>
      {data.clusters.map(
        /* 相同主题的不同代码侧分别列出。 */ (group) => (
          <div className="rr-pattern" key={[group.reason, group.topic, group.location].join('/')}>
            <strong>{group.reason}</strong>
            <span>
              {group.topic} · {group.location.replace('after/', '候选').replace('before/', '原版')}
            </span>
            <span>{group.families} 个题族</span>
          </div>
        ),
      )}
    </details>
  );
}

/** 单处标注或意见，行号落在相应版本的闭区间。 */
interface Finding {
  path: string; // 文件在对应代码侧的项目相对路径。
  side: string; // 原版或候选，决定行号参照。
  start: number; // 起始行号，从一开始。
  end: number; // 文件、侧和行号区间。
  text: string; // 该条意见或标准缺陷的原始说明。
  result: string; // 原文与复核结论。
}

/** 打开 task 的 row 时才读取该试次的逐条意见，title 区分两组；不会重新请求模型。 */
function Evidence({ task, row, title }: { task: string; row: Trial; title: string }) {
  const [open, setOpen] = useState(false);
  const evidence = useQuery({
    queryKey: ['lab', 'review-trial', task, row.slot],
    enabled: open,
    queryFn: /* 地址必须同时受任务和试次约束。 */ () =>
      request<{
        findings: Finding[]; // 当前试次的原始审阅意见。
        defects: Finding[]; // 意见与人工标注分别排列。
        decisions: { finding: number; defect: number; verdict: string; reason: string }[]; // 复核依据。
      }>(base + '/review-evolutions/' + task + '/trials/' + row.slot),
  });
  const m = row.metrics;
  const results: Record<string, string> = {
    false_positive: '误报',
    false_negative: '漏报',
    hit: '命中',
    pending: '未决',
    same: '同因',
    different: '不同因',
    unknown: '证据不足',
  };
  return (
    <div className="rr-evidence">
      <button aria-expanded={open} onClick={/* 展开当次已有证据。 */ () => setOpen(!open)}>
        {title} · 命中 {m.root_hits} · 漏报 {m.false_negatives} · 误报 {m.false_positives}
      </button>
      {!!row.signals.length && <p>{row.signals.join(' · ')}</p>}
      {open &&
        (evidence.error ? (
          <p role="alert">{errorMessage(evidence.error)}</p>
        ) : !evidence.data ? (
          <p>正在读取…</p>
        ) : (
          <>
            {(['findings', 'defects'] as const).map(
              /* 两类条目不能合成同一列表。 */ (key) => (
                <div key={key}>
                  <h4>{key === 'findings' ? '审阅意见' : '标准缺陷'}</h4>
                  {!evidence.data![key].length && <p>无</p>}
                  {evidence.data![key].map(
                    /* 保留原始行号供人工判断。 */ (v, i) => (
                      <p key={i}>
                        <strong>
                          #{i + 1} · {results[v.result]}
                        </strong>{' '}
                        · {v.path} {v.side === 'before' ? '原版' : '候选'} {v.start}–{v.end}
                        <br />
                        {v.text}
                      </p>
                    ),
                  )}
                </div>
              ),
            )}
            {evidence.data.decisions.map(
              /* 只对重叠关系给出独立判断。 */ (d) => (
                <p key={d.finding + '/' + d.defect}>
                  意见 #{d.finding + 1} 与缺陷 #{d.defect + 1} · {results[d.verdict]} · {d.reason}
                </p>
              ),
            )}
          </>
        ))}
    </div>
  );
}

/** 展示 task 的配对值 data，final 为真时比较初始版本，不将开发筛选视作正式结论。 */
function PairResults({ task, data, final }: { task: Task; data: Comparison; final: boolean }) {
  const { baseline: a, candidate: b } = data.totals;
  const baseline = final ? '初始基线' : '父策略';
  const values = [
    ['根因 F1', percent(a.f1), percent(b.f1)],
    ['精确率', percent(a.precision), percent(b.precision)],
    ['召回率', percent(a.recall), percent(b.recall)],
    ['位置 F1', percent(a.location_f1), percent(b.location_f1)],
    [
      '错误放行率',
      a.positives ? percent(a.missed_rate) : '—',
      b.positives ? percent(b.missed_rate) : '—',
    ],
    [
      '无缺陷误报率',
      a.negatives ? percent(a.false_alarm) : '—',
      b.negatives ? percent(b.false_alarm) : '—',
    ],
    [
      '未决意见 / 缺陷',
      a.pending_findings + ' / ' + a.pending_defects,
      b.pending_findings + ' / ' + b.pending_defects,
    ],
    ['调用次数', a.calls, b.calls],
    ['Token', a.tokens.toLocaleString(), b.tokens.toLocaleString()],
    ['耗时（秒）', (a.elapsed_ms / 1000).toFixed(1), (b.elapsed_ms / 1000).toFixed(1)],
    ['费用', charge(a.cost, task.usage?.unit ?? null), charge(b.cost, task.usage?.unit ?? null)],
  ];
  return (
    <>
      <p>
        {data.families} 个独立题族 · {a.positives} 次有缺陷 · {a.negatives} 次无缺陷
      </p>
      <div className="rr-metric">
        <b>指标</b>
        <b>{baseline}</b>
        <b>候选策略</b>
      </div>
      {values.map(
        /* 使用完全相同的指标顺序与小数精度。 */ ([name, left, right]) => (
          <div className="rr-metric" key={name}>
            <span>{name}</span>
            <span>{left}</span>
            <span>{right}</span>
          </div>
        ),
      )}
      <p>
        根因 F1 变化 {data.delta > 0 ? '+' : ''}
        {(data.delta * 100).toFixed(1)} 个百分点
        {data.interval
          ? ' · 按题族重采样的 95% 区间为 ' +
            data.interval.map(/* 统一换算到百分点。 */ (n) => (100 * n).toFixed(1)).join(' 至 ') +
            ' 个百分点'
          : ' · 题族不足，未估计区间'}
      </p>
      {data.interval && data.interval[0] <= 0 && data.interval[1] >= 0 && (
        <p>区间包含零，当前样本无法证明稳定提升。</p>
      )}
      <details>
        <summary>逐题核对 · {data.pairs.length} 对</summary>
        {data.pairs.map(
          /* 同一标注的重复运行按原编号逐对对照。 */ (pair) => (
            <section className="lab-entry" key={pair.baseline.slot}>
              <h3>
                {pair.title} · 第 {pair.repeat + 1} 次
              </h3>
              <div className="lab-columns">
                <Evidence task={task.id} row={pair.baseline} title={baseline} />
                <Evidence task={task.id} row={pair.candidate} title="候选" />
              </div>
            </section>
          ),
        )}
      </details>
    </>
  );
}

/** 读取 task 各代保留或淘汰原因，与最终验收分开展示。 */
export function ReviewResults({ task }: { task: Task }) {
  return (
    <>
      {task.rounds.map(
        /* 摘要保留每一代，展开后查看提议和失败模式。 */ (row) => (
          <details className="lab-panel" key={row.number}>
            <summary>
              第 {row.number} 代 · {row.proposal?.name || '无效提议'} · {statuses[row.status]}
              {row.comparison &&
                ' · 根因 F1 ' +
                  percent(row.comparison.totals.baseline.f1) +
                  ' → ' +
                  percent(row.comparison.totals.candidate.f1)}
            </summary>
            {row.proposal && <p>{row.proposal.hypothesis}</p>}
            <p>相对{row.parent ? '第 ' + row.parent + ' 代' : '初始基线'}</p>
            {Object.entries(row.changes || {}).map(
              /* 只展示改变的指令字段。 */ ([key, [from, to]]) => (
                <p key={key}>
                  <b>{term(key)}</b> · {term(from)} → {term(to)}
                </p>
              ),
            )}
            {row.analysis && <Patterns data={row.analysis} />}
            {row.reason && <strong>{row.reason}</strong>}
            {row.comparison && <PairResults task={task} data={row.comparison} final={false} />}
          </details>
        ),
      )}
      {task.final && (
        <section className="lab-panel">
          <h2>独立验收 · {statuses[task.final.status]}</h2>
          <p>初始基线与第 {task.best} 代</p>
          {task.final.reason && <strong>{task.final.reason}</strong>}
          {task.final.comparison && <PairResults task={task} data={task.final.comparison} final />}
        </section>
      )}
    </>
  );
}

/** 用 id 关联真实工单签发版本，仅统计当前页，人工处置不直接作为正确性标签。 */
export function UseHistory({ id }: { id: string }) {
  const [offset, move] = useState(0);
  const query = useQuery({
    queryKey: ['lab', 'review-adoption', id, offset],
    queryFn: /* 每页二十条，后台逐条核对可见性。 */ () =>
      request<{
        more: boolean; // 是否还有下一页可见记录。
        items: {
          issue: string; // 真实工单编号。
          run: string; // 被审阅的候选运行编号。
          at: string; // 审阅完成时间。
          model: string; // 实际响应的模型标识。
          epoch: number; // 实际请求和版本。
          findings: number; // 模型本次提出的意见数。
          resolved: number; // 已解决的意见线程数。
          dismissed: number; // 意见数及已处理的线程数。
          elapsed_ms: number; // 本次分析耗时，单位为毫秒。
          usage?: { total_tokens?: number }; // 等待耗时、实际回执。
        }[];
      }>(base + '/evolutions/' + id + '/impact?offset=' + offset),
  });
  return (
    <section className="lab-panel">
      <h2>实际工单审阅记录</h2>
      {query.error && <p role="alert">{errorMessage(query.error)}</p>}
      {query.data && !query.data.items.length && <p>尚无可见的审阅回执。</p>}
      {query.data?.items.map(
        /* 按原运行定位候选。 */ (r, i) => (
          <Link key={i} className="lab-list" to={'/issues/' + r.issue + '/review?run=' + r.run}>
            <strong>
              V{r.epoch} · {r.model}
            </strong>
            <span>
              {r.findings} 条意见 · 解决 {r.resolved} · 驳回 {r.dismissed}
            </span>
            <span>
              {r.usage?.total_tokens ?? '未知'} Token · {(r.elapsed_ms / 1000).toFixed(1)} 秒
            </span>
            <time>{new Date(r.at).toLocaleString()}</time>
          </Link>
        ),
      )}
      <div className="lab-row">
        {offset > 0 && <button onClick={/* 只移动页码。 */ () => move(offset - 20)}>上一页</button>}
        {query.data?.more && (
          <button onClick={/* 只有服务端确认还有可见条目才可向后。 */ () => move(offset + 20)}>
            下一页
          </button>
        )}
      </div>
    </section>
  );
}
