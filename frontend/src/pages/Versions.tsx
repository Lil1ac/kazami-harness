import { useState } from 'react';
import { ArrowLeftOutlined, BranchesOutlined } from '@ant-design/icons';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router';
import { errorMessage, request } from '../api';
import { DevelopmentTrials, type Development } from './DevelopmentTrials';
import { StudyVersions } from './StudyVersions';
import { SingleStudy } from './SingleStudy';

/** 一道已封存的仓库题。容器状态和评分脚本准备进度相互独立。 */
interface RepositoryCase {
  instance_id: string; // 上游实例号。
  repo: string; // GitHub 仓库名。
  base_commit: string; // 待修复基线。
  difficulty: string; // 上游标注的难度。
  split: 'dev' | 'test'; // 开发与正式分区。
  stability: boolean; // 是否预选追加两轮。
  order: string; // 首轮执行顺序。
  targets?: number; // 应从失败转为通过的断言数。
  regressions?: number; // 需要保持通过的断言数。
  script?: string; // 官方评分脚本摘要。
  certificate?: string; // 核对预检原件后的证书指纹。
  report?: string; // 宿主中实际容器预检的报告编号。
  status?: 'pending' | 'passed' | 'failed' | 'download'; // 没有记录时只显示未执行。
  reason?: string; // 预检未通过时的原因代码。
  detail?: string; // 经宿主复核的空补丁与参考补丁结果。
}

/** 按正式题首试统计，未执行时保留空值。 */
interface VersionGroup {
  strategy: string; // A、B 或 C。
  patch_passes: number; // 正式题通过数。
  successes: number; // 正常结束并通过数。
  pending: number; // 尚无回执。
  invalid: number; // 不可比较数量。
  finished: number; // 可比较数量。
  stable_tasks: number; // 三次均可评分的题数。
  any3: number | null; // 三次至少成功一次。
  all3: number | null; // 三次均成功。
}

/** 已发布的单条可靠性回执，只有测试标识，不含原始日志。 */
interface Check {
  category: string; // 同类故障的分组。
  name: string; // pytest 实例名。
  status: string; // 执行终态。
  seconds: number; // 单次运行耗时，秒。
}

/** 宿主只读版本报告，真实试次和固定回放始终分开展示。 */
interface Report {
  development: Development | null; // 另行批准并核验的开发集批次。
  arms: Record<string, string>; // 组别至执行器。
  archives: Record<string, string>; // 两个源码压缩包各自的指纹。
  excluded: number; // 协议排除题量。
  eligible: number; // 剩余可抽样题量。
  digest: string; // 整份协议文件哈希。
  planned: number; // 包含校准与重复的全部计划。
  readiness: {
    dev: number; // 有容器证书的开发题数。
    formal: number; // 有容器证书的正式题数。
    stability: number; // 有容器证书的预选稳定性题数。
    slots: number; // 这些题覆盖的计划试次数。
  };
  model_requests: number; // 本轮真实推理请求。
  probes: { arm: string; tools: number; scripted_turns: number }[]; // 离线提交链路回放。
  checks: Check[]; // 独立的可靠性场景。
  history: { run: string; counts: Record<string, number>; http_wait_seconds: number;
    job_wait_seconds: number; project_wait_seconds: number; failed: string[] }[]; // 保留各轮等待上限和失败样本。
  cases: RepositoryCase[]; // 公开元数据和预检证书。
  summary: { groups: VersionGroup[] }; // 正式集分组结果。
  updated?: string; // 最近一次发布报告的 UTC 时间。
}

const endpoint = '/api/lab/versions'; // 读取与下载使用同一份已发布数据。
const statusLabels = { pending: '未执行', passed: '通过', failed: '未通过', download: '镜像获取失败' };

