import { useQuery } from '@tanstack/react-query';
import { errorMessage, request } from '../api';
import { Evidence, Groups, type Study } from './StudyVersions';

const endpoint = '/api/lab/versions/single'; // 仅读取本次单项实验。
const states = {
  ready: '已准备', running: '执行中', paused: '已暂停', stopped: '已停止', complete: '已结束',
}; // 调度器最后一次公告，全部回执齐备后另行解封。

/** 单项按试次的观测。不适用的指标保持空值，零表示确实未发生。 */
interface Mechanism {
  arm: 'H0' | 'A' | 'B' | 'C'; // 各自只包含一项改动。
  reproduced: number; // 出现过有效复现。
  verified_valid: number; // 可评分且入口复验通过。
  false_verified: number; // 上述试次中正式评分失败。
  budget_exit: number; // 工具耗尽及超额整批退出。
  triggered: number | null; // 对应机制实际触发的试次数。
  reviewed: number | null; // 收到复查建议。
  supplemented: number | null; // 完成补充验证。
  offloaded: number | null; // 实际归档旧只读回执。
  reserved: number | null; // 实际预留交付额度。
  rejected: number | null; // 超额整批退回且终止。
}

/** 质量可判且用量完整的同题对照，百分比均相对同期 H0。 */
interface Cost {
  arm: 'A' | 'B' | 'C'; // 对照候选。
  usage_n: number; // 可比较用量的配对数。
  input_delta_pct: number | null; // 输入总量变化。
  uncached_delta_pct: number | null; // 未缓存输入总量变化。
  seconds_delta_pct: number | null; // 执行耗时中位数变化。
  rereads_delta: number | null; // 重复读取总次数差。
}

/** 省去人工控制，运行期间只显示封存进度，结束后从同一份回执计算质量和机制效果。 */
interface Single extends Omit<Study, 'control'> {
  effects: { groups: Mechanism[]; pairs: Cost[] } | null; // 解封后离线核对，未生成则不显示任何推算。
}

/** 格式化 value 的有符号变化，百分比传 percent 为 true。不可判时保留空态。 */
function change(value: number | null, percent = true) {
  return value === null ? '—' : (value > 0 ? '+' : '') + Number(value.toFixed(1)) + (percent ? '%' : '');
}

/** 按组别解读 g 中的实际动作，避免在 H0 上把缺少机制显示成零次触发。 */
function observation(g: Mechanism) {
  switch (g.arm) {
    case 'H0': return '同期基线';
    case 'A': return `行为条件 ${g.triggered} · 提醒复查 ${g.reviewed} · 追加验证 ${g.supplemented}`;
    case 'B': return `归档旧回执 ${g.offloaded}`;
    case 'C': return `干预 ${g.triggered} · 预留 ${g.reserved} · 整批退出 ${g.rejected}`;
  }
}

/** 按试次与配对分别展示 effects。没有可比数据时保留分母和空值。 */
function Effects({ effects }: { effects: NonNullable<Single['effects']> }) {
  return <>
    <h3>机制触发与验证</h3>
    <div className="evaluation-table" role="region" aria-label="机制触发与验证" tabIndex={0}>
      <table><thead><tr><th>组别</th><th>触发试次</th><th>有效复现</th><th>官方未过 / 复验通过且可判</th>
        <th>工具额度退出</th></tr></thead>
        <tbody>{effects.groups.map(/* 每题每组只计一次。 */ g => <tr key={g.arm}>
          <th>{g.arm}</th><td>{observation(g)}</td><td>{g.reproduced}/12</td>
          <td>{g.verified_valid ? g.false_verified + '/' + g.verified_valid : '—'}</td>
          <td>{g.budget_exit}/12</td>
        </tr>)}</tbody>
      </table>
    </div>
    <h3>相对 H0 的耗用变化</h3>
    <div className="evaluation-table" role="region" aria-label="用量完整的配对变化" tabIndex={0}>
      <table><thead><tr><th>组别</th><th>完整配对</th><th>输入总量</th><th>未缓存输入</th><th>耗时中位数</th>
        <th>重读次数差</th></tr></thead>
        <tbody>{effects.pairs.map(/* 保留负值与零值。 */ p => <tr key={p.arm}>
          <th>{p.arm}</th><td>{p.usage_n}/12</td><td>{change(p.input_delta_pct)}</td>
          <td>{change(p.uncached_delta_pct)}</td><td>{change(p.seconds_delta_pct)}</td>
          <td>{change(p.rereads_delta, false)}</td>
        </tr>)}</tbody>
      </table>
    </div>
  </>;
}

/** 读取四组开发实验，未发布时不显示本节。仅刷新公开公告，无法发起推理或修改实验。 */
export function SingleStudy() {
  const query = useQuery({
    queryKey: ['lab', 'versions', 'single'],
    queryFn: /* 端点固定，不拼接用户输入。 */ () => request<Single | null>(endpoint),
    refetchInterval: /* 终结后等统计就绪即停止轮询。 */ q =>
      q.state.data && !q.state.data.effects && q.state.data.state !== 'stopped' ? 15_000 : false,
  });
  if (query.error) return <p role="alert">{errorMessage(query.error)}</p>;
  const data = query.data;
  if (!data) return null;
  const batch = data.batches[0];
  return <section aria-label="单项开发对照">
    <div className="version-filters">
      <h2>单项对照 · {data.requested}</h2>
      <div className="study-actions">
        <span>{batch.finished === data.max_trials && batch.sealed ? '待解封' : states[data.state]}</span>
        <button type="button" onClick={/* 仅刷新当前协议。 */ () => { void query.refetch(); }}>刷新</button>
        {!batch.sealed && ['csv', 'json', 'md'].map(/* 只提供固定格式。 */ fmt =>
          <a key={fmt} href={endpoint + '/download/' + fmt}>{fmt === 'md' ? 'Markdown' : fmt.toUpperCase()}</a>)}
      </div>
    </div>
    <p>12 道开发题 · H0 同期基线 · A 行为验证 · B 上下文归档 · C 交付预算</p>
    <dl className="evaluation-budget">
      <div><dt>已结束</dt><dd>{batch.finished} / {data.max_trials}</dd></div>
      <div><dt>已启动</dt><dd>{data.started} / {data.max_trials}</dd></div>
      <div><dt>生成请求</dt><dd>{data.calls} / {data.max_calls}</dd></div>
    </dl>
    {batch.sealed ? <p role="status">全部试次结束并核验后公布成绩。</p> : <>
      <Groups batch={batch} />
      {data.effects ? <Effects effects={data.effects} /> : <p role="status">正在核对机制触发和配对用量。</p>}
      <Evidence rows={data.trials} />
    </>}
  </section>;
}

