import type { ReactNode } from 'react';
import { base, label, percent, states } from './labData';
import { charge, type Study } from './evolution';

const arms = {
  A: '固定基线',
  C: '聚类自进化',
}; // 研究分组，与项目任务的父子版本评测分开统计。

/** 将计数 value 按分母 total 换算成百分比，保留原始计数，无样本不算零分。 */
function rate(value: number, total: number) {
  return total ? percent(value / total) + '（' + value + '/' + total + '）' : '—';
}

/** 将总量 value 除以 total（默认 1 表示合计），四舍五入至两位小数，无交付时留空。 */
function amount(value: number, total = 1) {
  return total ? (value / total).toLocaleString('zh-CN', { maximumFractionDigits: 2 }) : '—';
}

/** 将后端冻结的百万分之一点 value 换算为点，可传入分母 total 计算平均费用。 */
function cost(value: number | null, total = 1) {
  if (value === null) return '未计价';
  return total ? charge(value / total, 'microcredits') : '—';
}

/** 每行按同一口径计算 A 和 C 的值，表头与指标共用公告中的分组顺序。 */
type Metric = [name: string, read: (group: Study['groups'][number]) => ReactNode];

const quality: Metric[] = [
  ['完整交付率', /* 留出集主指标。 */ (g) => <b>{rate(g.delivered, g.n)}</b>],
  ['补丁正确率', /* 依据独立评分。 */ (g) => rate(g.correct, g.n)],
  ['正确补丁中未交付', /* 分母限定为正确补丁。 */ (g) => rate(g.undelivered, g.correct)],
  ['策略触发率', /* 沿用基线时没有附加策略。 */ (g) => (g.policy ? rate(g.triggered, g.n) : '—')],
  [
    '较 A 退化题数',
    /* 交付、补丁或回归任一项退步，同题只计一次。 */ (g) =>
      g.id === 'A' ? '—' : <span className={g.losses ? 'evo-warn' : ''}>{g.losses}</span>,
  ],
];

/** 留出和开发成本分列，失败试次消耗也计入单次成功成本。 */
const resources: Metric[] = [
  [
    '策略摘要',
    /* 版本摘要仅供核对，空值表示初始基线。 */ (g) =>
      g.policy ? <code title={g.policy}>{g.policy.slice(0, 10)}</code> : '初始基线',
  ],
  ['留出请求', /* 留出阶段合计。 */ (g) => amount(g.calls)],
  ['留出 Token', /* 包括所有未交付题。 */ (g) => amount(g.tokens)],
  ['留出耗时（秒）', /* 同组全题累计时长。 */ (g) => amount(g.seconds)],
  ['留出费用', /* 本组总费用。 */ (g) => cost(g.cost)],
  ['请求 / 题', /* 每道留出题均值。 */ (g) => amount(g.calls, g.n)],
  ['Token / 题', /* 每道留出题均值。 */ (g) => amount(g.tokens, g.n)],
  ['秒 / 题', /* 每道留出题均值。 */ (g) => amount(g.seconds, g.n)],
  ['费用 / 题', /* 每道留出题均值。 */ (g) => cost(g.cost, g.n)],
  ['Token / 交付', /* 总 Token 除以完整交付数。 */ (g) => amount(g.tokens, g.delivered)],
  ['费用 / 交付', /* 留出总费用摊入完整交付数。 */ (g) => cost(g.cost, g.delivered)],
  ['开发请求', /* 包含策略提议。 */ (g) => amount(g.development_calls)],
  ['开发 Token', /* 只计开发阶段。 */ (g) => amount(g.development_tokens)],
  ['开发费用', /* 初始基线只计入 A。 */ (g) => cost(g.development_cost)],
];

/** 用标题 title 标识表格，按 metrics 逐行展示冻结的 groups，两列可直接比较。 */
function GroupTable({
  title,
  groups,
  metrics,
}: {
  title: string;
  groups: Study['groups'];
  metrics: Metric[];
}) {
  return (
    <div className="lab-scroll">
      <table aria-label={title}>
        <thead>
          <tr>
            <th scope="col">指标</th>
            {groups.map(
              /* 按宿主核验的 A、C 顺序排列。 */ ({ id }) => (
                <th key={id} scope="col">
                  {id} · {arms[id]}
                </th>
              ),
            )}
          </tr>
        </thead>
        <tbody>
          {metrics.map(
            /* 每项只占一行，防止两个分组读取不同指标。 */ ([name, read]) => (
              <tr key={name}>
                <th scope="row">{name}</th>
                {groups.map(
                  /* 根据字段单位与实际分母换算。 */ (group) => (
                    <td key={group.id}>{read(group)}</td>
                  ),
                )}
              </tr>
            ),
          )}
        </tbody>
      </table>
    </div>
  );
}

