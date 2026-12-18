import { useState, type FormEvent } from 'react';
import { ArrowLeftOutlined, ExperimentOutlined, InboxOutlined, PlusOutlined, SearchOutlined } from '@ant-design/icons';
import { Link, useSearchParams } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { errorMessage, request } from '../api';
import {
  base,
  page,
  label,
  modes,
  states,
  words,
  useLabChange,
  type Draft,
  type Arm,
  type Index,
  type Project,
  type Entry,
} from './labData';
import { Report, History, Checks } from './LabReport';
import { Studies, ReviewSession } from './LabStudy';
import { ReviewLab } from './ReviewLab';
import { EvolutionLab } from './EvolutionLab';
import { ReviewEvolution } from './ReviewEvolution';
import { reviewHome } from './reviewPolicy';
import './Lab.css';

/** 将题库、历史报告、审阅入口放在现有评测页内；盲评入口不请求题库。 */
export function Lab() {
  const [params] = useSearchParams();
  const reviewMode = params.get('kind') === 'review'; // 两类进化共享分区，任务可单独收藏。
  const tab = params.get('lab') || 'cases',
    id = params.get('id') || '';
  const query = useQuery({
    queryKey: ['lab', 'index'],
    queryFn: /* 只读目录。 */ () => request<Index>(base),
    enabled: ['cases', 'experiments', 'edit', 'study'].includes(tab) || (tab === 'evolution' && !id && !reviewMode) || (tab === 'review' && !id),
    refetchInterval: /* 有未结算批次时更新列表。 */ (q) =>
      tab === 'experiments' &&
      q.state.data?.experiments.some(
        /* 活跃状态。 */ (b) => ['queued', 'running'].includes(b.status),
      )
        ? 2000
        : false,
  });
  if (tab === 'read')
    return (
      <section className="evaluations lab">
        <ReviewSession id={id} />
      </section>
    );
  const data = query.data;
  const section =
    (
      { report: 'experiments', edit: 'cases', history: 'cases', results: 'study' } as Record<
        string,
        string
      >
    )[tab] || tab;
  return (
    <section className="evaluations lab">
      <Link className="evaluation-back" to="/evaluations"><ArrowLeftOutlined aria-hidden />评测</Link>
      <header className="lab-row">
        <h1><ExperimentOutlined className="page-emblem" aria-hidden />工单回放</h1>
        <nav aria-label="工单回放分区">
          {Object.entries({ cases: '题库', experiments: '实验', study: '审阅研究', review: 'PR 评测', evolution: '自进化' }).map(
            /* 标示当前分区。 */ ([key, label]) => (
              <Link key={key} aria-current={section === key ? 'page' : undefined} to={page + key}>
                {label}
              </Link>
            ),
          )}
        </nav>
      </header>
      {query.error && <p role="alert">{errorMessage(query.error)}</p>}
      {query.isLoading && <p role="status">正在读取题库…</p>}
      {tab === 'cases' && data && (
        <Library key={params.toString()} data={data} project={params.get('project') || ''} />
      )}
      {tab === 'edit' && data && (
        <Editor key={params.toString()} projects={data.projects} params={params} />
      )}
      {tab === 'report' && <Report key={id} id={id} />}
      {tab === 'review' && (id || data) && <ReviewLab entries={data?.cases || []} id={id} />}
      {tab === 'evolution' && <div className="review-switch" role="group" aria-label="策略类型">
        <Link to={page + 'evolution'} aria-current={!reviewMode ? 'page' : undefined}>修复策略</Link>
        <Link to={reviewHome} aria-current={reviewMode ? 'page' : undefined}>审阅策略</Link>
      </div>}
      {tab === 'evolution' && reviewMode && <ReviewEvolution key={params.toString()} id={id} report={params.get('report') || ''} />}
      {tab === 'evolution' && !reviewMode && (id || data) && <EvolutionLab entries={data?.cases || []} key={id || params.get('issue') || 'new'} id={id} />}
      {tab === 'history' && <History params={params} />}
      {tab === 'experiments' && data && (
        <>
          <div className="lab-row">
            <h2>全部实验</h2>
            <Link to={page + 'cases'}>从题库新建</Link>
          </div>
          {!data.experiments.length && <p className="lab-empty"><InboxOutlined aria-hidden />尚未创建实验。</p>}
          {data.experiments.map(
            /* 按批次回到原协议。 */ (b) => (
              <Link className="lab-list" key={b.id} to={page + 'report&id=' + b.id}>
                <strong>{b.name}</strong>
                <span>{modes[b.mode]}</span>
                <span>
                  {b.done} / {b.total}
                </span>
                <span>{states[b.status]}</span>
              </Link>
            ),
          )}
        </>
      )}
      {(tab === 'study' || tab === 'results') && <Studies studies={data?.studies || []} id={id} />}
    </section>
  );
}

