import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { errorMessage, request } from '../api';

const endpoint = '/api/lab/versions/study'; // 仅查询固定发布文件，和 A/B/C 旧协议使用不同下载地址。
const kinds = {
  calibration: '外部校准', development: '机制对照', ablation: '消融验证', formal: '正式首试与复测', tickets: '独立工单',
}; // 不能根据是否有成绩猜测批次类型。
const states = {
  ready: '已准备', running: '执行中', paused: '已暂停', stopped: '已停止', complete: '已结束',
}; // 调度进程发布的实际状态，修改标记不等于调度已完成切换。
const stops: Record<string, string> = {
  max_tool_calls: '工具额度用尽', max_model_turns: '模型轮次用尽', model_timeout: '模型超时',
  run_timeout: '执行超时', completed: '正常结束', final_answer: '正常结束', no_progress: '探索无进展',
  candidate_changed: '补丁已变化', entry_unverified: '入口未验证', model_transport: '传输中断',
  batch_rejected: '工具余额不足，整批未执行',
  model_authentication: '模型鉴权失败', internal_error: '执行器内部错误',
}; // 未登记的原因保留受限代码，便于查找原回执。

/** 本地控制只管理人工暂停文件；安全暂停由调度进程核对。 */
interface Control {
  enabled: boolean; // 同源且在源码目录启动的本机服务才可能允许操作。
  manual: boolean; // 人工暂停标记存在，运行中的任务仍会正常结束。
  safety: boolean; // 安全暂停中，禁止页面恢复。
}

/** 独立核验后的实际启动记录，盲测结束前浏览器拿不到留出回执。 */
interface Trial {
  batch: string; // 批次编号。
  case: string; // 公开题号。
  arm: string; // 实际冻结组别。
  repeat: number; // 1 表示首试。
  report: string; // 宿主回执唯一编号。
  patch: string | null; // 补丁摘要，未生成时为空。
  valid: boolean; // 质量可判定。
  resolved: boolean; // 独立测试通过。
  delivered: boolean; // 通过且按原生方式正常结束。
  verified: boolean | null; // 入口复验，不适用时为空。
  stop: string; // 受限终止原因。
  calls: number; // 生成请求总数。
  reconnects: number | null; // 额外重连次数，未测时为空。
  tools: number; // 实际接纳工具数。
  responses: Record<string, number>; // 模型响应名称和实际次数。
  seconds: number; // 执行器阶段耗时，单位为秒。
  complete: boolean; // 用量是否齐全。
  tokens: number; // 已知总 token。
  peak: number | null; // 最大单次输入 token。
  cached: number | null; // 缓存命中量。
  uncached: number | null; // 缓存未命中量。
  rereads: number | null; // 同文件同版本已覆盖范围的重读次数。
}

/** 按批次和版本独立核算，正式主表只计已终结的首试。 */
interface Group {
  arm: string; // 版本号。
  observed: number; // 已终结试次数，含无效项与未知用量。
  valid: number; // 可独立判定质量的试次数。
  resolved: number; // 补丁通过数。
  delivered: number; // 正常交付数。
  verified: number | null; // 入口复验通过数，无此机制时为空。
  verified_delivery: number | null; // 同时正常交付且通过入口复验的次数。
  complete: number; // 有完整用量的试次数。
  tokens: number; // 包含缺测项已知下限的总消耗。
  stable: number; // 三轮均可判定的题量。
  any3: number; // 至少一轮正常交付的题量。
  all3: number; // 三轮全交付的题量。
}

/** 按同一题且同一轮对齐的一项成绩，正向为候选胜。 */
interface Score {
  wins: TrialKey[]; // 候选独有成功。
  losses: TrialKey[]; // 参考组独有成功。
  ties: number; // 成绩相同的试次数。
  delta_pp: number | null; // 候选减参考组的百分点差，缺对时为空。
}

/** 配对差异仅引用公开题号与轮次。 */
interface TrialKey {
  case: string; // 本批唯一题号。
  repeat: number; // 从 1 开始的重复序号。
}

