import { useState } from 'react';
import { Link, Navigate, useSearchParams } from 'react-router';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { useQuery } from '@tanstack/react-query';
import { request, errorMessage } from '../api';
import { steps, type CandidateFeedback } from './evolution';
import {
  base,
  page,
  label,
  states,
  modes,
  metrics,
  percent,
  useLabChange,
  type Trial,
  type Fact,
  type Step,
  type Batch,
  type Deviation,
} from './labData';

/** 显示 facts 的退出结论，隐藏检查只提供状态。 */
export function Checks({ facts }: { facts: Record<string, Fact> }) {
  return (
    <>
      {Object.entries(facts).map(
        /* 独立展示检查，绝不合并多个失败原因。 */ ([name, f]) => (
          <details key={name}>
            <summary>
              {name
                .replace(/(^|\/)regression$/, '$1回归')
                .replace(/(^|\/)hidden$/, '$1独立检查')
                .replace('check/', '公开验收 · ')}{' '}
              · <span data-ok={f.status === 'passed'}>{label(f.status)}</span> · {Math.round(f.ms)}{' '}
              ms {f.reason}
            </summary>
            {f.detail && <pre>{f.detail}</pre>}
          </details>
        ),
      )}
    </>
  );
}
const preparation: Record<string, string> = {
  applied: '已准备',
  over_budget: '输入超限，已跳过',
  version_changed: '版本变化，已跳过',
  no_changes: '没有写入记录，已跳过',
  tool_unavailable: '没有可用工具，已跳过',
}; // 准备步骤与向模型发出请求是两个独立事件。