/** 以真实项目、题族和分区筛选 data；project 是从项目页进入时的初始选择。 */
function Library({ data, project }: { data: Index; project: string }) {
  const change = useLabChange();
  const [studyName, rename] = useState('候选审阅'); // 原生桌面不支持 prompt，名称始终由页面维护。
  const [selected, set] = useState<string[]>([]),
    [term, filter] = useState(''),
    [scope, choose] = useState(project),
    [split, divide] = useState('dev');
  const [archived, archive] = useState(false),
    [creating, create] = useState(false);
  const entries = data.cases.filter(
    /* 搜索标题、难度和题族。 */ (c) =>
      c.archived === archived &&
      (!scope || c.project === scope) &&
      c.split === split &&
      [c.title, c.family, c.category, c.difficulty]
        .join(' ')
        .toLowerCase()
        .includes(term.trim().toLowerCase()),
  );
  const checked = entries.filter(/* 仅对当前可见范围操作。 */ (c) => selected.includes(c.id));
  const keys = checked.map(/* 固定版本。 */ (c) => c.id);
  const valid =
    checked.length > 0 &&
    checked.every(/* 显示可执行前提。 */ (c) => c.preflight?.valid && c.mode === checked[0].mode);
  const projects = Array.from(
    new Set([
      ...data.projects.map(/* 已登记项目。 */ (p) => p.id),
      ...data.cases.map(/* 内置及历史项目。 */ (c) => c.project),
    ]),
  );
  return (
    <>
      <div className="lab-row lab-filters">
        <label className="evaluation-search">
          <SearchOutlined aria-hidden />
          <input
            type="search"
            aria-label="查找题目"
            placeholder="标题、类别或题族"
            value={term}
            onChange={/* 更新筛选。 */ (e) => filter(e.target.value)}
          />
        </label>
        <select
          aria-label="所属项目"
          value={scope}
          onChange={/* 项目范围。 */ (e) => choose(e.target.value)}
        >
          <option value="">全部项目</option>
          {projects.map(
            /* 列出项目。 */ (p) => (
              <option key={p}>{p}</option>
            ),
          )}
        </select>
        <select
          aria-label="划分"
          value={split}
          onChange={/* 不混合分区。 */ (e) => divide(e.target.value)}
        >
          <option value="dev">开发集</option>
          <option value="test">测试集</option>
        </select>
        <label>
          <input
            type="checkbox"
            checked={archived}
            onChange={/* 切换到只读归档。 */ (e) => archive(e.target.checked)}
          />{' '}
          已归档
        </label>
        <Link className="lab-main" to={page + 'edit&project=' + encodeURIComponent(scope)}>
          <PlusOutlined aria-hidden />新建题目
        </Link>
      </div>
      <div className="lab-row lab-library-actions">
        <button
          disabled={change.isPending}
          onClick={/* 读取固定仓库历史。 */ () => change.mutate({ path: '/examples/search' })}
        >
          导入定位样本
        </button>
        <button
          disabled={change.isPending}
          onClick={/* 只载入数据，不执行。 */ () => change.mutate({ path: '/examples/validation' })}
        >
          导入验收样本
        </button>
        {!archived && (
          <>
            <span className="lab-push">
              已选 {keys.length} / {entries.length}
            </span>
            <button
              disabled={!keys.length || change.isPending}
              onClick={
                /* 确认执行受信任项目代码。 */ () => {
                  if (
                    checked.every(/* 仅静态检查。 */ (r) => r.mode === 'search') ||
                    window.confirm('将在临时副本执行原版和参考解的本地检查。仅继续检查可信代码。')
                  )
                    change.mutate({ path: '/preflight', body: { cases: keys, approved: true } });
                }
              }
            >
              预检
            </button>
            <button
              className="lab-main"
              disabled={!valid || change.isPending}
              onClick={/* 按当前题集打开预算与组别。 */ () => create(!creating)}
            >
              {creating ? '收起配置' : '配置实验'}
            </button>
            {valid &&
              checked.length >= 2 &&
              checked.every(
                /* 研究不混入内置样本。 */ (c) => !c.builtin && c.mode === 'validation',
              ) && (
                <>
                  <input
                    aria-label="审阅研究名称"
                    value={studyName}
                    maxLength={100}
                    onChange={/* 本机研究名。 */ (e) => rename(e.target.value)}
                  />
                  <button
                    disabled={!studyName.trim() || change.isPending}
                    onClick={
                      /* 开始盲评前先确认执行。 */ () => {
                        if (window.confirm('将执行候选的公开检查并创建审阅研究，确认继续？'))
                          change.mutate({
                            path: '/studies',
                            body: { cases: keys, name: studyName.trim(), approved: true },
                            to: 'study',
                          });
                      }
                    }
                  >
                    创建审阅研究
                  </button>
                </>
              )}
          </>
        )}
      </div>
      {change.isPending && <p role="status">正在核对材料，请稍候…</p>}
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      {creating && valid && !archived && (
        <Setup key={keys.join()} entries={checked} model={data.model} />
      )}
      {!entries.length ? (
        <div className="lab-empty"><InboxOutlined aria-hidden />当前范围没有题目</div>
      ) : (
        <div className="lab-panel lab-library">
          {!archived && (
            <label>
              <input
                type="checkbox"
                checked={checked.length === entries.length}
                onChange={
                  /* 选择当前筛选结果。 */ (e) =>
                    set(e.target.checked ? entries.map(/* 题号。 */ (c) => c.id) : [])
                }
              />{' '}
              全选当前列表
            </label>
          )}
          {entries.map(
            /* 同一题的历史版本单独保留。 */ (c) => (
              <div className="lab-entry" key={c.id}>
                <div className="lab-row">
                  {!archived && (
                    <input
                      type="checkbox"
                      aria-label={c.title}
                      checked={keys.includes(c.id)}
                      onChange={
                        /* 更新本次比较范围。 */ (e) =>
                          set(
                            e.target.checked
                              ? [...keys, c.id]
                              : keys.filter(/* 去掉当前题。 */ (k) => k !== c.id),
                          )
                      }
                    />
                  )}
                  <strong>{c.title}</strong>
                  <span>
                    {c.project} · {c.family} · v{c.version}
                  </span>
                  <span>{modes[c.mode]}</span>
                  <span className="lab-push" data-ok={c.preflight?.valid}>
                    {c.preflight ? (c.preflight.valid ? '预检通过' : '预检失败') : '待预检'}
                  </span>
                  {!archived && !c.builtin && (
                    <>
                      <Link to={page + 'edit&id=' + c.id}>修订</Link>
                      <Link to={page + 'edit&copy=1&id=' + c.id}>复制</Link>
                    </>
                  )}
                  {!archived && (
                    <button
                      onClick={
                        /* 归档保留历史。 */ () => {
                          if (window.confirm('归档「' + c.title + '」并保留历史报告？'))
                            change.mutate({ path: '/cases/' + c.id + '/archive' });
                        }
                      }
                    >
                      归档
                    </button>
                  )}
                </div>
                {c.preflight && (
                  <details>
                    <summary>{c.preflight.reasons.join('、') || '核对凭据'}</summary>
                    <code>{c.preflight.certificate}</code>
                    <Checks facts={c.preflight.facts} />
                  </details>
                )}
              </div>
            ),
          )}
        </div>
      )}
    </>
  );
}