/** 按 cases 的分区和容器回执筛选，展开后核对每道题的版本。 */
function CaseList({ cases }: { cases: RepositoryCase[] }) {
  const [scope, setScope] = useState('all'); // 仅筛选可见行，分母始终来自整份协议。
  const visible = cases.filter(/* 重复题也是正式题。 */ (r) => {
    if (scope === 'repeat') return r.stability;
    if (scope === 'open') return r.status !== 'passed';
    return scope === 'all' || r.split === scope;
  });
  return <>
    <div className="version-filters">
      <h2>仓库题目 · {visible.length}</h2>
      <select aria-label="筛选仓库题目" value={scope}
        onChange={/* 无需重新执行任何试次。 */ (e) => setScope(e.target.value)}>
        <option value="all">全部题目</option><option value="dev">开发校准</option>
        <option value="test">正式对照</option><option value="repeat">稳定性复测</option>
        <option value="open">未通过容器预检</option>
      </select>
    </div>
    {!visible.length && <p>当前筛选下没有题目。</p>}
    {visible.map(/* 单独展开一题，避免长指纹挤压列表。 */ (r) => (
      <details className="version-case" key={r.instance_id}>
        <summary>
          <b>{r.instance_id}</b>
          <span>{r.split === 'dev' ? '开发' : r.stability ? '正式 · 复测' : '正式'}</span>
          <span className="evaluation-state" data-state={r.status === 'passed' ? 'completed' :
            r.status === 'failed' || r.status === 'download' ? 'preflight_failed' : undefined}>
            {statusLabels[r.status ?? 'pending']}
          </span>
        </summary>
        <p>{r.repo} · {r.difficulty} · 首轮顺序 {r.order.split('').join(' → ')}</p>
        <p>目标测试 {r.targets ?? '—'} · 回归测试 {r.regressions ?? '—'}</p>
        <p>基线 <code>{r.base_commit}</code></p>
        {r.script && <p>评分脚本 <code>{r.script}</code></p>}
        {r.report && <p>预检批次 <code>{r.report}</code></p>}
        {r.reason && <p>停止原因 {r.reason === 'invalid_case' ? '原版未按预期失败或参考补丁未通过' :
          r.reason === 'preflight_environment' ? '容器或评分环境异常' : r.reason}</p>}
        {r.detail && <p>{r.detail}</p>}
        {r.certificate && <p>证书 <code>{r.certificate}</code></p>}
      </details>
    ))}
  </>;
}