/** 按运行内序号展示 events，prefix 用于跳转。准备步骤和实际发单分开记录，避免把跳过计作命中。 */
function Timeline({ events, prefix }: { events: Step[]; prefix: string }) {
  return (
    <ol className="lab-events">
      {events.map(
        /* 按原始序号及运行归属定位。 */ (e, i) => (
          <li id={prefix + '-' + e.seq + '-' + (e.run || '')} key={i}>
            <code>
              #{e.seq} · {e.ms} ms
            </code>{' '}
            <b>{e.stage}</b>{' '}
            {e.event === 'issue_guidance' && e.name && e.status ? (
              <span>
                第 {e.step} 步 · {steps[e.name] || e.name} · {preparation[e.status] || e.status}
                {e.digest && ' · ' + e.digest.slice(0, 8)}
              </span>
            ) : e.guidance_applied ? (
              <span>
                本次请求已使用策略
                {e.remaining_tools != null && ' · 剩余工具 ' + e.remaining_tools + ' 次'}
              </span>
            ) : (
              e.name || e.event
            )}{' '}
            {e.ok === false && <span data-ok="false">失败</span>}
            {e.conditions?.map(
              /* 区分首次缺失与消失。 */ (c) => (
                <span key={c.id} data-ok={c.exact}>
                  {' '}
                  {c.id} {c.exact ? '原文可见' : '未逐字匹配'}
                </span>
              ),
            )}
            {e.run && (
              <>
                {' '}
                <Link to={'/runs/' + e.run}>查看运行</Link>
              </>
            )}
          </li>
        ),
      )}
    </ol>
  );
}
/** 展示 deviations 并连接到当前试次 prefix 的原始阶段节点。 */
function Deviations({
  items,
  prefix,
  events,
}: {
  items: Deviation[];
  prefix: string;
  events: Step[];
}) {
  return (
    <>
      {items.map(
        /* 首个异常与后续观察分开。 */ (d, i) => {
          const step = events.find(
            /* 事件序号只在本轮有效。 */ (e) => e.seq === d.seq && (!d.run || e.run === d.run),
          );
          return (
            <p key={i} data-ok="false">
              {!i && '首处偏差 · '}
              {d.stage} · {d.reason}{' '}
              {step && (
                <a href={'#' + prefix + '-' + step.seq + '-' + (step.run || '')}>#{step.seq}</a>
              )}
            </p>
          );
        },
      )}
    </>
  );
}
/** 只在用户打开时读取 id 所属 row 证据。 */
function Evidence({ id, row }: { id: string; row: Trial }) {
  const q = useQuery({
    queryKey: ['lab', 'trial', id, row.run_id],
    queryFn: /* 关联身份由后端复核。 */ () =>
      request<Trial>(base + '/experiments/' + id + '/trials/' + row.run_id),
  });
  const t = q.data;
  if (q.error) return <p role="alert">{errorMessage(q.error)}</p>;
  if (!t) return <p>读取中…</p>;
  return (
    <div className="lab-panel">
      <h3>
        {t.strategy} · {t.title}
      </h3>
      <p>
        {t.valid ? '有效' : '不可评分'} · {Math.round(t.ms)} ms · {t.calls} 次请求 · {t.tokens}{' '}
        token
      </p>
      {t.query && (
        <>
          <p>
            查询 <code>{t.query}</code> · {t.matches} 处匹配
          </p>
          <p>标注 {t.targets?.join('、')}</p>
          {t.hits?.map(
            /* 逐条定位证据。 */ (h, i) => (
              <pre key={i}>
                {h.path}:{h.line_number}
                {'\n'}
                {h.line}
              </pre>
            ),
          )}
        </>
      )}
      {t.patch != null && (
        <div className="lab-row">
          {(
            [
              ['补丁', t.patch],
              ['目标', t.target],
              ['回归', t.regression],
              ['策略放行', t.allowed],
              ['独立判定', t.truth],
              ['完整交付', t.delivery],
            ] as const
          ).map(
            /* 仅显示可核实的结论。 */ ([k, v]) =>
              v != null && (
                <span key={k} data-ok={v}>
                  {k} {v ? '是' : '否'}
                </span>
              ),
          )}
        </div>
      )}
      {t.conditions?.map(
        /* 条件级证据。 */ (c) => (
          <p key={c.id} data-ok={c.pass}>
            {c.id} · {c.text} · {c.pass ? '通过' : '未通过'}
          </p>
        ),
      )}
      {t.attempts?.map(
        /* 可回看每次修复。 */ (a, i) => (
          <p key={a.run}>
            <Link to={'/runs/' + a.run}>
              第 {i + 1} 轮 · {label(a.status)}
            </Link>{' '}
            {a.failed.join('、')}
          </p>
        ),
      )}
      {t.reviews?.map(
        /* 审阅结果独立显示。 */ (r, i) => (
          <p key={i}>
            审阅 · {r.approve ? '通过' : '退回'} {r.findings.join('、')}
          </p>
        ),
      )}
      <Deviations items={t.deviations || []} events={t.trace?.events || []} prefix={row.run_id} />
      {t.checks && <Checks facts={t.checks} />}
      {t.blocks?.map(
        /* 同时展示改动和判断。 */ (b) => (
          <details key={b.file} open>
            <summary>{b.file}</summary>
            <pre>{b.diff}</pre>
          </details>
        ),
      )}
      {t.trace && <Timeline events={t.trace.events} prefix={row.run_id} />}
    </div>
  );
}
/** 从 batch 读取分母、不同实验轴、逐题输赢及有依据的指标，无效试次保留。 */
function Scores({ batch }: { batch: Batch }) {
  const { groups, pairs, failures } = batch.summary;
  const field = pairs[0].metric;
  const keys = Object.keys(metrics).filter(
    /* 没有标签时不显示分数。 */ (k) => groups.some(/* 任意一组有依据。 */ (g) => g[k] != null),
  );
  const [reason, set] = useState('');
  const [params, update] = useSearchParams();
  const selected = params.get('case'),
    round = Number(params.get('repeat') || 0);
  const slots = Array.from(
    new Set(batch.schedule.map(/* 所有已计划题目，包括未开始。 */ (s) => s.case_id)),
  );
  // 执行先后按种子平衡，阅读时按配置顺序固定左右位置。
  const positions = new Map(groups.map(/* 冻结协议中的列号。 */ (g, i) => [g.id, i]));
  const ordered = [...batch.trials].sort(
    /* 同一组始终放在相同列。 */ (a, b) =>
      (positions.get(a.strategy) ?? 0) - (positions.get(b.strategy) ?? 0),
  );
  const rows = ordered.filter(
    /* 一题一次的各组并列。 */ (t) => t.case_id === selected && t.repeat === round,
  );
  return (
    <>
      <h2>{metrics[field]}</h2>
      {batch.protocol.mode === 'agent' && (
        <p>
          独立解决要求隐藏目标与回归同时通过，完整交付还需正常结束并获放行。比率按有效试次计算。
        </p>
      )}
      <div className="lab-panel">
        {groups.map(
          /* 主指标按同一零点展示。 */ (g) => (
            <div className="lab-bar" key={g.id}>
              <strong>{g.id}</strong>
              {/* 未取得有效分母时不画零分，横线只占位，真实零分仍有完整刻度。 */}
              {typeof g[field] === 'number' ? (
                <meter min={0} max={1} aria-label={g.id + ' ' + metrics[field]} value={g[field]} />
              ) : (
                <span className="lab-unmeasured" aria-hidden />
              )}
              <strong>{percent(g[field])}</strong>
              <span>
                {g.valid}/{g.planned} 有效
              </span>
            </div>
          ),
        )}
        {batch.protocol.mode === 'agent' &&
          groups.map(
            /* 未运行和环境异常单列，不把缺少的观测填成失败。 */ (g) => (
              <p key={g.id}>
                {g.id}　解决 {g.solved}/{g.planned} · 交付 {g.delivered}/{g.planned} · 更改检查{' '}
                {g.changed_checks} · 不可评分 {g.invalid} · 未出结果 {g.pending}
              </p>
            ),
          )}
        <div className="lab-scroll">
          <table>
            <thead>
              <tr>
                <th>组</th>
                {keys.map(
                  /* 统一比较口径。 */ (k) => (
                    <th key={k}>{metrics[k]}</th>
                  ),
                )}
                {batch.protocol.mode !== 'search' && (
                  <>
                    <th>误放</th>
                    <th>误拒</th>
                  </>
                )}
                <th>无效</th>
                <th>P50 / P95 毫秒</th>
                <th>请求 / token</th>
              </tr>
            </thead>
            <tbody>
              {groups.map(
                /* 对所有试次给出成本。 */ (g) => (
                  <tr key={g.id}>
                    <th>{g.id}</th>
                    {keys.map(
                      /* 无分母显示空值。 */ (k) => (
                        <td key={k}>{percent(g[k])}</td>
                      ),
                    )}
                    {batch.protocol.mode !== 'search' && (
                      <>
                        <td>{g.missed}</td>
                        <td>{g.rejected}</td>
                      </>
                    )}
                    <td>{g.invalid}</td>
                    <td>
                      {g.p50 ?? '—'} / {g.p95 ?? '—'}
                    </td>
                    <td>
                      {g.calls} / {g.tokens}
                    </td>
                  </tr>
                ),
              )}
            </tbody>
          </table>
        </div>
        {groups.map(
          /* 展示执行阶段的平均开销。 */ (g) => (
            <p key={g.id}>
              {g.id}　
              {Object.entries({
                tool_ms: '工具',
                model_ms: '模型',
                first_write_ms: '首次写入',
                policy_ms: '策略检查',
                grading_ms: '独立检查',
              }).map(
                /* 有样本才显示。 */ ([k, n]) =>
                  g[k] != null && (
                    <span key={k}>
                      {n} {Math.round(Number(g[k]))} ms　
                    </span>
                  ),
              )}
              {batch.protocol.mode === 'agent' && (
                <>
                  费用 {g.cost_complete ? g.known_cost : '不完整'} · 每次完整交付{' '}
                  {g.per_success ?? '—'} {batch.ledger[0]?.unit}
                </>
              )}
            </p>
          ),
        )}
        {pairs.map(
          /* 先题内平均再配对重采样。 */ (p) => (
            <p key={p.a + '/' + p.b}>
              <b>
                {p.b} 相对 {p.a}
              </b>
              　{p.changes.map(label).join('、')} · {p.valid}/{p.planned} 完整配对 · 差值{' '}
              {percent(p.delta)} {p.ci && ' · 95% 区间 ' + p.ci.map(percent).join(' ~ ')}
              {p.changes.length > 1 && ' · 多变量，无法单独归因'}
            </p>
          ),
        )}
        {Object.values(batch.bindings).some(/* 标记固定样本。 */ (v) => v.builtin) && (
          <p>受控样本，仅解释当前题集。不能据此推断模型修复能力或人工节时。</p>
        )}
      </div>
      <div className="lab-row">
        <h2>同题对照</h2>
        <select
          aria-label="筛选偏差"
          value={reason}
          onChange={/* 按首处异常筛选。 */ (e) => set(e.target.value)}
        >
          <option value="">全部试次</option>
          {Object.entries(failures).map(
            /* 保留失败分母。 */ ([k, n]) => (
              <option value={k} key={k}>
                {k} · {n}
              </option>
            ),
          )}
        </select>
      </div>
      {slots.map(
        /* 将分组证据固定到页面地址。 */ (key) =>
          Array.from(
            { length: batch.protocol.repeats },
            /* 按各次重复定位。 */ (_, i) => {
              const members = ordered.filter(
                /* 同题同次。 */ (t) => t.case_id === key && t.repeat === i,
              );
              if (reason && !members.some(/* 单侧异常也保留另一侧。 */ (t) => t.failure === reason))
                return null;
              const active = key === selected && round === i;
              return (
                <div key={key + i}>
                  <button
                    className="lab-list"
                    aria-expanded={active}
                    onClick={
                      /* 只改变对照项。 */ () => {
                        const p = new URLSearchParams(params);
                        if (active) p.delete('case');
                        else p.set('case', key);
                        p.set('repeat', String(i));
                        update(p);
                      }
                    }
                  >
                    <strong>
                      {batch.bindings[key].title}
                      {batch.protocol.repeats > 1 ? ' · ' + (i + 1) : ''}
                    </strong>
                    {members.map(
                      /* 显示首处偏差。 */ (t) => (
                        <span data-ok={t.valid && !t.failure} key={t.strategy}>
                          {t.strategy} ·{' '}
                          {t.failure || (t.recall != null ? percent(t.recall) : '无异常')}
                        </span>
                      ),
                    )}
                    <span>
                      {members.length}/{groups.length} {active ? '收起' : '展开'}
                    </span>
                  </button>
                  {active && (
                    <div className="lab-columns">
                      {rows.map(
                        /* 并列呈现独立详情。 */ (row) => (
                          <Evidence key={row.run_id} id={batch.id} row={row} />
                        ),
                      )}
                    </div>
                  )}
                </div>
              );
            },
          ),
      )}
    </>
  );
}