/** 质量配对和成本配对使用不同有效性判据。 */
interface Pair {
  arm: string; // 候选组。
  reference: string; // 参考组。
  matched: number; // 两边质量都可判的同题同轮数。
  cost_matched: number; // 上述配对中双方用量也齐全的数量。
  tokens: number | null; // 仅成本配对中的候选用量。
  reference_tokens: number | null; // 同一成本配对中的参考组用量。
  resolved: Score; // 独立测试通过结果。
  delivered: Score; // 正常交付结果。
}

/** 已启用的一个实验分组。封存时不渲染结果或明细。 */
interface Batch {
  id: string; // 注册编号。
  kind: keyof typeof kinds; // 批次类型决定主表和复测口径。
  arms: string[]; // 已冻结版本列表。
  planned: number; // 每组原定题数。
  eligible: number; // 每组已满足执行条件的题数。
  repeats: number; // 每题最多允许轮数。
  stable: number; // 正式试验可复测题量。
  started: number; // 整批启动数，含追加重复。
  finished: number; // 整批已终结数，含不可判定试次。
  sealed: boolean; // 留出集未解封时为真。
  groups: Group[]; // 独立统计，不跨批次合计。
  comparisons: Pair[]; // 同一批次的候选对参考组比较。
}

/** 服务端只读研究视图，私有原件不会进入浏览器。 */
export interface Study {
  protocol: string; // 绑定人工控制的协议摘要。
  requested: string; // 本批 ECNU 别名。
  state: keyof typeof states; // 调度器最近一次发布的状态。
  active: string | null; // 当前派发批次。
  max_trials: number; // 总试次上限。
  max_calls: number; // 总请求上限。
  calls: number; // 本协议累计生成请求。
  started: number; // 全部已启动试次。
  archives: Record<string, string>; // 已冻结版本摘要。
  batches: Batch[]; // 登记顺序。
  trials: Trial[]; // 仅已公开的试次。
  control: Control; // 本机可执行的人工操作。
}

/** 将 n 格式化为千位分组数字，缺测显示横线。 */
function count(n: number | null) {
  return n === null ? '—' : n.toLocaleString('zh-CN');
}

/** 以 total 为固定分母展示 n，尚未执行或指标不适用时保留空态。 */
function ratio(n: number | null, total: number) {
  return n === null || !total ? '—' : n + '/' + total;
}

/** 按 value 展示复验结论，未接入该协议时显示横线。 */
function verdict(value: boolean | null) {
  return value === null ? '—' : value ? '通过' : '未通过';
}

/** 展示 score 中的差异题号与轮次，name 是比较指标中文名。 */
function Difference({ score, name }: { score: Score; name: string }) {
  /** 把相同方向的 items 按题号、轮次组成可复制的核对清单。 */
  const list = (items: TrialKey[]) => items.map(/* 轮次不能合并。 */ t => t.case + ' 第 ' + t.repeat + ' 轮').join('、');
  return <>
    <p>{name} · {score.wins.length} 胜、{score.losses.length} 负、{score.ties} 平
      {score.delta_pp !== null && `（${score.delta_pp > 0 ? '+' : ''}${score.delta_pp} 个百分点）`}</p>
    {!!score.wins.length && <p>胜 · {list(score.wins)}</p>}
    {!!score.losses.length && <p>负 · {list(score.losses)}</p>}
  </>;
}