/** 并列当前独立研究和原始 A/B/C 存档，查看、切换与下载不发起模型请求。 */
export function Versions() {
  const query = useQuery({ queryKey: ['lab', 'versions'],
    queryFn: /* 同源只读请求。 */ () => request<Report>(endpoint) });
  const d = query.data;
  const checks = d?.checks ?? [];
  const categories = new Set(checks.map(/* 使用实际测试分组。 */ (c) => c.category));
  return <section className="evaluations evaluation-report evaluation-versions">
    <Link to="/evaluations" className="evaluation-back"><ArrowLeftOutlined aria-hidden />返回评测</Link>
    <header className="evaluation-heading">
      <h1><BranchesOutlined className="page-emblem" aria-hidden />版本对照</h1>
    </header>
    <SingleStudy />
    <StudyVersions />
    <header className="evaluation-heading">
      <h2>历史协议 · A / B / C</h2>
      {d && ['md', 'csv', 'json'].map(/* 由后端决定可导出的字段。 */ (fmt) =>
        <a key={fmt} href={endpoint + '/download/' + fmt}>{fmt === 'md' ? 'Markdown' : fmt.toUpperCase()}</a>)}
    </header>
    {query.error && <p role="alert">{errorMessage(query.error)}</p>}
    {query.isLoading && <p role="status">正在读取冻结协议…</p>}
    {d && <>
      <p>SWE-bench Verified{d.updated ? ` · 预检时间 ${new Date(d.updated).toLocaleString('zh-CN')}` : ''}</p>
      <dl className="evaluation-budget">
        <div><dt>已生成评分脚本</dt><dd>{d.cases.filter(/* 有脚本哈希。 */ (r) => r.script).length} / {d.cases.length}</dd></div>
        <div><dt>容器预检通过</dt><dd>{d.cases.filter(/* 按有效证书计数。 */ (r) => r.status === 'passed').length} / {d.cases.length}</dd></div>
        <div><dt>可靠性用例通过</dt><dd>{checks.filter(/* 跳过不算成功。 */ (r) => r.status === 'passed').length} / {checks.length}</dd></div>
        <div><dt>开发集请求总数</dt><dd>{d.model_requests}</dd></div>
      </dl>
      {d.development && <DevelopmentTrials data={d.development} />}
      <h2>历史协议的正式集首试</h2>
      <p>已通过预检的开发题 {d.readiness.dev}/4、正式题 {d.readiness.formal}/30、稳定性题 {d.readiness.stability}/6，
        覆盖 {d.readiness.slots}/{d.planned} 个计划试次。</p>
      <div tabIndex={0} className="evaluation-table" role="region" aria-label="版本指标">
        <table><thead><tr><th>执行器</th><th>未出结果</th><th>无效</th><th>解决 / 有效</th><th>交付 / 有效</th>
          <th>三次至少成功一次</th><th>三次全成功</th></tr></thead>
          <tbody>{d.summary.groups.map(/* 没有观测值时保留空态。 */ (g) =>
            <tr key={g.strategy}><th>{g.strategy} · {d.arms[g.strategy]}</th>
              <td>{g.pending}</td><td>{g.invalid}</td>
              <td>{g.finished ? g.patch_passes + '/' + g.finished : '待测'}</td>
              <td>{g.finished ? g.successes + '/' + g.finished : '待测'}</td>
              <td>{g.stable_tasks ? g.any3 + '/' + g.stable_tasks : '待测'}</td>
              <td>{g.stable_tasks ? g.all3 + '/' + g.stable_tasks : '待测'}</td>
            </tr>)}</tbody></table>
      </div>
      <details><summary>冻结协议与执行器回放</summary>
        <p>排除历史题 {d.excluded} 道，可抽样 {d.eligible} 道。协议 <code>{d.digest}</code></p>
        {Object.entries(d.archives).map(/* 完整哈希可复制核验。 */ ([arm, digest]) =>
          <p key={arm}>{arm} 组源码 <code>{digest}</code></p>)}
        {d.probes.map(/* 固定响应计数与真实推理隔离。 */ (p) =>
          <p key={p.arm}>{p.arm} 组 · {p.scripted_turns} 轮固定响应 · {p.tools} 次工具调用 · 文件核对通过</p>)}
      </details>
      <h2>工程可靠性</h2>
      {d.history.length > 0 && <details>
        <summary>历次结果与测试等待上限 · {d.history.length} 轮</summary>
        <p>下方分组只展示最后一轮。测试端等待上限不改变产品运行时限。</p>
        {d.history.map(/* 保留每个失败用例，避免只显示最后的通过数量。 */ (r, index) => (
          <div key={r.run}>
            <p>第 {index + 1} 轮 · {r.counts.passed ?? 0} 项通过 · HTTP {r.http_wait_seconds} 秒 ·
              恢复 {r.job_wait_seconds} 秒 · 项目 {r.project_wait_seconds} 秒</p>
            {r.failed.length > 0 && <pre>{r.failed.join('\n')}</pre>}
          </div>
        ))}
      </details>}
      {Array.from(categories).map(/* 每类只统计已执行并通过的检查。 */ (title) => {
        const rows = checks.filter(/* 不跨组计数。 */ (r) => r.category === title);
        return <details key={title}><summary>{title} · {rows.filter(/* 成功项。 */ (r) => r.status === 'passed').length} / {rows.length}</summary>
          {rows.map(/* 保留参数化用例名称以便精确重放。 */ (r) =>
            <p key={r.name}>{r.status === 'passed' ? '通过' : r.status === 'skipped' ? '跳过' : '未通过'} · {r.seconds} 秒 · <code>{r.name}</code></p>)}
        </details>;
      })}
      <CaseList cases={d.cases} />
    </>}
  </section>;
}