/** 读取批次 id 的预览、运行进度和已核对结果。所有控制动作使用同一个协议指纹。 */
export function Report({ id }: { id: string }) {
  const [params] = useSearchParams();
  const trial = params.get('trial'); // 从失败簇定位到的具体试次，禁止跨批次跳转。
  const change = useLabChange(),
    url = '/experiments/' + id;
  const q = useQuery({
    queryKey: ['lab', 'batch', id],
    queryFn: /* 刷新不会开始实验。 */ () => request<Batch>(base + url),
    refetchInterval: /* 终态不再轮询。 */ (x) =>
      ['running', 'queued'].includes(x.state.data?.status || '') ? 1000 : false,
  });
  const b = q.data;
  if (q.error) return <p role="alert">{errorMessage(q.error)}</p>;
  if (!b) return <p>读取协议…</p>;
  if (trial) {
    const row = b.trials.find(/* 必须属于当前批次，才可请求试次证据。 */ (value) => value.run_id === trial);
    return (
      <>
        <div className="lab-row">
          <h2>{b.protocol.name}</h2>
          <Link to={page + 'report&id=' + id}>查看完整实验</Link>
          {b.evolution_id && <Link to={page + 'evolution&id=' + b.evolution_id}>返回自进化任务</Link>}
        </div>
        {row ? <Evidence id={id} row={row} /> : <p role="alert">此批次中没有对应的运行记录。</p>}
      </>
    );
  }
  const p = b.protocol,
    active = ['running', 'queued'].includes(b.status);
  const online = p.mode === 'agent';
  const budget = online
    ? p.max_model_calls +
      ' 次请求 · ' +
      p.max_known_tokens +
      ' token · ' +
      (p.max_cost_cents
        ? p.max_cost_cents + ' 美分'
        : p.max_cost_credits
          ? p.max_cost_credits + ' 积分'
          : '未设金额上限')
    : '0 次模型调用';
  /** 执行 action 前再次显示实际授权范围。 */
  function command(action: string) {
    if (!b) return;
    const begin = ['start', 'resume'].includes(action);
    if (
      begin &&
      online &&
      !window.confirm(
        '将向已配置的模型服务发送公开题面与源码片段，可能产生费用。' + budget + '。确认启动？',
      )
    )
      return;
    if (
      begin &&
      !online &&
      p.mode === 'validation' &&
      !window.confirm('确认在临时副本中执行候选代码和登记检查？')
    )
      return;
    if (action === 'cancel' && !window.confirm('终止该批次并保留已完成试次？')) return;
    change.mutate({ path: url, body: { action, digest: b.digest, confirmed: begin } });
  }
  return (
    <>
      <div className="lab-row">
        <h2>{p.name}</h2>
        <span>
          {states[b.status]} · {b.trials.length}/{b.schedule.length}
        </span>
        {b.job && <Link to={'/jobs/' + b.job}>队列记录</Link>}
        {b.evolution_id && (
          <Link to={'/evaluations?lab=evolution&id=' + b.evolution_id}>返回自进化任务</Link>
        )}
        {!b.evolution_id && ['ready', 'paused'].includes(b.status) && (
          <button
            className="lab-main"
            disabled={change.isPending}
            onClick={/* 接纳当前协议。 */ () => command(b.status === 'ready' ? 'start' : 'resume')}
          >
            {b.status === 'ready' ? '启动实验' : '继续实验'}
          </button>
        )}
        {!b.evolution_id && active && (
          <button
            disabled={!!b.control || change.isPending}
            onClick={/* 本次结束后暂停。 */ () => command('pause')}
          >
            暂停
          </button>
        )}
        {!b.evolution_id &&
          ['ready', 'paused', 'running', 'queued', 'blocked'].includes(b.status) && (
            <button
              disabled={change.isPending || b.control === 'cancel'}
              onClick={/* 不回滚已完成试次。 */ () => command('cancel')}
            >
              取消批次
            </button>
          )}
      </div>
      <p>
        {modes[p.mode]} · {p.split === 'dev' ? '开发集' : '测试集'} · 每题 {p.repeats} 次 · 种子{' '}
        {p.seed} ·{' '}
        {b.evolution_id
          ? '本批次执行 ' + Math.round(b.seconds) + ' 秒，计入自进化总预算'
          : Math.round(b.seconds) + ' / ' + p.max_seconds + ' 秒 · ' + budget}
      </p>
      {b.control && <p role="status">当前试次完成后{b.control === 'cancel' ? '取消' : '暂停'}</p>}
      {b.reason && <p role="alert">{label(b.reason)}</p>}
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      <div className="lab-panel">
        {p.groups.map(
          /* 冻结前核对模型和实际策略。 */ (g) => (
            <p key={g.id}>
              <b>{g.id}</b>　{label(p.mode === 'validation' ? g.validation : b.plans[g.id].service)}{' '}
              {online &&
                [
                  b.plans[g.id].provider,
                  b.plans[g.id].model,
                  label(g.workflow),
                  label(g.validation),
                  label(g.context_policy),
                  '审阅' + (g.review === 'model' ? '模型' : label(g.review)),
                  g.repair && '返修',
                  g.memory && '冻结历史',
                  g.collaboration && '只读委派',
                  g.guidance && '工单策略 · ' + g.guidance.steps.length + ' 步',
                ]
                  .filter(Boolean)
                  .join(' · ')}
            </p>
          ),
        )}
        <details>
          <summary>冻结版本与执行顺序</summary>
          <p>协议 {b.digest}</p>
          <p>环境 {b.environment}</p>
          {Object.values(b.bindings).map(
            /* 可逐题核对。 */ (v) => (
              <p key={v.revision}>
                {v.title} · {v.base}
                <br />
                版本 {v.revision}
                <br />
                预检 {v.certificate}
              </p>
            ),
          )}
          <ol>
            {b.schedule.map(
              /* 按实际发单顺序。 */ (s) => (
                <li key={s.run_id}>
                  {b.bindings[s.case_id].title} · {s.strategy} · 第 {s.repeat + 1} 次
                </li>
              ),
            )}
          </ol>
        </details>
        {!!b.ledger.length && (
          <details>
            <summary>请求账本 · {b.ledger.length}</summary>
            {b.ledger.map(
              /* 不给未知费用补零。 */ (r, i) => (
                <p key={i}>
                  {r.run_id.slice(0, 8)} · {r.purpose} · {label(r.status)} · {r.tokens ?? '未知'}{' '}
                  token · {r.charge ?? '预留 ' + r.reserve} {r.unit || '未计价'}
                </p>
              ),
            )}
          </details>
        )}
      </div>
      {b.status !== 'ready' && (
        <>
          <Scores batch={b} />
          <div className="lab-row">
            <strong>脱敏导出</strong>
            {['md', 'csv', 'json'].map(
              /* 经同源下载受控字段。 */ (f) => (
                <a key={f} download href={base + url + '/download/' + f}>
                  {f.toUpperCase()}
                </a>
              ),
            )}
          </div>
        </>
      )}
    </>
  );
}