/** 根据 params 加载原题或构建新的题面，projects 只提供已登记的检查名。 */
function Editor({ projects, params }: { projects: Project[]; params: URLSearchParams }) {
  const key = params.get('id'),
    change = useLabChange();
  const query = useQuery({
    queryKey: ['lab', 'draft', key],
    queryFn: /* 读取维护者标注。 */ () => request<Draft>(base + '/cases/' + key),
    enabled: !!key,
  });
  const [project, choose] = useState(params.get('project') || '');
  const [search, setSearch] = useState(false);
  if (query.error) return <p role="alert">{errorMessage(query.error)}</p>;
  if (key && !query.data) return <p>正在加载…</p>;
  const d = query.data,
    options =
      projects.find(/* 保留原登记项目。 */ (p) => p.id === (project || d?.project)) || projects[0];
  if (!options) return <p>请先登记项目。</p>;
  /** 提交用户核对过的来源和标注，空编号不发给服务端。 */
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const body: Record<string, unknown> = Object.fromEntries(form.entries());
    for (const k of ['targets', 'symbols', 'defects']) body[k] = words(String(body[k] || ''));
    for (const k of ['issue', 'run']) if (!body[k]) delete body[k];
    body.checks = form.getAll('checks');
    body.reviewed = form.has('reviewed');
    body.revision = d?.revision || '';
    change.mutate({
      path: '/cases' + (key ? '?previous=' + key + '&duplicate=' + params.has('copy') : ''),
      body,
      to: 'cases',
    });
  }
  const locating = !!d?.query || search;
  return (
    <form className="lab-panel" onSubmit={save}>
      <h2>{params.has('copy') ? '复制题目' : key ? '创建修订' : '新建题目'}</h2>
      <div className="lab-grid">
        <label>
          项目
          <select
            name="project"
            value={options.id}
            onChange={/* 更新检查目录。 */ (e) => choose(e.target.value)}
          >
            {projects.map(
              /* 列出来源。 */ (p) => (
                <option key={p.id}>{p.id}</option>
              ),
            )}
          </select>
        </label>
        <label>
          标题
          <input name="title" required defaultValue={d?.title} />
        </label>
        <label>
          题族
          <input
            name="family"
            required
            readOnly={!!d}
            defaultValue={d?.family || params.get('issue') || ''}
          />
        </label>
        <label>
          分区
          <select name="split" defaultValue={d?.split}>
            {(!d || d.split === 'dev') && <option value="dev">开发集</option>}
            {(!d || d.split === 'test') && <option value="test">测试集</option>}
          </select>
        </label>
        <label>
          类别
          <input name="category" required defaultValue={d?.category || '行为缺陷'} />
        </label>
        <label>
          难度
          <select name="difficulty" defaultValue={d?.difficulty || 'medium'}>
            <option value="easy">简单</option>
            <option value="medium">中等</option>
            <option value="hard">困难</option>
          </select>
        </label>
        <label>
          工单编号
          <input name="issue" defaultValue={d?.issue || params.get('issue') || ''} />
        </label>
        <label>
          候选运行
          <input name="run" defaultValue={d?.run || params.get('run') || ''} />
        </label>
        <label>
          原版提交
          <input name="base" defaultValue={d?.base} placeholder="工单自动填充" />
        </label>
        {!locating && (
          <>
            <label>
              参考修复提交
              <input name="reference" defaultValue={d?.reference} placeholder="留空采用候选运行" />
            </label>
            <label>
              待检提交
              <input name="candidate" defaultValue={d?.candidate} placeholder="与候选运行二选一" />
            </label>
          </>
        )}
      </div>
      <label>
        公开题面
        <textarea name="prompt" defaultValue={d?.prompt} placeholder="绑定工单时可留空" />
      </label>
      {!d && (
        <label>
          <input
            type="checkbox"
            checked={search}
            onChange={/* 切换行为与定位协议。 */ (e) => setSearch(e.target.checked)}
          />{' '}
          只评测代码定位
        </label>
      )}
      {locating ? (
        <label>
          查询标识符
          <input name="query" required defaultValue={d?.query} />
        </label>
      ) : (
        <>
          <label>
            公开历史
            <textarea name="history" defaultValue={d?.history} />
          </label>
          <fieldset key={options.id}>
            <legend>公开验收</legend>
            {options.checks.map(
              /* 限于登记命令。 */ (k) => (
                <label key={k}>
                  <input
                    type="checkbox"
                    name="checks"
                    value={k}
                    defaultChecked={d?.checks.includes(k)}
                  />{' '}
                  {k}
                </label>
              ),
            )}
            {!options.regression && <p role="alert">请先为这个项目设置回归命令。</p>}
          </fieldset>
          <div className="lab-grid">
            <label>
              独立评分
              <select name="hidden" required defaultValue={d?.hidden || ''}>
                <option value="">另选独立脚本</option>
                {options.checks.map(
                  /* 不能复用公开检查。 */ (k) => (
                    <option key={k}>{k}</option>
                  ),
                )}
              </select>
            </label>
            <label>
              预期失败片段
              <input name="marker" required defaultValue={d?.marker || 'AssertionError'} />
            </label>
          </div>
        </>
      )}
      <div className="lab-grid">
        <label>
          定位标注
          <input
            name="targets"
            required={locating}
            placeholder="src/main.py:32，另一位置"
            defaultValue={d?.targets.join(',')}
          />
        </label>
        <label>
          符号
          <input name="symbols" defaultValue={d?.symbols.join(',')} />
        </label>
        <label>
          标准缺陷编号
          <input name="defects" defaultValue={d?.defects.join(',')} />
        </label>
      </div>
      <label>
        根因标注
        <textarea name="cause" defaultValue={d?.cause} />
      </label>
      <label>
        <input name="reviewed" type="checkbox" defaultChecked={d?.reviewed} />{' '}
        已人工复核候选和全部缺陷标注
      </label>
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      <div className="lab-row">
        <button className="lab-main" disabled={change.isPending}>
          保存版本
        </button>
        <Link to={page + 'cases'}>取消</Link>
      </div>
    </form>
  );
}

