import { useState, type FormEvent } from 'react';
import { Link, Navigate, useSearchParams } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import {
  ArrowLeftOutlined,
  ExperimentOutlined,
  PauseOutlined,
  PlayCircleOutlined,
} from '@ant-design/icons';
import { errorMessage, request } from '../api';
import { base, page, label, states, useLabChange, type Entry } from './labData';
import {
  charge,
  type Evolution,
  type EvolutionIndex,
  type FailureAnalysis,
  type Settings,
} from './evolution';
import { EvolutionResults } from './EvolutionResults';
import { EvolutionPatterns } from './EvolutionPatterns';
import { StrategyActivity } from './StrategyActivity';
import { EvolutionStudy } from './EvolutionStudy';
import './EvolutionLab.css';

const path = '/evolutions'; // 自进化目录和版本化控制操作。
const home = page + 'evolution'; // 刷新后保留独立入口。
const statusNames: Record<string, string> = {
  ...states,
  rolled_back: '已回滚',
  active: '已启用',
  superseded: '已替换',
  rejected: '已拒绝',
}; // 队列状态和人工决定分开展示。
const stages: Record<string, string> = {
  generate: '生成策略',
  screen: '回放筛选',
  dev: '开发集配对',
  test: '独立验收',
}; // 当前作业由后台推进，浏览器不触发下一步。
const actions: Record<string, string> = {
  start: '开始进化',
  resume: '继续进化',
  pause: '暂停',
  cancel: '终止',
  activate: '启用策略',
  reject: '拒绝',
  rollback: '回滚到上一版',
}; // 人工决定和历史使用相同的操作名称。

/** 由服务端按失败来源筛选的有效题集，防止手工选题泄漏同一缺陷。 */
interface Scope {
  project: string; // 仅允许本项目任务。
  proof?: string; // 本次来源列表和结论的快照，提交前必须仍然匹配。
  sources?: { issue_id: string; failed: number; signals: string[] }[]; // 仅工单来源提供，不包含问题原文或模型回复。
  analysis: FailureAnalysis; // 只读分析来源，不接触留出题。
  dev_cases: string[]; // 调优题。
  test_cases: string[]; // 排除同源后的独立题。
  conflicts: Record<string, string[]>; // 选择某道开发题后须排除的重复题面。
}

/** 根据 id 展示已保存任务或新建入口，entries 仅在新建时用于读取题名与预检状态。 */
export function EvolutionLab({ id, entries }: { id: string; entries: Entry[] }) {
  return <div className="evolution">{id ? <Run id={id} /> : <Catalog entries={entries} />}</div>;
}

