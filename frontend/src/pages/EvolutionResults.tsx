import { Link } from 'react-router';
import { CheckCircleOutlined, ClockCircleOutlined, MinusCircleOutlined } from '@ant-design/icons';
import {
  charge,
  steps,
  triggerText,
  type Evolution,
  type Generation,
  type ProposalCheck,
  type Strategy,
} from './evolution';
import { page, states } from './labData';
import { EvolutionPatterns } from './EvolutionPatterns';

const outcomes: Record<string, string> = {
  screened: '已入选试验',
  testing: '配对中',
  kept: '保留',
  discarded: '淘汰',
  invalid: '不可比较',
}; // 开发结果和正式准入使用不同文案。

const checkLabels: Record<ProposalCheck['code'], string> = {
  ok: '校验通过',
  truncated: '输出被截断',
  tool_calls: '包含工具调用',
  incomplete: '响应不完整',
  empty: '响应为空',
  too_long: '输出过长',
  invalid_json: '返回的 JSON 格式错误',
  invalid_schema: '字段校验失败',
}; // 仅显示固定文案，模型的失败响应不参与渲染。

/** 将同一代的 checks 合并为一行，首次即通过时省略，纠错成功也保留首次失败原因。 */
function ProposalChecks({ checks }: { checks: ProposalCheck[] }) {
  if (!checks.length || checks[0].code === 'ok') return null;
  return (
    <p className={checks.at(-1)?.code === 'ok' ? 'evo-muted' : 'evo-warn'}>
      {checks
        .map(
          /* 字段路径已经过宿主白名单过滤，不显示字段值。 */ ({ code, fields }, index) =>
            (index ? '纠错后' : '首次提议') +
            checkLabels[code] +
            (fields.length ? '（' + fields.join('、') + '）' : ''),
        )
        .join('，')}
    </p>
  );
}

/** 逐行对照 before 和 after，触发条件或步骤删减也必须能看见。 */
function Changes({ before, after }: { before: Strategy | null; after: Strategy }) {
  /** 把策略 value 展开成触发语义和实际发送的建议，缺省版本无额外步骤。 */
  function describe(value: Strategy | null) {
    if (!value) return ['默认工单流程'];
    return [
      triggerText(value),
      ...value.steps.map(/* 保留动作与建议原文。 */ (s) => steps[s.action] + ' · ' + s.text),
    ];
  }
  const original = describe(before);
  const current = describe(after);
  return (
    <dl className="evo-diff">
      {Array.from(
        { length: Math.max(original.length, current.length) },
        /* 并排核对同一步骤。 */ (_, i) => (
          <div key={i}>
            <dt>{i ? '步骤 ' + i : '触发条件'}</dt>
            <dd>
              {original[i] && current[i] !== original[i] && <del>{original[i]}</del>}
              {current[i] &&
                (current[i] === original[i] ? <span>{current[i]}</span> : <ins>{current[i]}</ins>)}
            </dd>
          </div>
        ),
      )}
    </dl>
  );
}

/** row 对应一次提议，before 是父版本，best 表示当前最优。status 说明未完成的配对是否仍在运行。 */
function Round({
  row,
  before,
  best,
  status,
}: {
  row: Generation;
  before: Strategy | null;
  best: boolean;
  status: string;
}) {
  const { feedback, replay, proposal, analysis } = row;
  const target = analysis.clusters.find(
    /* 每代以当时的簇为准。 */ (cluster) => cluster.id === analysis.target,
  );
  const kept = row.status === 'kept';
  const interrupted =
    ['testing', 'screened'].includes(row.status) && !['queued', 'running'].includes(status);
  return (
    <li
      className={'evo-round ' + (kept ? 'is-kept' : row.status === 'testing' ? 'is-testing' : '')}
    >
      <span className="evo-mark" aria-hidden>
        {kept ? (
          <CheckCircleOutlined />
        ) : row.status === 'testing' ? (
          <ClockCircleOutlined />
        ) : (
          <MinusCircleOutlined />
        )}
      </span>
      <div className="lab-row">
        <h3>
          第 {row.number} 代　{proposal?.name ?? '无有效提议'}
        </h3>
        <strong>
          {interrupted
            ? states[status]
              ? '配对' + states[status]
              : '配对未完成'
            : outcomes[row.status]}
          {best ? ' · 当前最优' : ''}
        </strong>
        {row.batch_id && (
          <Link className="lab-push" to={page + 'report&id=' + row.batch_id}>
            开发配对
          </Link>
        )}
      </div>
      {target && (
        <p>
          本代目标 · {target.id} {target.label}
        </p>
      )}
      <ProposalChecks checks={row.diagnostics} />
      {row.reason && <p>{row.reason}</p>}
      {feedback && (
        <div className="evo-metrics">
          <span>
            交付 {feedback.totals.baseline.delivery} → {feedback.totals.candidate.delivery}
          </span>
          <span>实际触发 {feedback.triggered} 次</span>
          <span>触发后新增 {feedback.improved} 次交付</span>
          <span className={feedback.losses ? 'evo-warn' : ''}>退化 {feedback.losses} 对</span>
        </div>
      )}
      {replay && (
        <div className="evo-metrics">
          <span>历史回放</span>
          {target && (
            <span>
              目标簇命中 {replay.target_hits} / {replay.target_runs}
            </span>
          )}
          <span>
            失败轨迹命中 {replay.failed_hits} / {replay.failed}
          </span>
          <span>
            成功轨迹触发{' '}
            {replay.runs > replay.failed
              ? replay.other_hits + ' / ' + (replay.runs - replay.failed)
              : '无样本'}
          </span>
        </div>
      )}
      <EvolutionPatterns analysis={analysis} />
      {proposal && (
        <details>
          <summary>相对{row.parent ? '第 ' + row.parent + ' 代' : '初始基线'}的变化</summary>
          <p>{proposal.hypothesis}</p>
          <Changes before={before} after={proposal.strategy} />
        </details>
      )}
    </li>
  );
}