/** 实际工单的已有候选、事件与采纳记录。 */
interface HistoryData {
  unavailable: {
    ordinal: number; // 已接纳的轮次，从 1 起。
    job: string; // 作业编号，可查看排队或早期失败原因。
    status: string; // 尚无运行清单的作业状态。
    error?: string | null; // 失败原因，等待调度时为空。
  }[]; // 不计作运行或失败样本。
  runs: {
    ordinal: number; // 工单原始轮次，保留未创建清单造成的空档。
    // 候选对应的历史运行。
    run: string; // 关联实际运行编号。
    revision: number; // 绑定的需求修订号或题目内容摘要。
    repair: boolean; // 此轮是否由已确认的返修请求产生。
    feedback?: CandidateFeedback; // 纳入或排除复盘的分类与依据。
    strategy?: { epoch: number; evolution: string; digest: string } | null; // 签发版本与实际触发分别读取。
    decision?: string; // 维护者实际决定。
    adopted?: boolean; // 存在已应用的集成回执。
    trace: { events: Step[] }; // 与实际运行关联的阶段轨迹。
    deviations: Deviation[]; // 按发生顺序记录的偏差。
    ci: { name: string; target: string; state: string; attempt: number }[]; // 关联提交的历史检查尝试。
  }[];
  comments: number; // 讨论线程总数。
  questions: number; // 因提问进入等待状态的次数。
  repairs: number; // 工单下已发起的返修次数。
  approvals: number; // 实际批准的候选数。
  takeovers: number; // 人工接手次数。
}
/** 托管节点只挂载单张工单的复盘，未指定具体工单时返回列表，不加载实验配置和制题表单。 */
export function NodeHistory() {
  const [params] = useSearchParams();
  if (params.get('lab') !== 'history' || !params.get('issue')) return <Navigate to="/issues" replace />;
  return <section className="evaluations lab"><History params={params} /></section>;
}