/** 读取可见来源和最近任务。entries 来自评测题库，选择来源不执行项目代码或调用模型。 */
function Catalog({ entries }: { entries: Entry[] }) {
  const [params] = useSearchParams();
  const initial = params.get('issue'); // 从复盘入口带入工单，需在可见目录中再次核对。
  const [selected, choose] = useState(initial ? 'issue/' + initial : '');
  const [related, setRelated] = useState<string[]>([]); // 仅能追加与主工单同项目的可见工单。
  const query = useQuery({
    queryKey: ['lab', 'evolutions'],
    queryFn: /* 获取项目和失败来源。 */ () => request<EvolutionIndex>(base + path),
    refetchInterval: /* 活跃任务或独立研究会更新进度，页面始终只读研究。 */ (q) =>
      q.state.data?.study?.status === 'running' ||
      q.state.data?.items.some(
        /* 检查活跃项。 */ (item) => ['queued', 'running'].includes(item.status),
      )
        ? 3000
        : false,
  });
  const primary = query.data?.issues.find(/* 目录负责可见性。 */ issue => 'issue/' + issue.id === selected);
  const source = primary || query.data?.batches.some(/* 只接受目录中的开发集。 */ b => 'batch/' + b.id === selected) ? selected : '';
  const peers = primary ? query.data!.issues.filter(/* 不重复选择主工单。 */ i => i.project === primary.project && i.id !== primary.id) : [];
  const filters = new URLSearchParams();
  for (const id of related) filters.append('related', id);
  const requestPath = source + (filters.size ? '?' + filters.toString() : '');
  const scope = useQuery({
    queryKey: ['lab', 'evolution-scope', requestPath],
    queryFn: /* 按可见来源核验失败，不访问真实模型。 */ () =>
      request<Scope>(base + path + '/sources/' + requestPath),
    enabled: Boolean(source),
    retry: false,
  });
  if (query.error) return <p role="alert">{errorMessage(query.error)}</p>;
  const data = query.data;
  if (!data) return <p role="status">正在读取进化任务…</p>;
  return (
    <>
      <section className="lab-panel">
        <h2>从失败记录生成策略</h2>
        {data.issues.length + data.batches.length ? (
          <label className="evo-source">
            复盘来源
            <select
              value={source}
              onChange={/* 新来源独立加载，旧题目不保留。 */ (e) => { choose(e.target.value); setRelated([]); }}
            >
              <option value="">选择工单或开发集实验</option>
              {data.issues.map(
                /* 显示仓库避免混淆同名工单。 */ (i) => (
                  <option value={'issue/' + i.id} key={i.id}>
                    {i.project} / {i.title}
                  </option>
                ),
              )}
              {data.batches.map(
                /* 仅显示完成的开发批次。 */ (b) => (
                  <option value={'batch/' + b.id} key={b.id}>
                    {b.project} / {b.name} · {b.id.slice(0, 6)}
                  </option>
                ),
              )}
            </select>
          </label>
        ) : (
          <p>
            还没有可复盘的工单或开发集实验。<Link to="/issues">查看工单</Link> 或{' '}
            <Link to={page + 'cases'}>打开题库</Link>
          </p>
        )}
        {selected && !source && <p role="alert">该来源不可见或已用于留出验收，请重新选择。</p>}
        {primary && peers.length > 0 && <details className="evo-peers">
          <summary>联合复盘 · 已选 {related.length + 1} / 8 张工单</summary>
          <div>{peers.map(/* 一个工单只占一项，取消时重置选题。 */ issue => {
            const checked = related.includes(issue.id);
            return <label key={issue.id}><input type="checkbox" disabled={!checked && related.length >= 7}
              checked={checked} onChange={/* 增减同项目候选，不会自动运行。 */ () => setRelated(checked
                ? related.filter(/* 只移除当前项。 */ id => id !== issue.id) : [...related, issue.id])} />
              {issue.title} <small>{issue.id.slice(0, 8)}</small></label>;
          })}</div>
        </details>}
        {!source && (
          <p className="evo-muted">
            根据失败轨迹自动试验多代策略，独立验收通过后由你决定是否启用。
          </p>
        )}
        {scope.error && <p role="alert">{errorMessage(scope.error)}</p>}
        {scope.isLoading && <p role="status">核对失败记录和题目来源…</p>}
        {source && !scope.error && scope.data && (
          <Setup key={requestPath + (scope.data.proof ?? '')} scope={scope.data} entries={entries} source={source} />
        )}
      </section>
      {data.study && <EvolutionStudy study={data.study} />}
      <h2>进化记录</h2>
      {!data.items.length && (
        <p className="evo-muted">创建方案后可在这里查看进度、决定和历史版本。</p>
      )}
      {data.items.map(
        /* 进度和最终版本直达同一任务。 */ (item) => (
          <Link className="lab-list" key={item.id} to={home + '&id=' + item.id}>
            <strong>{item.project}</strong>
            <time dateTime={item.updated}>{new Date(item.updated).toLocaleString('zh-CN')}</time>
            <span>
              已试 {item.count} 代{item.best ? '，保留第 ' + item.best + ' 代' : ''}
            </span>
            <span>{item.pending_activation ? '待确认启用' : statusNames[item.status]}</span>
          </Link>
        ),
      )}
    </>
  );
}

