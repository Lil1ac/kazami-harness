import { useState } from 'react';

/** 开发试次的四个独立批次。诊断和补测绝不计入首试分母。 */
type Batch = 'paired' | 'dev' | 'supplement' | 'diagnosis';

/** 接口只返回经题单校验的逐次统计，未计量的用量不能被视为零。 */
interface Trial {
  report: string; // 评分批次唯一编号。
  batch: Batch; // 归属实验。
  arm: 'A' | 'B' | 'C' | 'D'; // 版本编号，旧版适配由批次区分。
  case: string; // 原始题号。
  repeat: number; // 同一组内轮次，从 1 开始。
  model: string | null; // 引擎终态记录的响应名，不能代替逐请求统计。
  responses: Record<string, number>; // 按服务报告的名称统计实际响应次数。
  valid: boolean; // 有完整评分、清理和用量，允许同轮比较。
  resolved: boolean; // 官方评分通过。
  delivered: boolean; // 官方通过且正常完成。
  verified: boolean; // 原入口复验通过且补丁一致。
  stop: string; // 引擎结束原因。
  calls: number; // 逻辑 HTTP 请求数。
  reconnects: number | null; // 额外建连次数，未采集时为空。
  tools: number; // 接纳的工具数。
  tokens: number; // 已知 token 下限。
  complete: boolean; // 用量是否完整。
  cached: number | null; // 已命中缓存输入。
  uncached: number | null; // 未命中缓存输入。
  peak: number | null; // 单轮最大输入 token。
  rereads: number | null; // 同一文件版本的重复读取次数。
  seconds: number; // 执行器耗时，单位为秒。
}

/** 宿主校验过的开发报告，不包含官方答案和模型对话。 */
export interface Development {
  base: string; // 冻结 C 组源码摘要。
  candidate: string | null; // 优化 D 组完成整批时才发布。
  requested: string; // 本次请求模型别名。
  trials: Trial[]; // 已完整发布的历史及对照试次。
}

const batches: Record<Batch, string> = {
  paired: '优化对照', dev: '校准首试', supplement: '故障补测', diagnosis: '单题诊断',
}; // 默认选取最近一次已完整发布的对照。
const stopLabels: Record<string, string> = {
  max_tool_calls: '工具用尽', max_model_turns: '轮次用尽', model_protocol_error: '响应解析中断',
  batch_rejected: '工具批次超额，整批未执行',
  model_transport: '传输中断', no_progress: '探索无进展', entry_unverified: '入口未验证',
  candidate_changed: '补丁已变化', final_answer: '正常结束', completed: '正常结束',
  time_reserve: '时间不足', context_reserve: '输入空间不足', run_timeout: '执行超时',
  unknown_usage: '用量未知', model_timeout: '模型超时', model_stream_interrupted: '响应中断',
}; // 诊断页面只对已知原因码作说明。

/** 将整数 n 格式化为简短数字，缺测保留空白占位。 */
function count(n: number | null) {
  return n === null ? '—' : n.toLocaleString('zh-CN');
}

/** 根据试次 r 的批次区分旧版原始解析器和附加诊断适配器。 */
function label(r: Trial) {
  if (r.arm === 'B' && r.batch !== 'dev') return 'B′ · 旧版加解析适配';
  return { A: 'A · mini-SWE-agent', B: 'B · 旧版', C: 'C · 冻结版', D: 'D · 优化版' }[r.arm];
}