/** 从 params 的工单标识读取宿主已保存的历史，不向代码托管平台发起请求。 */
export function History({ params }: { params: URLSearchParams }) {
  const key = params.get('issue');
  const node = useWorkerNode();
  const q = useQuery({
    queryKey: ['lab', 'history', key],
    queryFn: /* 读取运行时间线。 */ () => request<HistoryData>(base + '/issues/' + key),
  });
  const data = q.data;
  if (q.error) return <p role="alert">{errorMessage(q.error)}</p>;
  if (!data) return <p>读取历史…</p>;
  return (
    <>
      <div className="lab-row">
        <h2>工单复盘</h2>
        {!node && data.runs.some(/* 只有明确的失败信号才引导进入来源核对。 */ row => row.feedback?.kind === 'failure') &&
          <Link to={page + 'evolution&issue=' + key}>用失败记录改进策略</Link>}
        <Link to={'/issues/' + key}>返回工单</Link>
      </div>
      <p>
        {data.runs.length} 次运行 · 提问 {data.questions} · 讨论 {data.comments} · 返修{' '}
        {data.repairs} · 批准 {data.approvals} · 接手 {data.takeovers}
      </p>
      {data.unavailable.map(/* 未生成运行清单的作业只提供调度入口。 */ row =>
        <p key={row.job}>
          <Link to={'/jobs/' + row.job}>第 {row.ordinal} 轮 · {row.status === 'queued' ? '排队中' :
            row.status === 'preparing' ? '准备中' : '无运行记录'}</Link>
          {row.error && <span> · {row.error}</span>}
        </p>)}
      {data.runs.map(
        /* 分别呈现本地和历史 CI 结论。 */ r => (
          <article className="lab-panel" key={r.run}>
            <div className="lab-row">
              <strong>
                第 {r.ordinal} 轮 · 需求 v{r.revision}
              </strong>
              <span>
                {r.decision ? label(r.decision) : '未决定'} · {r.adopted ? '已采纳' : '未采纳'}
              </span>
              <Link to={'/runs/' + r.run}>查看运行</Link>
              {!node && <Link
                to={
                  page +
                  'edit&issue=' +
                  key +
                  '&run=' +
                  r.run +
                  '&project=' +
                  encodeURIComponent(params.get('project') || '')
                }
              >
                保存为评测题
              </Link>}
            </div>
            {r.feedback && <div className="lab-row">
              <span>{r.feedback.kind === 'excluded' ? '未纳入 · ' + r.feedback.reason :
                r.feedback.kind === 'success' ? '行为验收通过' : r.feedback.tags.join(' · ')}</span>
              {r.strategy && node && <span>策略 v{r.strategy.epoch} · {r.feedback.calls ? `实际使用 ${r.feedback.triggered} / ${r.feedback.calls} 次` : '触发情况未知'}</span>}
              {r.strategy && !node && <Link to={page + 'evolution&id=' + r.strategy.evolution}>
                策略 v{r.strategy.epoch} · {r.feedback.calls ? `实际使用 ${r.feedback.triggered} / ${r.feedback.calls} 次` : '触发情况未知'}
              </Link>}
              {r.feedback.tokens != null && <span>{r.feedback.tokens.toLocaleString('zh-CN')} token</span>}
            </div>}
            <Deviations items={r.deviations} events={r.trace.events} prefix={r.run} />
            {r.ci.map(
              /* 同一检查保留重试编号和提交。 */ (c, j) => (
                <p key={j}>
                  CI · {c.target.slice(0, 9)} · {c.name} · {c.state} · #{c.attempt}
                </p>
              ),
            )}
            <Timeline events={r.trace.events} prefix={r.run} />
          </article>
        ),
      )}
    </>
  );
}