/** 以 source 为起点，按 scope 从 entries 选择开发和独立题；提交只生成预览，不启动。 */
function Setup({ source, scope, entries }: { source: string; scope: Scope; entries: Entry[] }) {
  const [checked, set] = useState<string[]>([]); // 只提交当前页仍可见的题目。
  const [unit, price] = useState(''); // 切换单位必清金额，防止点数被当成美元分。
  const [kind, key] = source.split('/'); // 已核验的来源，可从当前预览返回工单或开发批次。
  const change = useLabChange();
  const options = entries.filter(
    /* 只显示当前版本的行为题。 */ (e) =>
      e.project === scope.project && !e.archived && e.mode === 'validation',
  );
  const dev = options.filter(/* 题库分区不能由界面改写。 */ (e) => scope.dev_cases.includes(e.id));
  const conflicts = new Set(
    checked.flatMap(/* 排除重复公开题面。 */ (id) => scope.conflicts[id] ?? []),
  );
  const test = options.filter(
    /* 留出题与开发题必须独立。 */ (e) => scope.test_cases.includes(e.id) && !conflicts.has(e.id),
  );
  const selected = [...dev, ...test].filter(
    /* 已归档题不会跟随提交。 */ (e) => checked.includes(e.id),
  );
  const preflightLimit = selected.length > 100; // 单次本地预检最多接收 100 道题，可分批完成。
  const certified = selected.every(/* 当前版本证书。 */ (e) => e.preflight?.valid);
  const complete = ['dev', 'test'].every(
    /* 至少各一道题。 */ (split) => selected.some(/* 逐题核对。 */ (e) => e.split === split),
  );

  /** 根据 entry 变更选择，移除与新增开发题冲突的留出题，避免取消后悄悄重新选中。 */
  function toggle(entry: Entry) {
    const omit = scope.conflicts[entry.id] || [];
    set(
      checked.includes(entry.id)
        ? checked.filter(/* 取消当前项。 */ (id) => id !== entry.id)
        : [...checked.filter(/* 移除同源留出题。 */ (id) => !omit.includes(id)), entry.id],
    );
  }

  /** 本地预检会运行选中题的测试脚本，只在用户明确确认后执行。 */
  function preflight() {
    if (window.confirm('确认在本地运行选中题目的原版、参考修复和独立检查脚本？'))
      change.mutate({
        path: '/preflight',
        body: { cases: selected.map(/* 发送题号。 */ (e) => e.id), approved: true },
      });
  }

  /** 读出 event 中的表单数值并提交冻结范围；选项不完整或尚未通过预检时保持原页。 */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!complete || !certified || change.isPending) return;
    const data = new FormData(event.currentTarget);
    /** 读取表单中 name 对应的必填正整数。 */
    const number = (name: string) => Number(data.get(name));
    /** 返回已选择的 split 分区题号，按题库固定顺序发出。 */
    const ids = (split: string) =>
      selected.filter(/* 限定分区。 */ (e) => e.split === split).map(/* 只传题号。 */ (e) => e.id);
    const settings: Settings = {
      source: kind === 'issue' ? {
        issue_id: key,
        ...(scope.proof ? { proof: scope.proof, related: scope.sources?.slice(1).map(
          /* 以宿主实际核对的顺序冻结，而非读取当前复选框。 */ row => row.issue_id) ?? [] } : {}),
      } : { batch_id: key },
      dev_cases: ids('dev'),
      test_cases: ids('test'),
      rounds: number('rounds'),
      patience: number('patience'),
      repeats: number('repeats'),
      max_model_calls: number('calls'),
      max_known_tokens: number('tokens'),
      max_seconds: number('seconds'),
      max_cost_cents: unit === 'cents' ? number('cost') : null,
      max_cost_credits: unit === 'credits' ? number('cost') : null,
    };
    change.mutate({ path, body: settings, to: 'evolution&id={id}' });
  }

  return (
    <form onSubmit={submit}>
      {scope.sources?.map(/* 区分工程失败和人工判断，链接可复查本地证据。 */ row =>
        <div className="lab-row" key={row.issue_id}>
          <Link to={page + 'history&issue=' + row.issue_id + '&project=' + encodeURIComponent(scope.project)}>
            工单 {row.issue_id.slice(0, 8)}
          </Link>
          <span>{row.failed} 条失败 · {row.signals.join('、')}</span>
        </div>)}
      <div className="lab-row">
        <span>{scope.analysis.runs} 条有效轨迹，生成时使用匿名摘要和开发反馈。</span>
        {kind === 'issue' ? (
          <Link
            to={page + 'history&issue=' + key + '&project=' + encodeURIComponent(scope.project)}
          >
            查看来源工单
          </Link>
        ) : (
          <Link to={page + 'report&id=' + key}>查看来源实验</Link>
        )}
      </div>
      <EvolutionPatterns analysis={scope.analysis} />
      <div className="evo-splits">
        {[dev, test].map(
          /* 两组题分区选择并独立检查。 */ (cases, i) => (
            <section key={i}>
              <h3>{i ? '留出集' : '开发集'}</h3>
              <p>{i ? '仅最终策略与初始基线对照' : '每代与父版本对照'}</p>
              {!cases.length && (
                <p>
                  没有可选题。
                  <Link to={page + 'cases&project=' + encodeURIComponent(scope.project)}>
                    去题库
                  </Link>
                </p>
              )}
              {cases.map(
                /* 题目始终显示预检状态。 */ (entry) => (
                  <label key={entry.id}>
                    <input
                      type="checkbox"
                      checked={checked.includes(entry.id)}
                      onChange={/* 切换当前题。 */ () => toggle(entry)}
                    />
                    <span>{entry.title}</span>
                    <small>
                      {entry.preflight?.valid
                        ? '已通过'
                        : entry.preflight?.reasons.length
                          ? '预检失败'
                          : '待预检'}
                    </small>
                  </label>
                ),
              )}
            </section>
          ),
        )}
      </div>
      <div className="lab-row">
        <button
          type="button"
          disabled={!selected.length || preflightLimit || change.isPending}
          onClick={preflight}
        >
          预检所选题目
        </button>
        {!complete && <span>开发集和留出集各选至少一题</span>}
        {preflightLimit && !certified && <span>一次最多预检 100 道题，请分批选择。</span>}
      </div>
      {selected.map(
        /* 只呈现用户选中且失败的可操作原因。 */ (entry) =>
          !entry.preflight?.valid && entry.preflight?.reasons.length ? (
            <p role="alert" key={entry.id}>
              {entry.title} · {entry.preflight.reasons.join('，')}
            </p>
          ) : null,
      )}
      <h3>轮次与总预算</h3>
      <div className="lab-grid evo-settings">
        <label>
          最多进化代数
          <input name="rounds" type="number" defaultValue={3} min={1} max={12} required />
        </label>
        <label>
          连续未提升停止代数
          <input name="patience" type="number" defaultValue={2} min={1} max={12} required />
        </label>
        <label>
          每题每组重复次数
          <input name="repeats" type="number" defaultValue={1} min={1} max={10} required />
        </label>
        <label>
          模型请求上限
          <input name="calls" type="number" defaultValue={320} min={1} max={20000} required />
        </label>
        <label>
          已用 Token 停止线
          <input name="tokens" type="number" defaultValue={4000000} min={1} required />
        </label>
        <label>
          执行时限（秒）
          <input name="seconds" type="number" defaultValue={3600} min={1} max={86400} required />
        </label>
        <label>
          计费单位
          <select value={unit} onChange={/* 重置金额。 */ (e) => price(e.target.value)}>
            <option value="">不设金额上限</option>
            <option value="cents">美分</option>
            <option value="credits">点数</option>
          </select>
        </label>
        <label>
          总金额上限
          <input key={unit} type="number" name="cost" min={1} required={!!unit} disabled={!unit} />
        </label>
      </div>
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      <div className="lab-row">
        <button className="lab-main" disabled={!complete || !certified || change.isPending}>
          <ExperimentOutlined aria-hidden />
          生成方案预览
        </button>
        <span>预览不会调用模型</span>
      </div>
    </form>
  );
}

