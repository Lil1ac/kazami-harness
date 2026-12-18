import { useState, type FormEvent } from 'react';
import { Link, Navigate, useNavigate } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { errorMessage, request } from '../api';
import { send } from './issueBook';
import { base, page, label } from './labData';
import { charge } from './evolution';
import { reviewHome, statuses, term, type Catalog, type Task } from './reviewPolicy';
import { ReviewResults, Patterns, UseHistory } from './ReviewResults';
import './ReviewEvolution.css';

const catalog = base + '/review-evolutions'; // 新建方案只做只读核验和本地冻结。
const limits = [
  ['rounds', '最多进化代数', 3, 1, 12],
  ['patience', '连续未提升停止次数', 2, 1, 12],
  ['repeats', '每题每组重复次数', 1, 1, 10],
  ['min_families', '留出题族下限', 3, 2, 100],
  ['tolerance', '精确率或召回率可下降（百分点）', 0, 0, 10],
  ['overhead', 'Token 与费用可增加（%）', 20, 0, 100],
  ['max_model_calls', '请求总上限', 320, 1, 20000],
  ['max_known_tokens', '已结算 Token 停止线', 4000000, 1, undefined],
  ['max_seconds', '执行时限（秒）', 3600, 1, 86400],
] as const; // 与宿主的预览约束一致，最终以冻结内容为准。

/** 展示 id 的审阅进化任务，或在目录中预选来自 PR 页的 report。 */
export function ReviewEvolution({ id, report }: { id: string; report: string }) {
  const index = useQuery({
    queryKey: ['lab', 'review-evolutions'],
    enabled: !id,
    queryFn: /* 拉取可见目录，不触发评分。 */ () => request<Catalog>(catalog),
    refetchInterval: /* 有活动任务时刷新版本和状态。 */ (q) =>
      q.state.data?.items.some(/* 只轮询在途项。 */ (r) => ['queued', 'running'].includes(r.status))
        ? 2500
        : false,
  });
  if (id)
    return (
      <div className="evolution review-rsi">
        <Run id={id} />
      </div>
    );
  if (!index.data)
    return index.error ? (
      <p role="alert">{errorMessage(index.error)}</p>
    ) : (
      <p role="status">读取审阅记录…</p>
    );
  return (
    <div className="evolution review-rsi">
      <Setup data={index.data} report={report} />
    </div>
  );
}