/** 仅在 data 当前选定的 batch 内分组；筛选和展开不执行新请求。 */
export function DevelopmentTrials({ data }: { data: Development }) {
  const [batch, setBatch] = useState<Batch>(data.candidate ? 'paired' : 'dev');
  const rows = data.trials.filter(/* 本批分母包含无效项。 */ r => r.batch === batch);
  const arms = [...new Set(rows.map(/* 显示实际运行的版本。 */ r => r.arm))].sort();
  return <section aria-label="开发集真实评测">
    <div className="version-filters">
      <h2>开发集 · {data.requested}</h2>
      <select aria-label="选择开发批次" value={batch}
        onChange={/* 只切换本地视图。 */ e => setBatch(e.target.value as Batch)}>
        {(Object.keys(batches) as Batch[]).filter(/* 隐藏未发布批次。 */ b =>
          data.trials.some(/* 按真实回执判断。 */ t => t.batch === b)).map(/* 标明批次口径。 */ b =>
          <option value={b} key={b}>{batches[b]}</option>)}
      </select>
    </div>
    <div className="evaluation-table" role="region" aria-label="开发集指标" tabIndex={0}>
      <table><thead><tr><th>版本</th><th>有效</th><th>补丁通过</th><th>正常交付</th><th>入口复验</th><th>已知 token</th></tr></thead>
        <tbody>{arms.map(/* 成绩与有效覆盖分开列示，保持相同分母。 */ arm => {
          const group = rows.filter(/* 仅本版本。 */ t => t.arm === arm);
          const ratio = (/* 按原始布尔字段 key 计分。 */ key: 'resolved' | 'delivered' | 'verified' | 'valid') =>
            group.filter(/* 只统计明确通过的项。 */ r => r[key]).length + '/' + group.length;
          const total = group.reduce(/* 只求和已知用量。 */ (n, r) => n + r.tokens, 0);
          return <tr key={arm}><th>{label(group[0])}</th><td>{ratio('valid')}</td>
            <td>{ratio('resolved')}</td><td>{ratio('delivered')}</td><td>{arm === 'A' ? '—' : ratio('verified')}</td>
            <td>{group.every(/* 有缺口则用下限。 */ r => r.complete) ? count(total) : total ? '≥' + count(total) : '缺失'}</td>
          </tr>;
        })}</tbody>
      </table>
    </div>
    <details className="version-case"><summary>逐题明细 · {rows.length} 次</summary>
      <p>正常交付要求执行正常结束且补丁通过官方评分。入口复验单列。所有次数按所选批次统计。</p>
      <div className="evaluation-table" role="region" aria-label="开发试次明细" tabIndex={0}>
        <table><thead><tr><th>题号</th><th>版本 / 轮次</th><th>响应名及次数</th><th>补丁</th><th>正常交付</th>
          <th>入口复验</th><th>结束原因</th><th>请求 / 重连</th>
          <th>工具 / 重读</th><th>输入峰值</th><th>缓存命中 / 未命中</th><th>耗时</th></tr></thead>
          <tbody>{rows.map(/* 不使用可跨批次复用的运行号作为键。 */ r => <tr key={r.report}>
            <th title={r.report}>{r.case}</th><td>{label(r).split(' · ')[0]} / {r.repeat}</td>
            <td>{Object.entries(r.responses).map(/* 同一别名可返回多个模型名。 */ ([name, n]) =>
              <div key={name}>{name} × {n}</div>)}{!Object.keys(r.responses).length && '—'}</td>
            <td>{r.resolved ? '通过' : '未通过'}{!r.valid && ' · 无效'}</td>
            <td>{r.delivered ? '已交付' : '未交付'}</td>
            <td>{r.arm === 'A' ? '—' : r.verified ? '通过' : '未验证'}</td>
            <td>{Object.hasOwn(stopLabels, r.stop) ? stopLabels[r.stop] : r.stop}</td>
            <td>{r.calls} / {count(r.reconnects)}</td><td>{r.tools} / {count(r.rereads)}</td>
            <td>{count(r.peak)}</td><td>{count(r.cached)} / {count(r.uncached)}</td><td>{r.seconds.toFixed(1)} 秒</td>
          </tr>)}</tbody>
        </table>
      </div>
      <p>冻结版 <code>{data.base}</code></p>
      {batch === 'paired' && <p>优化版 <code>{data.candidate}</code></p>}
    </details>
    <a href="/api/lab/versions/download/trials">下载全部开发试次 CSV</a>
  </section>;
}