/** 以 batch 分组展示交付、独立测试和复验。主表不把稳定性复测混入正式首试。 */
export function Groups({ batch }: { batch: Batch }) {
  const formal = batch.kind === 'formal';
  return <>
    {formal && <p>主表只计首试。三轮交付只统计三次均可判定的题目。</p>}
    <div className="evaluation-table" role="region" aria-label="本批分组成绩" tabIndex={0}>
      <table><thead><tr><th>版本</th><th>正常交付</th>{formal && <th>交付 / 计划</th>}<th>补丁通过</th><th>质量可判</th><th>入口复验</th>
        <th>交付且复验</th><th>用量完整</th><th>已知 token</th>
        {formal && <><th>三轮至少交付一次</th><th>三轮全部交付</th></>}</tr></thead>
        <tbody>{batch.groups.map(/* 已终结试次含超时和缺用量，不用有效数缩小分母。 */ g => <tr key={g.arm}>
          <th>{g.arm}</th><td>{ratio(g.delivered, g.observed)}</td>
          {formal && <td>{ratio(g.delivered, batch.planned)}</td>}<td>{ratio(g.resolved, g.observed)}</td>
          <td>{ratio(g.valid, g.observed)}</td><td>{ratio(g.verified, g.observed)}</td>
          <td>{ratio(g.verified_delivery, g.observed)}</td><td>{ratio(g.complete, g.observed)}</td>
          <td>{g.observed ? (g.complete < g.observed ? '≥' : '') + count(g.tokens) : '—'}</td>
          {formal && <><td>{ratio(g.any3, g.stable)}</td><td>{ratio(g.all3, g.stable)}</td></>}
        </tr>)}</tbody>
      </table>
    </div>
    {batch.comparisons.map(/* 区分质量配对与完整计量配对。 */ p => <details key={p.arm + '/' + p.reference}>
      <summary>{p.arm} 对 {p.reference} · {p.matched} 对可判定</summary>
      {p.matched > 0 ? <>
        <Difference name="正常交付" score={p.delivered} />
        <Difference name="补丁通过" score={p.resolved} />
        <p>用量完整 {p.cost_matched} 对 · {p.arm} {count(p.tokens)} / {p.reference} {count(p.reference_tokens)} token</p>
      </> : <p>尚无同题同轮且双方质量可判定的试次。</p>}
    </details>)}
  </>;
}

/** 将已解封的 rows 逐次展示，保留生成失败和计量下限，表格右侧可核查证据摘要。 */
export function Evidence({ rows }: { rows: Trial[] }) {
  return <details>
    <summary>逐次证据 · {rows.length} 次</summary>
    <div className="evaluation-table" role="region" aria-label="本批逐次证据" tabIndex={0}>
      <table><thead><tr><th>题号</th><th>版本 / 轮次</th><th>正常交付</th><th>补丁</th><th>入口复验</th><th>终态</th>
        <th>请求 / 重连</th><th>工具 / 重读</th><th>token</th><th>输入峰值</th><th>命中 / 未命中</th>
        <th>耗时</th><th>响应名及次数</th><th>回执</th><th>补丁 SHA-256</th></tr></thead>
        <tbody>{rows.map(/* 明确区分不可判定和已知未通过。 */ r => <tr key={r.report}>
          <th>{r.case}</th><td>{r.arm} / {r.repeat}</td><td>{r.delivered ? '已交付' : '未交付'}</td>
          <td>{r.valid ? verdict(r.resolved) : '不可判定'}</td><td>{verdict(r.verified)}</td>
          <td>{Object.hasOwn(stops, r.stop) ? stops[r.stop] : r.stop}</td>
          <td>{r.calls} / {count(r.reconnects)}</td><td>{r.tools} / {count(r.rereads)}</td>
          <td>{r.complete ? count(r.tokens) : r.tokens ? '≥' + count(r.tokens) : '缺失'}</td>
          <td>{count(r.peak)}</td><td>{count(r.cached)} / {count(r.uncached)}</td><td>{r.seconds.toFixed(1)} 秒</td>
          <td>{Object.entries(r.responses).map(/* 不把响应名称折叠为最后一次。 */ ([name, n]) =>
            <div key={name}>{name} × {n}</div>)}{!Object.keys(r.responses).length && '—'}</td>
          <td><code>{r.report}</code></td><td><code>{r.patch ?? '—'}</code></td>
        </tr>)}</tbody></table>
    </div>
  </details>;
}