/** 以 data 约束项目及复盘来源，用 report 首次预选；不自动启用任何策略。 */
function Setup({ data, report }: { data: Catalog; report: string }) {
  const navigate = useNavigate();
  const origin = data.reports.find(/* 不信任 URL 中的编号。 */ (r) => r.id === report);
  const failures = data.reports.filter(
    /* 需要至少一条真实失败。 */ (r) => r.metrics.false_positives + r.metrics.false_negatives > 0,
  );
  const [project, setProject] = useState(
    origin?.project ||
      failures[0]?.project ||
      data.samples[0]?.project ||
      data.items[0]?.project ||
      '',
  );
  const [unit, setUnit] = useState('');
  const samples = data.samples.filter(/* 切换项目时清空选择。 */ (s) => s.project === project);
  const sources = data.reports.filter(
    /* 正确审阅可作为对照一同选中。 */ (r) => r.project === project,
  );
  const projects = [
    ...new Set([...data.samples, ...data.items].map(/* 使用唯一项目编号。 */ (row) => row.project)),
  ];
  const create = useMutation({
    mutationFn: /* 仅发送选择和限制，评分结果一律由后台读取。 */ (body: object) =>
      send<Task>(catalog, body),
    onSuccess: /* 进入已经冻结的版本。 */ (task) => void navigate(reviewHome + '&id=' + task.id),
  });
  const [problem, setProblem] = useState('');
  /** 从 event 读取当前选择，先验证来源与分区，校验通过后只创建方案预览。 */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const reports = form.getAll('reports');
    const dev_cases = form.getAll('dev');
    const test_cases = form.getAll('test');
    if (!failures.some(/* 正确样本本身不是失败。 */ (r) => reports.includes(r.id)))
      return setProblem('至少选择一份有误报或漏报的开发报告。');
    if (!dev_cases.length || !test_cases.length)
      return setProblem('开发集和留出集各需至少一份标注样本。');
    setProblem('');
    create.mutate({
      reports,
      dev_cases,
      test_cases,
      ...Object.fromEntries(
        limits.map(/* 读取当前实际的整数限制。 */ ([key]) => [key, Number(form.get(key))]),
      ),
      ...(unit ? { ['max_cost_' + unit]: Number(form.get('amount')) } : {}),
    });
  }
  return (
    <>
      <div className="lab-row">
        <h2>审阅策略进化</h2>
        {!!projects.length && (
          <select
            aria-label="审阅项目"
            value={project}
            onChange={
              /* 表单按项目重建。 */ (e) => {
                setProject(e.target.value);
                setUnit('');
                setProblem('');
                create.reset();
              }
            }
          >
            {projects.map(
              /* 不合并同名仓库。 */ (key) => (
                <option key={key}>{key}</option>
              ),
            )}
          </select>
        )}
        <Link className="lab-push" to={page + 'review'}>
          前往 PR 评测
        </Link>
      </div>
      {report && !origin && <p role="alert">来源不可用，请核对分区和未决根因。</p>}
      {data.items
        .filter(/* 只展示当前项目，保留无来源时的回滚入口。 */ (r) => r.project === project)
        .map(
          /* 故障和已拒绝任务也保留原始记录。 */ (r) => (
            <Link className="lab-list" key={r.id} to={reviewHome + '&id=' + r.id}>
              <strong>
                {r.status === 'active' ? '项目策略 V' + r.epoch : '审阅实验 · ' + r.id.slice(0, 8)}
              </strong>
              <span>
                {r.best ? '保留第 ' + r.best + ' 代' : '尚无入选策略'} · {r.count} 代
              </span>
              <time>{new Date(r.updated).toLocaleString()}</time>
              <b>{statuses[r.status]}</b>
            </Link>
          ),
        )}
      {!sources.length ? (
        <div className="lab-panel">
          <h3>还没有可复盘的开发报告</h3>
          <p>
            在 PR 评测中选择开发题，冻结缺陷标注，再提交审阅意见。位置相交的意见需要先复核根因。
          </p>
        </div>
      ) : (
        <form key={project} className="lab-panel" onSubmit={submit}>
          <h2>选择复盘报告</h2>
          <div className="rr-choices">
            {sources.map(
              /* 只默认勾选从已打开的评分报告带入的来源。 */ (r) => (
                <label key={r.id}>
                  <input
                    type="checkbox"
                    name="reports"
                    value={r.id}
                    defaultChecked={r.id === report}
                  />
                  <span>
                    {r.title} · {r.id.slice(0, 8)}
                    <small>
                      漏报 {r.metrics.false_negatives} · 误报 {r.metrics.false_positives} ·{' '}
                      {new Date(r.updated).toLocaleString()}
                    </small>
                  </span>
                </label>
              ),
            )}
          </div>
          <div className="lab-columns">
            {(['dev', 'test'] as const).map(
              /* 两个数据分区无互换入口。 */ (split) => (
                <section key={split}>
                  <h2>{split === 'dev' ? '开发集' : '独立留出集'}</h2>
                  <div className="rr-choices">
                    {!samples.some(/* 只统计相同分区。 */ (s) => s.split === split) && (
                      <p>暂无已冻结的样本</p>
                    )}
                    {samples
                      .filter(/* 已用留出仍展示禁选原因。 */ (s) => s.split === split)
                      .map(
                        /* 区分同一题目不同标注版本。 */ (s) => (
                          <label key={s.id}>
                            <input
                              type="checkbox"
                              value={s.id}
                              name={split}
                              disabled={s.used}
                              defaultChecked={!s.used && origin?.sample === s.id}
                            />
                            <span>
                              {s.title}
                              <small>
                                {s.positive ? '有缺陷' : '无缺陷'} · {s.id.slice(0, 8)}
                                {s.used && ' · 与已使用的另一分区或留出题同源'}
                              </small>
                            </span>
                          </label>
                        ),
                      )}
                  </div>
                </section>
              ),
            )}
          </div>
          <p>
            独立验收只运行一次。两组题都需包含有缺陷和无缺陷的样本，题族不足或使用演示题时仅供探索。
          </p>
          <details>
            <summary>进化轮次、晋升门槛与预算</summary>
            <div className="lab-grid">
              {limits.map(
                /* 最终仍由服务端校验边界。 */ ([key, label, initial, min, max]) => (
                  <label key={key}>
                    {label}
                    <input
                      type="number"
                      required
                      name={key}
                      min={min}
                      max={max}
                      defaultValue={initial}
                    />
                  </label>
                ),
              )}
              <label>
                计费单位
                <select
                  value={unit}
                  onChange={/* 更换单位时金额清空。 */ (e) => setUnit(e.target.value)}
                >
                  <option value="">不设金额上限</option>
                  <option value="cents">美分</option>
                  <option value="credits">点数</option>
                </select>
              </label>
              <label>
                金额上限
                <input
                  key={unit}
                  type="number"
                  name="amount"
                  min={1}
                  disabled={!unit}
                  required={!!unit}
                />
              </label>
            </div>
          </details>
          {(problem || create.error) && <p role="alert">{problem || errorMessage(create.error)}</p>}
          <div className="lab-row">
            <button className="lab-main" disabled={create.isPending}>
              生成方案预览
            </button>
            <span>预览不调用模型</span>
          </div>
        </form>
      )}
    </>
  );
}