/** 按百分点展示后台已换算的配对差值 value，避免重复乘以 100。 */
function points(value: number) {
  return (value > 0 ? '+' : '') + value.toFixed(2);
}

/** 对复用中断试次的已核验配对 cases 排除首题整对，展示敏感性分析，不改变主表和准入结果。 */
function RecoveryNote({ cases }: { cases: Study['cases'] }) {
  const remaining = cases.slice(1);
  const difference = remaining.reduce(
    /* 每对仅统计 C 相对 A 的交付增减。 */ (total, pair) => total + Number(pair.C) - Number(pair.A),
    0,
  );
  return (
    <p className="evo-warn">
      首题 A 在协议修订前中断。复用该试次时只补评补丁，无法确认完整交付，按未交付计。
      敏感性分析排除首题整对后，剩余 {remaining.length} 对的完整交付率差值（C-A）为{' '}
      {points((100 * difference) / remaining.length)} 个百分点。
    </p>
  );
}

/** 展示研究 study 的汇总数据、同题增减与高级指标。只有全部完成的留出集可展开结果。 */
function StudyResults({ study }: { study: Study }) {
  const [baseline, candidate] = study.groups; // 结案公告已在服务端核对两组和顺序。
  return (
    <>
      <h3>留出集结果</h3>
      <GroupTable title="A/C 留出集结果" groups={study.groups} metrics={quality} />
      <p className="evo-decision">
        <b className={candidate.eligible ? 'evo-good' : 'evo-warn'}>
          C 组{candidate.eligible ? '符合准入条件' : '未通过准入'}
        </b>{' '}
        {candidate.reasons.join(' ')}
      </p>

      <h3>完整交付率差异</h3>
      <div className="lab-scroll">
        <table aria-label="完整交付率配对比较">
          <thead>
            <tr>
              <th scope="col">比较</th>
              <th scope="col">新增 / 退化</th>
              <th scope="col">差值（百分点）</th>
              <th scope="col">95% 配对 Bootstrap 区间（百分点）</th>
              <th scope="col">双侧精确 McNemar p 值</th>
            </tr>
          </thead>
          <tbody>
            {study.contrasts.map(
              /* 同一题中只对新增与退化计数；区间跨零时不作稳定提升的判断。 */ (c) => (
                <tr key={c.name}>
                  <th scope="row">{c.name}</th>
                  <td>
                    {c.wins} / {c.losses}
                  </td>
                  <td>{points(c.delta)}</td>
                  <td>
                    {points(c.low)} 至 {points(c.high)}
                  </td>
                  <td>{c.p > 0 && c.p < 0.0001 ? '<0.0001' : c.p.toFixed(4)}</td>
                </tr>
              ),
            )}
          </tbody>
        </table>
      </div>
      {study.recovered_first_a && <RecoveryNote cases={study.cases} />}
      <p className="evo-muted">
        {candidate.policy === baseline.policy
          ? 'C 组回退到固定基线。两组使用相同策略，交付差异无法归因于自进化。'
          : 'C-A 衡量聚类自进化的整体效果，无法单独估计聚类的贡献。'}
        区间包含 0 时，无法确认稳定改善。
      </p>

      <details>
        <summary>执行消耗与策略版本</summary>
        <p className="evo-muted">
          单次交付摊入全组留出成本。开发阶段的初始基线记入 A，策略提议和配对试验记入 C。
        </p>
        <GroupTable title="留出集执行消耗与开发成本" groups={study.groups} metrics={resources} />
      </details>

      <details>
        <summary>逐题交付 · {study.cases.length} 道</summary>
        <div className="lab-scroll">
          <table aria-label="A/C 逐题交付">
            <thead>
              <tr>
                <th scope="col">题号</th>
                {study.groups.map(
                  /* 与汇总表使用相同分组和顺序。 */ ({ id }) => (
                    <th key={id} scope="col">
                      {id} · {arms[id]}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {study.cases.map(
                /* 仅首题 A 允许带有修订前中断标记。 */ (item, index) => (
                  <tr key={item.id}>
                    <th scope="row">{item.id}</th>
                    {study.groups.map(
                      /* 布尔结果只表示完整交付。 */ ({ id }) => (
                        <td key={id} data-ok={item[id]}>
                          {item[id] ? '已交付' : '未交付'}
                          {index === 0 && id === 'A' && study.recovered_first_a && '（修订前中断）'}
                        </td>
                      ),
                    )}
                  </tr>
                ),
              )}
            </tbody>
          </table>
        </div>
      </details>
      <details>
        <summary>C 组开发集失败模式变化</summary>
        {study.patterns.length ? (
          <div className="lab-scroll">
            <table aria-label="C 组开发集失败模式变化">
              <thead>
                <tr>
                  <th scope="col">失败模式</th>
                  <th scope="col">初始轨迹数</th>
                  <th scope="col">末轮轨迹数</th>
                </tr>
              </thead>
              <tbody>
                {study.patterns.map(
                  /* 仅展示开发集的实际计数，不能用开发失败减少代替独立结论。 */ (pattern) => (
                    <tr key={pattern.label}>
                      <th scope="row">{pattern.label}</th>
                      <td>{pattern.before}</td>
                      <td>{pattern.after}</td>
                    </tr>
                  ),
                )}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="evo-muted">暂无可比较的失败模式。</p>
        )}
      </details>
    </>
  );
}

/** 仅从自进化目录展示 study 快照，打开报告和导出均不启动实验。 */
export function EvolutionStudy({ study }: { study: Study }) {
  const complete = study.status === 'completed';
  return (
    <details className="lab-panel evo-study">
      <summary>
        <span className="evo-study-title">
          <b>{study.title}</b>
          {study.simulated && <b className="evo-warn">离线模拟</b>}
          <span>{study.status === 'prepared' ? '已准备' : states[study.status]}</span>
          {study.spent_microcredits != null && (
            <span>累计已结算 {cost(study.spent_microcredits)}</span>
          )}
          {/* 回执与计分说明在结案后仍然有效，折叠和展开共用一处，避免重复播报。 */}
          {study.reason && (
            <span className="evo-study-note" role={study.status === 'blocked' ? 'alert' : 'status'}>
              {label(study.reason)}
            </span>
          )}
        </span>
      </summary>
      <div className="lab-row">
        <span>
          开发题 {study.dev} 道　留出题 {study.holdout} 道
        </span>
        <span>
          已完成 {study.done} 次，最多 {study.max_trials} 次试验
        </span>
        <span>
          协议 <code title={study.protocol}>{study.protocol.slice(0, 10)}</code>
        </span>
        {complete && (
          <span className="lab-push evo-export">
            下载报告
            {['md', 'json', 'csv'].map(
              /* 仅允许三个固定的报告格式，不接受自定义下载路径。 */ (format) => (
                <a
                  key={format}
                  download
                  href={base + '/evolutions/study/download/' + format}
                  aria-label={'下载 ' + format.toUpperCase() + ' 对照报告'}
                >
                  {format.toUpperCase()}
                </a>
              ),
            )}
          </span>
        )}
      </div>
      {study.simulated && <p className="evo-warn">使用预设的模型响应和用量，仅供验证流程。</p>}
      {study.disqualified_rounds?.map(
        /* 只显示已入账的执行情况，未完成的一代不参与成绩比较。 */ (round) => (
          <p className="evo-decision" key={round.number}>
            <b className="evo-warn">第 {round.number} 代淘汰</b>{' '}
            {round.arm === 'baseline' ? '父策略' : '候选策略'}修改了受保护的测试，整代不参与择优。
            已执行 {round.trials} 次，含提议共 {cost(round.microcredits)}，已计入累计开销。
          </p>
        ),
      )}
      {complete ? (
        <StudyResults study={study} />
      ) : (
        <p className="evo-muted">
          {study.status === 'blocked'
            ? 'A 固定基线与 C 聚类自进化尚未完成留出验收，暂无可报告的配对结果。'
            : 'A 固定基线与 C 聚类自进化使用同一批留出题，验收完成后展示两组结果。'}
        </p>
      )}
    </details>
  );
}