/** 为 study 选择单一批次；refresh 只同步当前调度和公开摘要，人工控制不会发起试次。 */
function StudyPanel({ study, refresh }: { study: Study; refresh: () => Promise<unknown> }) {
  const [selection, select] = useState(''); // 留空时跟随调度中的实验，无活动批次时显示最近一批。
  const batch = study.batches.find(/* 用户选择优先。 */ b => b.id === (selection || study.active)) ?? study.batches.at(-1);
  // 正式组只追加稳定性子集，消融组重复全部合格题。未启动数不含预检失败与已派发未终结项。
  const repeated = batch?.kind === 'formal' ? batch.stable : batch?.eligible ?? 0;
  const pending = batch ? batch.arms.length * (batch.eligible + repeated * (batch.repeats - 1)) - batch.started : 0;
  const control = study.control;
  const change = useMutation({
    mutationFn: /* 仅向当前冻结协议提交人工意图，具体权限由后端核验。 */ (action: 'pause' | 'resume') =>
      request<Control>(endpoint + '/control', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ protocol: study.protocol, action }) }),
    onSettled: /* 失败也刷新状态，避免沿用过时操作权限。 */ async () => { await refresh(); },
  });
  return <section aria-label="当前 Coding Agent 实验">
    <div className="version-filters">
      <h2>Coding Agent · {study.requested}</h2>
        <div className="study-actions">
        <span>{states[study.state]}{study.active && ' · ' + study.active}</span>
        <button type="button" disabled={change.isPending}
          onClick={/* 只拉取公开摘要。 */ () => { void refresh(); }}>刷新</button>
        {control.enabled && !control.safety && <button type="button" disabled={change.isPending}
          onClick={/* 显式增删人工标记，不启动已退出的调度进程。 */ () => change.mutate(control.manual ? 'resume' : 'pause')}>
          {control.manual ? '解除人工暂停' : '暂停派发'}
        </button>}
      </div>
    </div>
    {change.error && <p role="alert">{errorMessage(change.error)}</p>}
    {control.safety ? <p role="status">安全暂停中。请先在本机处理触发暂停的原因。</p>
      : control.manual ? <p role="status">人工暂停已登记。在途试次将继续完成。</p>
      : change.isSuccess && change.variables === 'resume' && <p role="status">人工暂停已解除。已退出的调度进程需在本机恢复。</p>}
    <dl className="evaluation-budget">
      <div><dt>已启动试次 / 上限</dt><dd>{study.started} / {study.max_trials}</dd></div>
      <div><dt>模型请求 / 上限</dt><dd>{count(study.calls)} / {count(study.max_calls)}</dd></div>
      <div><dt>剩余请求</dt><dd>{count(study.max_calls - study.calls)}</dd></div>
    </dl>
    {batch ? <>
      <div className="version-filters">
        <h2>{kinds[batch.kind]} · {batch.arms.join(' / ')}</h2>
        <select aria-label="选择实验批次" value={batch.id}
          onChange={/* 切换不进行请求。 */ event => select(event.target.value)}>
          {study.batches.map(/* 用编号区分同类不同轮。 */ b =>
            <option value={b.id} key={b.id}>{kinds[b.kind]} · {b.id}</option>)}
        </select>
      </div>
      <p>每组预检通过 {batch.eligible}/{batch.planned} 题
        {batch.stable > 0 && `，其中 ${batch.stable} 题追加复测`}。本批已启动 {batch.started} 次，已终结 {batch.finished} 次
        {pending > 0 && `，未启动 ${pending} 次`}。</p>
      {batch.sealed ? <p role="status">留出结果尚未解封，仅显示运行进度和预算。</p> : <>
        <Groups batch={batch} />
        <Evidence key={batch.id} rows={study.trials.filter(/* 不混入历史或其他试次。 */ r => r.batch === batch.id)} />
      </>}
    </> : <p>尚未启用实验批次。</p>}
    <details>
      <summary>冻结协议与源码摘要</summary>
      <p>协议 <code>{study.protocol}</code></p>
      {Object.entries(study.archives).map(/* 显示每份已发布快照的完整摘要。 */ ([arm, digest]) =>
        <p key={arm}>{arm} <code>{digest}</code></p>)}
    </details>
    <p className="evaluation-heading">
      <a href={endpoint + '/download/md'}>实验 Markdown</a>
      <a href={endpoint + '/download/csv'}>公开试次 CSV</a>
      <a href={endpoint + '/download/json'}>实验 JSON</a>
    </p>
  </section>;
}

/** 独立读取已启用的研究；未发布时仅显示历史，错误时不沿用旧结果。 */
export function StudyVersions() {
  const query = useQuery({
    queryKey: ['lab', 'versions', 'study'],
    queryFn: /* 访问固定同源端点，不允许提交文件路径。 */ () => request<Study | null>(endpoint),
    refetchInterval: /* 仅执行中自动更新，完成后停止。 */ q =>
      q.state.data?.state === 'running' || q.state.data?.state === 'paused' ? 15_000 : false,
  });
  if (query.error) return <p role="alert">{errorMessage(query.error)}</p>;
  return query.data ? <StudyPanel key={query.data.protocol} study={query.data} refresh={query.refetch} /> : null;
}