/** 按 id 读取真实任务，控制动作必须带当前版本及方案摘要。 */
function Run({ id }: { id: string }) {
  const cache = useQueryClient();
  const url = base + '/evolutions/' + id;
  const key = ['lab', 'review-task', id];
  const query = useQuery({
    queryKey: key,
    queryFn: /* 读取任务不会重复发单。 */ () => request<Task>(url),
    refetchInterval: /* 在途任务每两秒刷新阶段。 */ (q) =>
      ['running', 'queued'].includes(q.state.data?.status || '') ? 2000 : false,
  });
  const [consent, allow] = useState(false);
  const [note, edit] = useState('');
  const change = useMutation({
    mutationFn: /* 把所见版本随操作一起提交，避免刷新后悄悄覆盖。 */ (body: object) =>
      send<Task>(url, body),
    onSuccess: /* 发布后使下一次打开的原工单刷新策略。 */ (data) => {
      cache.setQueryData(key, data);
      void cache.invalidateQueries({ queryKey: ['lab', 'review-evolutions'] });
      void cache.invalidateQueries({ queryKey: ['issue-diff'] });
      allow(false);
      edit('');
    },
    onError: /* 过期操作只能重新核对。 */ () => {
      allow(false);
      void query.refetch();
    },
  });
  const item = query.data;
  if (!item)
    return query.error ? (
      <p role="alert">{errorMessage(query.error)}</p>
    ) : (
      <p role="status">读取审阅策略…</p>
    );
  if (item.target === 'repair') return <Navigate replace to={page + 'evolution&id=' + id} />;
  const { plan, usage, progress, status } = item;
  const c = plan?.config;
  const busy = ['running', 'queued'].includes(status);
  const start = status === 'ready' || status === 'paused';
  const controls =
    status === 'active'
      ? ['rollback']
      : ['ready', 'completed', 'blocked'].includes(status)
        ? [...(item.eligible ? ['activate'] : []), 'reject']
        : [];
  const locked = change.isPending || !!item.control;
  /** 按当前快照发送 action，仅开始和继续需要模型调用确认。 */
  function submit(action: string) {
    change.mutate({
      action,
      version: item!.version,
      digest: item!.digest,
      confirmed: consent,
      note: note.trim(),
    });
  }
  const labels: Record<string, string> = {
    activate: '启用审阅策略',
    reject: '拒绝',
    rollback: '回滚到上一版',
  };
  return (
    <>
      <Link to={reviewHome}>返回审阅策略</Link>
      <div className="lab-row">
        <h2>
          {item.project} · {statuses[status]}
        </h2>
        <span>{item.current_epoch ? '项目版本 V' + item.current_epoch : '当前为基础策略'}</span>
        {item.job && (
          <Link className="lab-push" to="/jobs">
            打开作业队列
          </Link>
        )}
      </div>
      {plan && plan.epoch !== item.current_epoch && (start || status === 'completed') && (
        <p role="alert">项目基线已更新，请重新创建方案。</p>
      )}
      {plan && c && (
        <section className="lab-panel">
          <h3>
            {plan.engine.provider} · {plan.engine.model}
          </h3>
          <p>
            {c.reports.length} 份复盘报告 · 开发 {c.dev_cases.length} 题 · 留出{' '}
            {c.test_cases.length} 题 · 每组各 {c.repeats} 次
          </p>
          <p>
            最多 {c.rounds} 代，连续 {c.patience} 代未提升停止。共用 {c.max_model_calls}{' '}
            次模型请求、{c.max_known_tokens.toLocaleString()} Token 和 {c.max_seconds} 秒。
            {c.max_cost_cents
              ? c.max_cost_cents + ' 美分'
              : c.max_cost_credits
                ? c.max_cost_credits + ' 点'
                : '未设置金额上限'}
            。
          </p>
          <details>
            <summary>核对样本、初始策略和验收要求</summary>
            <p>
              基线 V{plan.epoch} · {term(plan.baseline.dimensions)} ·{' '}
              {term(plan.baseline.reasoning)}
            </p>
            <p>
              证据要求 · {term(plan.baseline.evidence)}　合并重复意见 ·{' '}
              {term(plan.baseline.deduplicate)}　抑制猜测 ·{' '}
              {term(plan.baseline.suppress_speculation)}
            </p>
            {plan.baseline.guidance && <p>{plan.baseline.guidance}</p>}
            <p>
              精确率和召回率最多下降 {c.tolerance} 个百分点，Token 和费用最多增长 {c.overhead}
              %，留出题族至少 {c.min_families} 个。
            </p>
            <div className="lab-row">
              {c.reports.map(
                /* 报告由已确认材料登记。 */ (r) => (
                  <Link key={r} to={page + 'review&id=' + r}>
                    复盘 {r.slice(0, 8)}
                  </Link>
                ),
              )}
            </div>
            {[...c.dev_cases, ...c.test_cases].map(
              /* 不显示隐藏缺陷正文。 */ (s) => (
                <div key={s}>
                  {plan.bindings[s].split === 'dev' ? '开发' : '留出'} · {plan.bindings[s].title} ·{' '}
                  {s.slice(0, 8)}
                </div>
              ),
            )}
          </details>
          <Patterns data={plan.analysis} />
          {usage && (
            <p>
              已用 {usage.calls} 次请求（提议 {usage.generated} · 审阅 {usage.reviewed} · 根因复核{' '}
              {usage.judged}） · {usage.tokens.toLocaleString()} Token ·{' '}
              {charge(usage.cost, usage.unit)} · {usage.seconds.toFixed(1)} 秒
              {usage.pending > 0 && ' · 待核实 ' + usage.pending + ' 次'}
            </p>
          )}
          {busy && (
            <p role="status">
              {item.control
                ? '等待在途请求结束'
                : item.stage === 'test'
                  ? '独立验收'
                  : item.stage === 'dev'
                    ? '开发配对'
                    : '生成策略'}
              {progress &&
                ' · ' +
                  progress.done +
                  '/' +
                  progress.total +
                  (progress.judging ? ' · 复核根因' : '')}
            </p>
          )}
          {item.reason && <p role="status">{label(item.reason)}</p>}
          {start && (
            <label>
              <input
                type="checkbox"
                checked={consent}
                onChange={/* 只授权当前方案和预算。 */ (e) => allow(e.target.checked)}
              />
              确认按上述预算调用模型，发送匿名复盘、脱敏题面与差异，并向独立复核请求提供重叠标注和局部代码
            </label>
          )}
          <div className="lab-row">
            {start && (
              <button
                className="lab-main"
                disabled={locked || !consent || plan.epoch !== item.current_epoch}
                onClick={
                  /* 继续时必须再次确认。 */ () => submit(status === 'ready' ? 'start' : 'resume')
                }
              >
                {status === 'ready' ? '开始进化' : '继续进化'}
              </button>
            )}
            {busy && (
              <button
                disabled={locked}
                onClick={/* 允许已在途的请求结算。 */ () => submit('pause')}
              >
                暂停
              </button>
            )}
            {(busy || status === 'paused') && (
              <button disabled={locked} onClick={/* 保留已产生证据。 */ () => submit('cancel')}>
                终止任务
              </button>
            )}
          </div>
        </section>
      )}
      {!plan && <p>原始材料已不可用，不能继续或启用。</p>}
      {item.stop && <p>{item.stop}</p>}
      <ReviewResults task={item} />
      {!!controls.length && (
        <section className="lab-panel">
          <label>
            决定依据
            <textarea
              rows={2}
              maxLength={800}
              value={note}
              onChange={/* 只用于决策留痕。 */ (e) => edit(e.target.value)}
            />
          </label>
          <div className="lab-row">
            {controls.map(
              /* 后端复查代次、回执和验收，不能从页面强行启用。 */ (action) => (
                <button
                  key={action}
                  className={action === 'activate' ? 'lab-main' : ''}
                  disabled={locked || !note.trim()}
                  onClick={/* 明确选择本次决定。 */ () => submit(action)}
                >
                  {labels[action]}
                </button>
              ),
            )}
          </div>
        </section>
      )}
      {(query.error || change.error) && (
        <p role="alert">{errorMessage(change.error || query.error)}</p>
      )}
      {plan && ['active', 'rolled_back', 'superseded'].includes(status) && <UseHistory id={id} />}
      {item.history?.map(
        /* 人工决定保留原始顺序。 */ (h) => (
          <p key={h.at}>
            {labels[h.action]} · {new Date(h.at).toLocaleString()} · {h.note}
          </p>
        ),
      )}
    </>
  );
}