/** 返回按 mode 设定的双组起点；用户仍可调整每个 arm。 */
function defaults(mode: string, id: string): Arm {
  return {
    id,
    search: mode === 'search' && id === 'B' ? 'python' : 'text',
    workflow: mode === 'agent' && id === 'A' ? 'plain' : 'issue',
    validation: mode === 'validation' && id === 'A' ? 'regression' : 'criteria',
    context_policy: 'hybrid',
    model: '',
    review: 'off',
    memory: false,
    repair: false,
    collaboration: false,
  };
}
const dimensions = {
  search: ['检索', 'text', 'python'],
  validation: ['检查', 'regression', 'criteria'],
  workflow: ['流程', 'plain', 'issue'],
  context_policy: ['上下文', 'off', 'window', 'masking', 'hybrid', 'scoped'],
  review: ['审阅', 'off', 'rules', 'model'],
}; // 与插件协议同步。
/** 配置 entries 的同题配对计划，model 仅作宿主默认提示。 */
function Setup({ entries, model }: { entries: Entry[]; model?: string }) {
  const [mode, select] = useState(entries[0].mode),
    change = useLabChange();
  const [groups, set] = useState(['A', 'B'].map(/* 默认对照。 */ (id) => defaults(mode, id)));
  /** 在索引 i 仅替换用户调整的字段 values。 */
  function patch(i: number, values: Partial<Arm>) {
    set(groups.map(/* 保留其他组。 */ (g, j) => (i === j ? { ...g, ...values } : g)));
  }
  /** 转换表单数字并创建待确认批次，绝不在打开配置时运行。 */
  function prepare(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const spec: Record<string, unknown> = {
      name: form.get('name'),
      mode,
      groups,
      split: entries[0].split,
      cases: entries.map(/* 版本号。 */ (c) => c.id),
    };
    for (const f of [
      'seed',
      'repeats',
      'max_seconds',
      'max_known_tokens',
      'max_model_calls',
      'max_cost_cents',
      'max_cost_credits',
    ])
      if (form.get(f)) spec[f] = Number(form.get(f));
    change.mutate({ path: '/experiments', body: spec, to: 'report&id={id}' });
  }
  return (
    <form className="lab-panel" onSubmit={prepare}>
      <div className="lab-row">
        <h2>配置实验</h2>
        <select
          aria-label="实验模式"
          value={mode}
          onChange={
            /* 切换模式重建组别。 */ (e) => {
              select(e.target.value);
              set(['A', 'B'].map(/* 重置策略。 */ (id) => defaults(e.target.value, id)));
            }
          }
        >
          <option value={entries[0].mode}>{modes[entries[0].mode]}</option>
          {entries[0].mode !== 'search' && <option value="agent">Agent 修复</option>}
        </select>
        <input
          required
          aria-label="实验名称"
          name="name"
          key={mode}
          defaultValue={modes[mode] + '对照'}
        />
        <span>{entries.length} 题</span>
      </div>
      <div className="lab-columns">
        {groups.map(
          /* 每组单独固定实际参数。 */ (g, i) => (
            <fieldset key={i}>
              <legend>组 {i + 1}</legend>
              <label>
                组名
                <input
                  value={g.id}
                  required
                  pattern="[A-Za-z0-9_\-]+"
                  onChange={/* 稳定组号。 */ (e) => patch(i, { id: e.target.value })}
                />
              </label>
              {(Object.keys(dimensions) as (keyof typeof dimensions)[])
                .filter(/* 离线仅改变一个变量。 */ (k) => mode === 'agent' || k === mode)
                .map(
                  /* 展示可用策略。 */ (k) => (
                    <label key={k}>
                      {dimensions[k][0]}
                      <select
                        value={g[k]}
                        onChange={/* 修改策略。 */ (e) => patch(i, { [k]: e.target.value })}
                      >
                        {dimensions[k].slice(1).map(
                          /* 显示中文，提交原始策略值。 */ (v) => (
                            <option key={v} value={v}>
                              {label(v)}
                            </option>
                          ),
                        )}
                      </select>
                    </label>
                  ),
                )}
              {mode === 'agent' && (
                <>
                  <label>
                    模型
                    <input
                      value={g.model}
                      placeholder={model || '宿主默认'}
                      onChange={
                        /* 安装配置决定可用模型。 */ (e) => patch(i, { model: e.target.value })
                      }
                    />
                  </label>
                  {(['repair', 'memory', 'collaboration'] as const).map(
                    /* 独立变量。 */ (k) => (
                      <label key={k}>
                        <input
                          type="checkbox"
                          checked={g[k]}
                          onChange={/* 切换当前组。 */ (e) => patch(i, { [k]: e.target.checked })}
                        />{' '}
                        {{ repair: '返修一次', memory: '冻结历史', collaboration: '只读委派' }[k]}
                      </label>
                    ),
                  )}
                </>
              )}
            </fieldset>
          ),
        )}
      </div>
      {mode === 'agent' && (
        <div className="lab-row">
          <button
            type="button"
            disabled={groups.length >= 4}
            onClick={
              /* 增至四组。 */ () =>
                set([...groups, defaults(mode, groups.length === 2 ? 'C' : 'D')])
            }
          >
            增加一组
          </button>
          <button
            type="button"
            disabled={groups.length <= 2}
            onClick={/* 保留双组。 */ () => set(groups.slice(0, -1))}
          >
            移除末组
          </button>
        </div>
      )}
      <div className="lab-grid">
        <label>
          重复次数
          <input name="repeats" type="number" required min={1} max={10} defaultValue={1} />
        </label>
        <label>
          随机种子
          <input name="seed" type="number" required min={0} defaultValue={20261211} />
        </label>
        <label>
          时间上限（秒）
          <input name="max_seconds" type="number" required min={1} defaultValue={1800} />
        </label>
        {mode === 'agent' && (
          <>
            <label>
              请求上限
              <input name="max_model_calls" type="number" min={1} required defaultValue={20} />
            </label>
            <label>
              已知 token 停止线
              <input name="max_known_tokens" type="number" min={1} required defaultValue={100000} />
            </label>
            <label>
              美元分上限
              <input name="max_cost_cents" type="number" min={1} placeholder="与积分二选一" />
            </label>
            <label>
              积分上限
              <input name="max_cost_credits" type="number" min={1} />
            </label>
          </>
        )}
      </div>
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      <button className="lab-main" disabled={change.isPending}>
        冻结并预览
      </button>
    </form>
  );
}