/** 以 item 的原始项目版本为对照，逐项展示独立验收及不满足启用条件的原因。 */
function FinalResult({ item }: { item: Evolution }) {
  const result = item.comparison;
  const policy = item.rounds[item.best - 1]?.proposal?.strategy;
  if (!result || !item.final || !item.plan || !policy) return null;
  const { baseline, candidate } = result.totals;
  const titles = item.plan.bindings.test;
  const measures = {
    delivery: '完整交付',
    truth: '补丁正确',
    regression: '回归通过',
    calls: '模型请求',
    tokens: 'Token',
  };
  return (
    <section className="lab-panel">
      <div className="lab-row">
        <h3>独立验收</h3>
        {result.eligible && <strong className="evo-good">通过</strong>}
        <Link className="lab-push" to={page + 'report&id=' + item.final.batch_id}>
          验收报告
        </Link>
      </div>
      {result.reasons.map(
        /* 采用资格完全取自服务端。 */ (reason) => (
          <p className="evo-warn" key={reason}>
            {reason}
          </p>
        ),
      )}
      {baseline && candidate && (
        <>
          <p>
            完成 {result.pairs.length} 对，策略实际触发 {result.triggered} 次，其中新增交付{' '}
            {result.improved} 次。
          </p>
          <div className="lab-scroll">
            <table aria-label="最终策略与初始基线">
              <thead>
                <tr>
                  <th scope="col">版本</th>
                  {Object.values(measures).map(
                    /* 指标列。 */ (name) => (
                      <th scope="col" key={name}>
                        {name}
                      </th>
                    ),
                  )}
                  {result.unit && <th scope="col">计费</th>}
                </tr>
              </thead>
              <tbody>
                {[baseline, candidate].map(
                  /* 逐组列出可对账的总数。 */ (group, i) => (
                    <tr key={i}>
                      <th scope="row">{i ? '第 ' + item.best + ' 代' : '初始基线'}</th>
                      {(Object.keys(measures) as (keyof typeof measures)[]).map(
                        /* 数值按本地习惯分组。 */ (m) => (
                          <td key={m}>{group[m].toLocaleString()}</td>
                        ),
                      )}
                      {result.unit && <td>{charge(group.cost, result.unit)}</td>}
                    </tr>
                  ),
                )}
              </tbody>
            </table>
          </div>
          <details>
            <summary>逐题交付与退化</summary>
            {result.pairs.map(
              /* 以同题同次为一对，触发不代表成功。 */ (pair) => (
                <div key={pair.candidate.run_id} className="lab-row">
                  <Link
                    to={
                      page +
                      'report&id=' +
                      item.final?.batch_id +
                      '&case=' +
                      encodeURIComponent(pair.case_id) +
                      '&repeat=' +
                      pair.repeat
                    }
                  >
                    {titles[pair.case_id]?.title ?? pair.case_id}
                  </Link>
                  <span>第 {pair.repeat + 1} 次</span>
                  <span>
                    {pair.baseline.delivery ? '已交付' : '未交付'} →{' '}
                    {pair.candidate.delivery ? '已交付' : '未交付'}
                  </span>
                  <span>{pair.triggered ? '已触发' : '未触发'}</span>
                  {pair.loss && <strong className="evo-warn">退化</strong>}
                </div>
              ),
            )}
          </details>
        </>
      )}
      <h3>第 {item.best} 代与初始基线的差异</h3>
      <Changes before={item.plan.baseline} after={policy} />
    </section>
  );
}

/** 统一渲染 item 的代际链条和最终对照。每代回溯实际父版本，不把刚淘汰的版本当成基线。 */
export function EvolutionResults({ item }: { item: Evolution }) {
  const plan = item.plan;
  if (!plan || (!item.rounds.length && !item.draft)) return null;
  return (
    <>
      <section className="lab-panel">
        <div className="lab-row">
          <h3>开发集试验</h3>
          <span>{item.stop}</span>
        </div>
        <ol className="evo-line">
          {item.rounds.map(
            /* 使用保存的父代编号，可能跨过一轮或多轮淘汰。 */ (row) => (
              <Round
                key={row.number}
                row={row}
                status={item.status}
                best={row.number === item.best}
                before={
                  row.parent
                    ? (item.rounds[row.parent - 1]?.proposal?.strategy ?? null)
                    : plan.baseline
                }
              />
            ),
          )}
          {item.draft && (
            <li className="evo-round">
              <h3>
                第 {item.rounds.length + 1} 代　
                {item.stage === 'generate' ? '纠错尚未完成' : '等待初筛'}
              </h3>
              <ProposalChecks checks={item.draft.diagnostics} />
            </li>
          )}
        </ol>
      </section>
      <FinalResult item={item} />
    </>
  );
}