/** 从详情 id 轮询后台正在推进的阶段，结束后停止轮询；不从浏览器循环创建请求。 */
function Run({ id }: { id: string }) {
  const change = useLabChange();
  const url = path + '/' + id;
  const query = useQuery({
    queryKey: ['lab', 'evolution', id],
    queryFn: /* 获取后端核对过的结果。 */ () => request<Evolution>(base + url),
    refetchInterval: /* 结束或暂停后不轮询。 */ (q) =>
      ['queued', 'running'].includes(q.state.data?.status ?? '') ? 1500 : false,
  });
  const item = query.data;
  if (query.error)
    return (
      <p role="alert">
        {errorMessage(query.error)} <Link to={home}>返回进化记录</Link>
      </p>
    );
  if (!item) return <p role="status">正在读取进化记录…</p>;
  if (item.target === 'review') return <Navigate replace to={home + '&kind=review&id=' + id} />;
  const { plan, status, progress, usage } = item;
  const busy = ['queued', 'running'].includes(status);
  const preparing = ['ready', 'paused'].includes(status);
  const config = plan?.config;
  const maxTrials = config
    ? 2 * config.repeats * (config.rounds * config.dev_cases.length + config.test_cases.length)
    : 0;
  const stale = plan && plan.epoch !== item.current_epoch && (preparing || status === 'completed');
  const locked = change.isPending || !!item.control;
  /** 对当前版本执行 action，note 仅作为人工决定依据；启动确认只适用于此时展示的冻结方案。 */
  function act(action: string, note = '') {
    if (
      !item ||
      change.isPending ||
      (item.control && (item.control === 'cancel' || action !== 'cancel'))
    )
      return;
    if (action === 'cancel' && !window.confirm('终止这次进化？已产生的调用和结果会保留。')) return;
    change.mutate({
      path: url,
      body: {
        action,
        note,
        version: item.version,
        digest: item.digest,
        confirmed: ['start', 'resume'].includes(action),
      },
    });
  }

  return (
    <>
      <Link className="evaluation-back" to={home}>
        <ArrowLeftOutlined aria-hidden />
        进化记录
      </Link>
      <div className="lab-row">
        <h2>{item.project}</h2>
        <span role="status">
          {item.eligible ? '待确认启用' : statusNames[status]}
          {busy && stages[item.stage] ? ' · ' + stages[item.stage] : ''}
          {(busy || status === 'paused') && progress
            ? ' ' + progress.done + ' / ' + progress.total
            : ''}
        </span>
        {item.job && (
          <Link className="lab-push" to={'/jobs/' + item.job}>
            队列记录
          </Link>
        )}
        {busy && (
          <button disabled={locked} onClick={/* 等待本次调用或试次结算。 */ () => act('pause')}>
            <PauseOutlined aria-hidden />
            暂停
          </button>
        )}
        {(busy || preparing || status === 'blocked') && (
          <button
            disabled={change.isPending || item.control === 'cancel'}
            onClick={/* 终止不删除证据。 */ () => act('cancel')}
          >
            终止
          </button>
        )}
      </div>
      {item.control && (
        <p role="status">等待当前调用或试次结束后{item.control === 'cancel' ? '终止' : '暂停'}。</p>
      )}
      {stale && <p role="alert">项目基线已更新，请按最新版本重新创建方案。</p>}
      {item.reason && <p role={status === 'blocked' ? 'alert' : 'status'}>{label(item.reason)}</p>}
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      {plan && config && usage && (
        <>
          <section className="lab-panel evo-plan">
            <div className="lab-row">
              <h3>
                {plan.engine.provider} / {plan.engine.model}
              </h3>
              <span>
                基线 v{plan.epoch}　最多 {config.rounds} 代　连续 {config.patience} 代未提升停止
              </span>
            </div>
            <div className="lab-row">
              {config.source.related?.map(/* 补充来源各自对应自己的运行。 */ issue =>
                <Link key={issue} to={page + 'history&issue=' + issue + '&project=' + encodeURIComponent(item.project)}>
                  联合复盘 {issue.slice(0, 8)}
                </Link>)}
              {config.source.issue_id ? (
                <Link
                  to={
                    page +
                    'history&issue=' +
                    config.source.issue_id +
                    '&project=' +
                    encodeURIComponent(item.project)
                  }
                >
                  查看来源工单
                </Link>
              ) : (
                <Link to={page + 'report&id=' + config.source.batch_id}>查看来源实验</Link>
              )}
              <span className="evo-muted">方案 {item.digest.slice(0, 10)}</span>
            </div>
            <EvolutionPatterns analysis={plan.analysis} />
            <dl className="evo-budget">
              <div>
                <dt>请求（提议及纠错 {usage.generated} 次）</dt>
                <dd>
                  {usage.calls} / {config.max_model_calls}
                </dd>
              </div>
              <div>
                <dt>已结算 Token</dt>
                <dd>
                  {usage.tokens.toLocaleString()} / {config.max_known_tokens.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt>执行时间（秒）</dt>
                <dd>
                  {Math.ceil(usage.seconds)} / {config.max_seconds}
                </dd>
              </div>
              <div>
                <dt>计费</dt>
                <dd>
                  {charge(usage.cost, usage.unit)}
                  {config.max_cost_cents
                    ? ' / ' + config.max_cost_cents + ' 美分'
                    : config.max_cost_credits
                      ? ' / ' + config.max_cost_credits + ' 点'
                      : ' · 无金额上限'}
                </dd>
              </div>
            </dl>
            {usage.pending > 0 && (
              <p className="evo-warn">有 {usage.pending} 次调用待核账，未计入已结算用量。</p>
            )}
            <details open={status === 'ready'}>
              <summary>
                开发题 {config.dev_cases.length} 道，留出题 {config.test_cases.length} 道，每题每组{' '}
                {config.repeats} 次，最多 {maxTrials} 次试验
              </summary>
              <div className="evo-splits">
                {(['dev', 'test'] as const).map(
                  /* 核实冻结题目，避免在后续版本上误审批。 */ (split) => (
                    <section key={split}>
                      <h3>{split === 'dev' ? '开发集' : '独立留出集'}</h3>
                      {Object.entries(plan.bindings[split]).map(
                        /* 保留原题号和标题。 */ ([key, b]) => (
                          <p key={key}>{b.title}</p>
                        ),
                      )}
                    </section>
                  ),
                )}
              </div>
            </details>
            {!plan.workspace && <p className="evo-warn">内置样本仅供演练，不能启用到项目。</p>}
            {preparing && !stale && (
              <Consent
                key={item.version}
                disabled={locked}
                action={status === 'ready' ? 'start' : 'resume'}
                act={act}
              />
            )}
          </section>
          <EvolutionResults item={item} />
        </>
      )}
      {plan && item.active_digest && <StrategyActivity key={item.id} id={item.id} />}
      {!plan && <p>来源会话已移入回收站，相关证据已隐藏。</p>}
      {['completed', 'active', 'blocked'].includes(status) && (
        <Decision key={item.version} item={item} disabled={locked} act={act} />
      )}
      {item.history.length > 0 && (
        <section className="lab-panel">
          <h3>决定记录</h3>
          {item.history.map(
            /* 决定理由保留原文。 */ (h) => (
              <p key={h.at}>
                {new Date(h.at).toLocaleString('zh-CN')}　{actions[h.action]}　{h.note}
              </p>
            ),
          )}
        </section>
      )}
    </>
  );
}

/** 操作只使用页面当前的任务和版本，后端再次检查权限、准入与摘要。 */
interface Controls {
  disabled: boolean; // 有请求在途时禁止重复提交。
  act: (action: string, note?: string) => void; // 操作名称和可选的非空人工理由。
}

/** 用户勾选后才允许执行 action。disabled 屏蔽重复请求，act 提交本次冻结的启动或继续命令。 */
function Consent({ disabled, action, act }: Controls & { action: string }) {
  const [confirmed, check] = useState(false); // 每次开始或恢复需重新确认。
  return (
    <div className="evo-consent">
      <label>
        <input
          type="checkbox"
          checked={confirmed}
          onChange={/* 只授权此版本。 */ (e) => check(e.target.checked)}
        />
        同意在此预算内发送匿名轨迹摘要、公开题面和必要代码给所选模型，并在本地执行检查。每代提议最多自动纠错一次，调用可能产生费用。
      </label>
      <button
        className="lab-main"
        disabled={disabled || !confirmed}
        onClick={/* 已核对上限后发出指令。 */ () => act(action)}
      >
        <PlayCircleOutlined aria-hidden />
        {actions[action]}
      </button>
    </div>
  );
}

/** 对 item 展示唯一允许的人工决定集合。切换版本即清空理由，disabled 时 act 不会被触发。 */
function Decision({ item, disabled, act }: Controls & { item: Evolution }) {
  const [note, edit] = useState(''); // 只在当前候选和当前版本有效。
  const active = item.status === 'active';
  const blocked = disabled || !note.trim();
  return (
    <section className="lab-panel">
      <h3>{active ? '当前启用版本 v' + item.current_epoch : '人工决定'}</h3>
      {item.eligible && (
        <p>启用第 {item.best} 代后，仅影响此项目新入队的工单。已排队或接续的工单保持原版本。</p>
      )}
      <textarea
        aria-label="决定依据"
        placeholder="填写决定依据"
        maxLength={800}
        value={note}
        onChange={/* 提交异常时保留原文供核对。 */ (e) => edit(e.target.value)}
      />
      <div className="lab-row">
        {active ? (
          <button disabled={blocked} onClick={/* 回退当前项目版本。 */ () => act('rollback', note)}>
            {actions.rollback}
          </button>
        ) : (
          <>
            {item.eligible && (
              <button
                className="lab-main"
                disabled={blocked}
                onClick={/* 只有明确选择才启用。 */ () => act('activate', note)}
              >
                {actions.activate}
              </button>
            )}
            <button
              disabled={blocked}
              onClick={/* 保留证据并结束本次决策。 */ () => act('reject', note)}
            >
              {actions.reject}
            </button>
          </>
        )}
      </div>
    </section>
  );
}
