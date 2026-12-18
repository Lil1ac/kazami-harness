import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Button, Checkbox, Input, Modal, Select, Alert, Empty, Skeleton } from 'antd';
import {
  AuditOutlined, BranchesOutlined, CodeOutlined, CommentOutlined, FileSearchOutlined,
  FolderOpenOutlined, HistoryOutlined, LinkOutlined, MessageOutlined, PlusOutlined,
  RightOutlined, SearchOutlined, ToolOutlined,
} from '@ant-design/icons';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router';
import { getOptions, request, errorMessage } from '../api';
import type { JobView, LocalProjectOption, RunIssue, IssueDraft, OptionsResponse } from '../types';
import { boundCriterion, criterionResult, editableIssue, issueCheckLabels, issueProblem, changeIssueMode } from '../issues';
import { IssueFields, VerificationMode } from '../components/IssueEditor';
import { IssuePreparation, useIssueIntake } from '../components/IssuePreparation';
import {
  type Book,
  type Summary,
  type Investigation,
  type Candidate,
  send,
  useChange,
} from './issueBook';
import { InvestigationPanel, Materials } from './IssueResearch';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { IssueProgress } from './IssueProgress';
import { CandidateReview } from './CandidateReview';
import { Study } from './IssueStudy';
import { ForgeIntake, ResearchEntry, type ImportInfo } from './ForgeIntake';
import { ForgeDelivery } from './ForgeDelivery';
import { IssueRouter } from './IssueRouter';
import './IssuesPage.css';

/** 展示系统时间对应的本地日期和时分。 */
function date(iso: string) {
  return new Date(iso).toLocaleString('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
}

/** 公共错误展示只取 API 已整理的消息。 */
export function Failure({ error }: { error: unknown }) {
  return error ? <Alert type="error" showIcon title={errorMessage(error)} /> : null;
}

const jobLabels: Record<string, string> = {
  queued: '排队中',
  running: '执行中',
  preparing: '准备中',
  completed: '已完成',
  failed: '执行失败',
  interrupted: '中断',
  cancelled: '已停止',
  waiting_input: '待补充',
  needs_review: '待核对',
  missing: '记录缺失',
}; // 运行阶段独立于验收结论。

/** 只按服务端分组着色，始终显示原始阶段，避免将已交付误读为已验收。 */
function IssueStage({ summary }: { summary: Summary }) {
  return <span className="ib-stage" data-group={summary.group ?? summary.stage}>{summary.stage}</span>;
}

/** 返回 row 的额外交付信息。分组与阶段同义时省略，保留阻塞原因、PR 和 CI 结果。 */
function deliveryNote(row: Summary) {
  if (row.pr) return 'PR #' + row.pr + (row.ci ? ' · ' + row.ci : '');
  if (row.group === row.stage || (row.stage === '待审阅' && row.group === '待我审阅')) return '';
  return row.group;
}

/** 我的工单支持从项目、阶段、日期和文本一起定位问题，默认按最后变动排序。 */
export function IssuesPage({ review = false }: { review?: boolean }) {
  const { issueId } = useParams();
  const [params, setParams] = useSearchParams();
  const project = params.get('project') ?? '',
    stage = params.get('stage') ?? '',
    query = params.get('q') ?? '',
    since = params.get('since') ?? '';
  const offset = Math.max(0, Number(params.get('offset')) || 0);
  const [lookup, setLookup] = useState(params.has('research'));
  const [imported, setImported] = useState<ImportInfo>();
  const [investigation, setInvestigation] = useState<Investigation>();
  const [create, setCreate] = useState(params.has('new'));
  const [routing, setRouting] = useState(false); // 独立保留预览，避免未确认的要求进入队列。
  const [seed, setSeed] = useState(''); // 从助手进入建单时的原始文本。
  const [relationQuery, setRelationQuery] = useState('');
  /** 只保留可恢复的过滤条件，变更后从第一页开始。 */
  function filter(key: string, value: string) {
    const next = new URLSearchParams(params);
    next.delete('offset');
    next.delete('new');
    next.delete('research');
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next, { replace: true });
  }
  const filters = new URLSearchParams(
    issueId
      ? { q: relationQuery, size: '100' }
      : {
          project,
          stage,
          q: query,
          since: since ? new Date(since + 'T00:00').toISOString() : '',
          offset: String(offset),
        },
  );
  const saved = new URLSearchParams(params);
  saved.delete('new');
  saved.delete('research');
  const suffix = saved.size ? '?' + saved.toString() : '';
  const options = useQuery({
    queryKey: ['options'],
    queryFn: /* 只用登记项目。 */ () => getOptions(),
  });
  const list = useQuery({
    queryKey: ['issue-list', filters.toString()],
    enabled: !params.has('study') || !!options.data?.node,
    queryFn: /* 服务端过滤与计数。 */ () =>
      request<{ items: Summary[]; total: number; counts: Record<string, number> }>(
        '/api/issues?' + filters,
      ),
    refetchInterval: issueId ? false : 8000,
  });
  const detail = useQuery({
    queryKey: ['issue-book', issueId],
    enabled: !!issueId,
    queryFn: /* 页面刷新后按工单编号恢复。 */ () => request<Book>('/api/issues/' + issueId),
    refetchInterval: /* 只有实际在途作业需要持续刷新。 */ (query) =>
      query.state.data?.runs.some(
        /* 两种作业独立。 */ (r) =>
          r.review.checking || ['running', 'preparing', 'queued'].includes(r.status),
      )
        ? 1500
        : query.state.data?.summary.intake && ['ready', 'await_checks', 'repair', 'checking'].includes(query.state.data.summary.intake.stage) ? 2000 : false,
  });
  const viewer = options.data?.node?.role === 'viewer';
  const projects =
    options.data?.recent_projects.filter(
      /* 普通目录没有固定基线。 */ (p) => p.kind === 'project',
    ) ?? [];
  const rows = list.data?.items ?? [];
  // 总数按互斥分组汇总，搜索过程中无结果快照时不提前显示零。
  const counts = list.data?.counts;
  const total = counts && Object.values(counts).reduce(/* 每张工单只属于一个分组。 */ (sum, count) => sum + count, 0);
  const filtered = Boolean(project || stage || query || since || offset); // 空结果时允许一次恢复全部工单。
  /** 清除列表自身的查询条件，保留其他路由信息；不触发写入。 */
  function clearFilters() {
    const next = new URLSearchParams(params);
    for (const key of ['project', 'stage', 'q', 'since', 'offset']) next.delete(key);
    setParams(next, { replace: true });
  }
  const groups = Array.from(
    new Set([
      '待澄清',
      '待修复',
      '执行中',
      '待我审阅',
      '被阻塞',
      '已交付',
      ...Object.keys(counts ?? {}),
    ]),
  );
  const book = detail.data;
  if (issueId)
    return (
      <section className="ib">
        <Failure error={detail.error || options.error} />
        {book ? (
          review ? (
            <CandidateReview key={issueId} book={book} />
          ) : (
            <Detail
              key={issueId}
              book={book}
              projects={projects}
              list={rows}
              back={suffix}
              search={setRelationQuery}
            />
          )
        ) : (
          detail.isPending
            ? <div role="status" aria-label="读取工单"><Skeleton active /></div>
            : <Link to="/issues">返回我的工单</Link>
        )}
      </section>
    );
  if (params.has('study') && !options.data?.node)
    return (
      <section className="ib ib-study">
        <Link to="/issues">← 我的工单</Link>
        <Study />
      </section>
    );
  return (
    <section className="ib ib-index">
      <header className="ib-row ib-heading">
        <h1><AuditOutlined className="page-emblem" aria-hidden />{stage === '待我审阅' ? '待我审阅' : '我的工单'}</h1>
        {!options.data?.node && <Link to="/issues?study=1"><BranchesOutlined aria-hidden />审阅对照</Link>}
        {!viewer && <>
        <Button icon={<MessageOutlined aria-hidden />} disabled={!projects.length} onClick={/* 打开只读预览。 */ () => setRouting(true)}>
          工单助手
        </Button>
        <Button icon={<CodeOutlined aria-hidden />} disabled={!projects.length} onClick={/* 不建单查询。 */ () => setLookup(true)}>
          代码问答
        </Button>
        <Button
          type="primary"
          icon={<PlusOutlined aria-hidden />}
          disabled={!projects.length}
          onClick={/* 先编辑，不运行。 */ () => setCreate(true)}
        >
          新建工单
        </Button>
        </>}
      </header>
      {!viewer && <ForgeIntake
        showInbox={params.has('inbox')}
        project={project}
        onReport={
          /* 载入当前远端版本。 */ (info) => {
            setImported(info);
            setCreate(true);
          }
        }
      />}
      <div className="ib-board">
        <nav className="fg-tabs" aria-label="工单视图">
          {['', ...groups].map(
            /* 按实际状态汇总。 */ (group) => (
              <button
                key={group}
                aria-pressed={stage === group}
                onClick={/* 切换视图。 */ () => filter('stage', group)}
              >
                {group || '全部'} <span>{counts ? (group ? counts[group] ?? 0 : total) : '–'}</span>
              </button>
            ),
          )}
        </nav>
        <div className="ib-row ib-filters">
          <Input
            prefix={<SearchOutlined aria-hidden />}
            placeholder="搜索现象、来源或编号"
            aria-label="搜索工单"
            value={query}
            allowClear
            onChange={/* 按项目查询。 */ (e) => filter('q', e.target.value)}
          />
          <Select
            aria-label="项目筛选"
            value={project}
            onChange={/* 切换登记项目。 */ (v) => filter('project', v)}
            options={[
              { value: '', label: '全部项目' },
              ...projects.map(/* 使用稳定 ID。 */ (p) => ({ value: p.id, label: p.label })),
            ]}
          />

          <input
            aria-label="更新起始日期"
            title="更新起始日期"
            type="date"
            value={since}
            onChange={/* 含当日。 */ (e) => filter('since', e.target.value)}
          />
          {filtered && <Button type="text" onClick={clearFilters}>清除筛选</Button>}
        </div>
        <Failure error={list.error || options.error} />
        {(list.isPending || options.isPending) && !rows.length && (
          <div className="ib-loading" role="status" aria-label="读取工单列表"><Skeleton active title={false} paragraph={{ rows: 4 }} /></div>
        )}
        {list.isSuccess && options.isSuccess && !rows.length && (
          <Empty className="ib-empty" image={projects.length ? <FileSearchOutlined aria-hidden /> : <FolderOpenOutlined aria-hidden />}
            description={!projects.length ? '请先登记 Git 项目' : filtered ? '暂无符合条件的工单' : '暂无工单'}>
            {!projects.length && <Link to="/projects">前往项目管理</Link>}
          </Empty>
        )}
        {rows.length > 0 && (
          <div className="ib-columns" aria-hidden="true">
            <span>工单</span><span>处理阶段</span><span>最近更新</span>
          </div>
        )}
        {rows.map(
          /* 保留工单阶段与未解决意见两个维度。 */ (row) => {
            const note = deliveryNote(row);
            return <Link className="ib-item" key={row.id} to={'/issues/' + row.id + suffix}>
              <div>
                <strong>{row.title}</strong>
                <small>
                  {projects.find(/* 项目名称。 */ (p) => p.id === row.project_id)?.label ??
                    row.project_id}
                  {' · '}
                  {row.source || row.id.slice(0, 8)}
                  {!!row.open && <span className="ib-threads"><CommentOutlined aria-hidden />{row.open} 条待处理意见</span>}
                </small>
              </div>
              <div className="fg-list-stage">
                <IssueStage summary={row} />
                {row.intake?.reason && <small>{row.intake.reason}</small>}
                {row.owner ? ' · ' + row.owner : ''}
                {note && <small>{note}</small>}
              </div>
              <time dateTime={row.updated_at}>{date(row.updated_at)}</time>
              <RightOutlined aria-hidden />
            </Link>;
          },
        )}
        {(offset > 0 || (list.data?.total ?? 0) > 30) && (
          <div className="fg-list-footer">
            <Button
              disabled={offset === 0}
              onClick={/* 保留其余筛选。 */ () => filter('offset', String(Math.max(0, offset - 30)))}
            >
              上一页
            </Button>
            <span>
              {offset + 1}–{offset + rows.length} / {list.data?.total}
            </span>
            <Button
              disabled={offset + rows.length >= (list.data?.total ?? 0)}
              onClick={/* 下一页。 */ () => filter('offset', String(offset + 30))}
            >
              下一页
            </Button>
          </div>
        )}
      </div>
      {!viewer && lookup && projects.length > 0 && (
        <ResearchEntry
          projects={projects}
          initial={project}
          close={
            /* 不保留自动展开标志。 */ () => {
              setLookup(false);
              filter('research', '');
            }
          }
          convert={
            /* 使用同一提交建单。 */ (result) => {
              setLookup(false);
              setInvestigation(result);
              setCreate(true);
            }
          }
        />
      )}
      {routing && <IssueRouter project={project}
        close={/* 关闭即丢弃预览。 */ () => setRouting(false)}
        create={/* 允许用户在原问题上补充再提交。 */ (message) => {
          setRouting(false);
          setSeed(message);
          setCreate(true);
        }} />}
      {!viewer && create && projects.length > 0 && (
        <Editor
          seed={seed}
          projects={projects}
          initial={imported?.project || project}
          imported={imported}
          investigation={investigation}
          close={
            /* 丢弃本地草稿。 */ () => {
              setCreate(false);
              setSeed('');
              setInvestigation(undefined);
              setImported(undefined);
              filter('new', '');
            }
          }
        />
      )}
    </section>
  );
}

/** 创建、拆单与运行前修订共用表单；拆单只继承显式选中的调查和同仓检查。 */
function Editor({
  seed = '',
  projects,
  initial,
  close,
  book,
  split,
  investigation,
  imported,
}: {
  projects: LocalProjectOption[];
  initial: string;
  close: () => void;
  book?: Book;
  split?: boolean;
  investigation?: Investigation;
  imported?: ImportInfo; // 已核对的外部版本。
  seed?: string; // 仅新建时以助手消息作为初始描述。
}) {
  const current = book?.revisions.at(-1);
  const [id, setId] = useState(investigation?.project_id || initial || projects[0]?.id);
  const [raw, setRaw] = useState(
    imported
      ? imported.title + '\n' + imported.body
      : (current?.description ?? investigation?.query ?? seed),
  );
  const [source, setSource] = useState('');
  const [base, setBase] = useState(investigation?.commit || book?.base_commit || 'HEAD');
  const [draft, setDraft] = useState<IssueDraft | null>(
    /* 只继承同仓库的条件和检查。 */ () => current && id === book?.project_id ? editableIssue(current) : null,
  );
  const [mode, setMode] = useState<IssueDraft['verification_mode']>(draft?.verification_mode || 'standard'); // 新建默认普通。
  const [supplement, setSupplement] = useState(''); // 外部原文只读，答复单独保存。
  const [comments, setComments] = useState(false); // 只有明确勾选才在理解请求中包含评论。
  const [attachments, setAttachments] = useState<string[]>([]); // 只引用当前预览的附件编号。
  const [requestId] = useState(/* 网络失败后复用同一幂等编号。 */ () => crypto.randomUUID());
  const [pendingDraft, setPendingDraft] = useState<IssueDraft | null>(null); // 投递结果不明时只允许核对原请求。
  const project = projects.find(/* 只显示当前项目的命令。 */ (p) => p.id === id);
  const problem = draft ? issueProblem(draft, project?.issue_commands ?? {}) : '';
  const navigate = useNavigate();
  const cache = useQueryClient();
  const intake = useIssueIntake(id);
  const editing = !!book && !split;
  const quick = !book && !investigation && !imported && !source.trim(); // 外部映射和拆单有独立的保存事务。
  const needsExtraction = !draft || intake.needsExtraction; // 上次提取有追问时只能补充后重试或手动修订。
  const strictPreview = needsExtraction && mode === 'strict';
  const description = [raw.trim(), supplement.trim()].filter(Boolean).join('\n\n');
  const save = useMutation({
    mutationFn: /* 直接修复使用作业队列的原子建单；仅保存不会触发工作树或运行。 */ async ({ value, start }: {
      value: IssueDraft; // 提交前已核对的不可变工单。
      start: boolean; // 仅普通新建路径支持一次启动。
    }) => {
      const clean = editableIssue(value);
      if (start) {
        setPendingDraft(clean);
        const job = await send<JobView>('/api/jobs', { request_id: requestId, create: {
          prompt: raw.trim() || clean.actual, project_id: id, base_ref: base.trim() || 'HEAD',
          execution_mode: 'isolated', issue: clean,
        } });
        if (!job.issue_id) throw Error('未收到工单编号，请核对上次提交。');
        return '/issues/' + job.issue_id;
      }
      if (imported) {
        const result = await send<{ issue: string }>('/api/forge/projects/' + id + '/import', {
          url: imported.url, source: imported.source, item_type: imported.item_type,
          version: imported.version, draft: clean, attachments, supplement: supplement.trim(),
        });
        return '/issues/' + result.issue;
      }
      const result = editing
        ? await send<Book>('/api/issues/' + book.id + '/revision', { version: book.version, draft: clean }, 'PUT')
        : await send<Book>('/api/issues', {
          project_id: id, source: source.trim(), description: raw.trim() || clean.actual, base_ref: base.trim() || 'HEAD',
          draft: clean, parent: book?.id, investigation: investigation?.id,
        });
      return '/issues/' + result.id;
    },
    onError: /* 明确拒绝后允许修改，结果未知则不重新生成条件。 */ (reason: unknown) => {
      const status = (reason as { status?: number }).status;
      if (status && status >= 400 && status < 500) setPendingDraft(null);
    },
    onSuccess: /* 重复来源跳转到服务端返回的原单。 */ async (route) => {
      await Promise.all([
        cache.invalidateQueries({ queryKey: ['issue-list'] }),
        cache.invalidateQueries({ queryKey: ['issue-book'] }),
        cache.invalidateQueries({ queryKey: ['jobs'] }),
      ]);
      close();
      navigate(route);
    },
  });
  const busy = intake.busy || save.isPending;
  const locked = busy || !!pendingDraft;
  const blocked = !project || (!pendingDraft && (needsExtraction ? !description : !!problem));

  /** 用当前页面的主模型理解用户选定材料。返回草稿或 null，不把附件内容交给模型。 */
  async function extract(): Promise<IssueDraft | null> {
    const config = cache.getQueryData<OptionsResponse>(['options']);
    const selected = config?.config;
    const model = selected?.provider && selected.requested_model
      ? { provider: selected.provider, requested_model: selected.requested_model } : undefined;
    const text = comments && imported
      ? imported.comments.map(/* 排除下载地址和身份元数据。 */ (entry) => entry.body).join('\n').slice(0, 8000) : '';
    return intake.extract({
      project_id: id, verification_mode: mode, model,
      model_version: model ? config?.model_providers[model.provider]?.version : undefined,
      description: description + (text ? ('\n\n【外部评论】\n' + text).slice(0, 65536 - description.length) : ''),
    }, draft);
  }

  /** start 表示立即修复，缺少必要信息时只展示追问，严格模式先让用户核对绑定。 */
  async function submit(start: boolean) {
    if (busy || blocked) return;
    const value = pendingDraft ?? (needsExtraction ? await extract() : draft);
    if (!value) return;
    if (strictPreview) {
      setDraft(value);
      return;
    }
    save.mutate({ value, start });
  }

  return (
    <Modal open title={editing ? '修订工单' : split ? '拆分子工单' : '新建工单'} width={760}
      onCancel={/* 可取消尚未返回的只读理解，已投递的请求保留核对入口。 */ () => {
        if (!save.isPending) { intake.reset(); close(); }
      }}
      footer={<div className="issue-actions ib-submit">
        <Button disabled={save.isPending} onClick={/* 只读请求不能在关闭后继续启动任务。 */ () => {
          intake.reset(); close();
        }}>取消</Button>
        {quick && !strictPreview && !pendingDraft && <Button disabled={busy || blocked}
          onClick={/* 可先整理材料再开始修复。 */ () => void submit(false)}>仅保存工单</Button>}
        <Button type="primary" loading={busy} disabled={blocked || busy}
          onClick={/* 根据当前入口走保存或原子启动。 */ () => void submit(quick)}>
          {pendingDraft && save.isError ? '核对上次提交' : strictPreview ? '提取并核对' : quick ? '开始修复' : '保存工单'}
        </Button>
      </div>}>
      <div className="ib-stack ib-editor">
        {imported && <>
          <strong>{imported.title} · {imported.base}</strong>
          <pre>{imported.body}</pre>
          {!!imported.comments.length && <>
            <details>
              <summary>评论 · {imported.comments.length}</summary>
              {imported.comments.map(/* 先让用户核对，再明确决定是否发送。 */ (c, i) =>
                <p key={i}>{c.author}　{c.body}</p>)}
            </details>
            <Checkbox checked={comments} disabled={locked}
              onChange={/* 选择只适用于下次提取。 */ (event) => setComments(event.target.checked)}>
              理解工单时附带评论（最多 8000 字）
            </Checkbox>
          </>}
          {!!imported.attachments.length && <details>
            <summary>附件 · {imported.attachments.length}　仅保存到本地，最多 8 个</summary>
            <div className="ib-stack">
              {imported.attachments.map(/* 附件下载由后端校验项目与版本。 */ (file) =>
                <Checkbox key={file.id} checked={attachments.includes(file.id)}
                  disabled={locked || !file.supported || (attachments.length >= 8 && !attachments.includes(file.id))}
                  onChange={/* 只记录选择的 ID，不接收下载 URL。 */ (e) =>
                    setAttachments(e.target.checked ? [...attachments, file.id] :
                      attachments.filter(/* 移除取消选择的附件。 */ (key) => key !== file.id))}>
                  {file.filename}{file.supported ? '' : '（暂不支持）'}
                </Checkbox>)}
            </div>
          </details>}
          <Input.TextArea aria-label="工单补充" placeholder="补充触发条件或回答澄清问题（可选）"
            autoSize={{ minRows: 2, maxRows: 5 }} maxLength={8000} value={supplement} disabled={locked}
            onChange={/* 保留外部原文。 */ (event) => setSupplement(event.target.value)} />
        </>}
        {!editing && !imported && <>
          <div className="ib-row ib-target">
            <Select aria-label="工单项目" value={id} disabled={!!investigation || locked}
              options={projects.map(/* 登记仓库。 */ (p) => ({ label: p.label, value: p.id }))}
              onChange={/* 更换项目后不复用旧命令和来源。 */ (key) => {
                setId(key); setBase('HEAD'); setDraft(null); setSource('');
              }} />
            <details>
              <summary>基线与来源</summary>
              <Input aria-label="工单基线" value={base} disabled={!!investigation || locked} maxLength={200}
                onChange={/* 创建时解析提交。 */ (e) => setBase(e.target.value)} />
              <Input placeholder="来源编号（可选）" value={source} disabled={locked} maxLength={256}
                onChange={/* 设置来源后先去重保存。 */ (e) => setSource(e.target.value)} />
            </details>
          </div>
          <Input.TextArea aria-label="工单原文" placeholder="例如，订单取消后库存没有恢复，帮我修复一下。"
            autoSize={{ minRows: 4, maxRows: 8 }} maxLength={65536} disabled={locked} value={raw}
            onChange={/* 可在原文中直接回答追问。 */ (e) => setRaw(e.target.value)} />
        </>}
        {editing && draft ? <>
          <VerificationMode mode={draft.verification_mode} disabled={locked || !!book.runs.length && current?.verification_mode === 'strict'}
            onChange={/* 运行前允许切换，普通模式清理全部旧绑定。 */ (next) => {
              setMode(next); setDraft(changeIssueMode(draft, next));
            }} />
          <IssueFields value={draft} onChange={setDraft} projectId={id}
            commands={project?.issue_commands ?? {}} disabled={locked} />
          {problem && <span className="muted">{problem}</span>}
        </> : <IssuePreparation draft={draft} mode={mode} intake={intake} projectId={id}
          commands={project?.issue_commands ?? {}} description={description} problem={problem}
          disabled={locked} extract={extract}
          change={/* 跨模式同步更新草稿及选项。 */ (next, value) => { setMode(next); setDraft(value); }} />}
        <Failure error={save.error} />
      </div>
    </Modal>
  );
}

/** 只给可执行且已冻结的工单创建作业，沿用已有会话的权限与预算。 */
export function Start({
  book,
  run,
  repair = false,
}: {
  book: Book;
  run?: Candidate;
  repair?: boolean;
}) {
  const navigate = useNavigate();
  const cache = useQueryClient();
  const draft = book.revisions.at(-1)!;
  const [key] = useState(/* 网络结果不明时复用请求。 */ () => crypto.randomUUID());
  const job = useMutation({
    mutationFn: /* 续轮只提供意图，证据和权限均由后端补齐。 */ () =>
      send<JobView>(
        '/api/jobs',
        run
          ? {
              request_id: key,
              parent_run_id: run.run_id,
              followup: {
                request_id: key,
                prompt: '请按工单和待处理意见继续修复。',
                repair_version: repair ? run.review.version : undefined,
              },
            }
          : {
              request_id: key,
              create: {
                prompt: draft.description,
                execution_mode: 'isolated',
                project_id: book.project_id,
                issue: editableIssue(draft),
                issue_id: book.id,
                base_ref: book.base_commit,
              },
            },
      ),
    onSuccess: /* 初次排队留在当前筛选下的详情，审阅页返修则回到工单，持续跟踪新一轮进度。 */ async () => {
      await Promise.all([
        cache.invalidateQueries({ queryKey: ['issue-book', book.id] }),
        cache.invalidateQueries({ queryKey: ['issue-list'] }),
        cache.invalidateQueries({ queryKey: ['jobs'] }),
      ]);
      if (run) navigate('/issues/' + book.id);
    },
  });
  return (
    <>
      <Button
        type="primary"
        disabled={book.state !== 'active'}
        loading={job.isPending}
        onClick={/* 接纳一轮真实修复。 */ () => job.mutate()}
      >
        {repair ? '按失败证据返修' : run ? '带意见继续修复' : '开始修复'}
      </Button>
      <Failure error={job.error} />
    </>
  );
}

/** 工单详情以版本、材料、调查和关联运行组织，不以最近会话覆盖历史证据。 */
function Detail({
  book,
  projects,
  list,
  back,
  search,
}: {
  book: Book;
  projects: LocalProjectOption[];
  list: Summary[];
  back: string; // 恢复原筛选。
  search: (q: string) => void; // 后端关联查询。
}) {
  const node = useWorkerNode();
  const viewer = node?.role === 'viewer';
  const change = useChange(book);
  const [editor, setEditor] = useState<'edit' | 'split' | Investigation>();
  const [reason, setReason] = useState('');
  const [target, setTarget] = useState<string>();
  const [revision, setRevision] = useState<number>();
  const issue =
    book.revisions.find(/* 查看旧版仅切换展示。 */ (i) => i.revision === revision) ??
    book.revisions.at(-1)!;
  const latest = book.runs.find(
    /* 不把入队前失败当成有效候选。 */ (r) => r.run_id === book.summary.latest?.run_id,
  );
  const readyToApply = latest?.available && latest.review.decision === 'approve' && book.summary.group === '待采纳';
  const relation: Record<string, string> = {
    related: '相关',
    duplicate: '重复',
    parent: '父工单',
    child: '子工单',
  };
  const project = projects.find(/* 当前写入项目。 */ (p) => p.id === book.project_id);
  return (
    <>
      <div className="ib-row ib-context">
        <Link to={'/issues' + back}>← 我的工单</Link>
        <span className="muted">
          {project?.label ?? book.project_id} · <code>{book.base_commit.slice(0, 10)}</code>
          {(book.source_url || book.summary.source) && ' · '}
          {book.source_url
            ? <a href={book.source_url} target="_blank" rel="noopener noreferrer">
                {book.summary.source.startsWith('TAPD ') ? 'TAPD 工单' : 'GitHub Issue'}
              </a>
            : book.summary.source}
        </span>
      </div>
      <header className="ib-row">
        <h1>{book.summary.title}</h1>
        <Link to={'/evaluations?lab=history&issue='+book.id+'&project='+encodeURIComponent(book.summary.project_id)}>{node ? '工单复盘' : '复盘与制题'}</Link>
        <IssueStage summary={book.summary} />
        {latest && !latest.available ? (
          <Link to={'/jobs/' + latest.job}>查看作业</Link>
        ) : latest ? (
          <>
            <Link to={'/runs/' + latest.run_id}>打开会话</Link>
            <Link className={readyToApply && !viewer ? undefined : 'ib-cta'} to={'/issues/' + book.id + '/review'}>
              审阅代码
            </Link>
            {readyToApply && !viewer && (
              <Link className="ib-cta" to={'/runs/' + latest.run_id + '?tab=files'}>准备合并与采纳</Link>
            )}
          </>
        ) : (
          !viewer && <Start book={book} />
        )}
      </header>
      <div className="ib-layout">
        <div className="ib-content">
          <section>
            <div className="ib-row">
              <h2>问题与验收</h2>
              <Select
                aria-label="工单版本"
                value={issue.revision}
                onChange={setRevision}
                options={book.revisions.map(
                  /* 实际修订。 */ (r) => ({
                    value: r.revision,
                    label: '第 ' + r.revision + ' 版',
                  }),
                )}
              />
              {viewer || (latest && !latest.available) ? null : !latest ? (
                <Button onClick={/* 未运行时原位修订。 */ () => setEditor('edit')}>修订</Button>
              ) : (
                <Link to={'/runs/' + latest.run_id}>在会话中修订</Link>
              )}
              {!viewer && <Button onClick={/* 拆单时保留父子关联。 */ () => setEditor('split')}>拆单</Button>}
            </div>
            <Report issue={issue} latest={latest} />
          </section>
          <Materials book={book} />
          {!viewer && <InvestigationPanel book={book} projects={projects} split={setEditor} />}
          <section className="ib-history">
            <h2><HistoryOutlined aria-hidden />历史记录</h2>
            {book.history
              .slice()
              .reverse()
              .map(
                /* 保留全部事件和原因。 */ (e, i) => (
                  <p key={i}>
                    <time dateTime={e.at}>{date(e.at)}</time><span>{e.action}　{e.detail}</span>
                  </p>
                ),
              )}
          </section>
        </div>
        <IssueProgress key={latest?.run_id ?? 'pending'} book={book} latest={latest} />
        <aside>
          {!viewer && <ForgeDelivery book={book} />}
          <section>
            <h2><ToolOutlined aria-hidden />修复记录</h2>
            {!book.runs.length && <p className="muted">尚未运行</p>}
            {book.runs
              .slice()
              .reverse()
              .map(
                /* 每次验收只链接对应运行。 */ (r, i) => (
                  <article key={r.job}>
                    <Link to={'/jobs/' + r.job}>
                      第 {book.runs.length - i} 轮 · {r.repair ? '返修 · ' : ''}
                      {jobLabels[r.status] ?? r.status}
                    </Link>
                    {r.available && <p className="ib-row">
                      <Link to={'/issues/' + book.id + '/review?run=' + r.run_id}>查看候选</Link>
                      <Link to={'/runs/' + r.run_id}>会话</Link>
                    </p>}
                    {r.error && <p>{r.error}</p>}
                    <small>{r.review.phase || date(r.at)}</small>
                  </article>
                ),
              )}
          </section>
          <section>
            <h2><LinkOutlined aria-hidden />关联工单</h2>
            {Object.entries(book.relations).map(
              /* 相关不复用批准。 */ ([id, kind]) => (
                <p key={id}>
                  <Link to={'/issues/' + id}>
                    {relation[kind]} ·{' '}
                    {list.find(/* 标题。 */ (i) => i.id === id)?.title ?? id.slice(0, 8)}
                  </Link>{' '}
                  {!viewer && <Button
                    size="small"
                    type="text"
                    onClick={
                      /* 同步解除两端关联。 */ () =>
                        change.mutate({ path: 'relations', body: { target: id, kind: 'remove' } })
                    }
                  >
                    解除
                  </Button>}
                </p>
              ),
            )}
            {!viewer && <>{book.related
              .filter(/* 限制为有重合证据的候选。 */ (r) => r.score && !book.relations[r.id])
              .slice(0, 4)
              .map(
                /* 展示推荐依据。 */ (r) => (
                  <article key={r.id}>
                    <Link to={'/issues/' + r.id}>{r.title}</Link>
                    <small>相似 · {r.matches?.join('、')}</small>
                    <Button size="small" onClick={/* 指定待关联目标。 */ () => setTarget(r.id)}>
                      选择
                    </Button>
                    <Button
                      size="small"
                      type="text"
                      onClick={
                        /* 只对当前工单隐藏推荐。 */ () =>
                          change.mutate({
                            path: 'relations',
                            body: { target: r.id, kind: 'ignore' },
                          })
                      }
                    >
                      忽略
                    </Button>
                  </article>
                ),
              )}
            <Select
              showSearch
              filterOption={false}
              onSearch={search}
              aria-label="关联工单"
              placeholder="按标题选择工单"
              value={target}
              onChange={setTarget}
              options={list
                .filter(/* 禁止自关联。 */ (r) => r.id !== book.id)
                .map(
                  /* 标题和来源辅助区分。 */ (r) => ({
                    label: r.title + ' · ' + (r.source || r.id.slice(0, 8)),
                    value: r.id,
                  }),
                )}
            />
            <div className="ib-row">
              {['related', 'duplicate'].map(
                /* 人工决定关系。 */ (kind) => (
                  <Button
                    key={kind}
                    disabled={!target}
                    onClick={
                      /* 两端一起写入。 */ () =>
                        change.mutate({ path: 'relations', body: { target, kind } })
                    }
                  >
                    {kind === 'related' ? '建立关联' : '标为重复'}
                  </Button>
                ),
              )}
            </div></>}
          </section>
          {!viewer && <section>
            <h2>处置</h2>
            <Input
              placeholder="处置原因，关闭时必填"
              value={reason}
              onChange={/* 只在处置后保存。 */ (e) => setReason(e.target.value)}
            />
            <div className="ib-row">
              {Object.entries({
                active: '恢复',
                deferred: '暂缓',
                closed: '关闭',
                archived: '归档',
              })
                .filter(/* 排除当前状态。 */ ([state]) => state !== book.state)
                .map(
                  /* 非活动工单可以恢复。 */ ([state, label]) => (
                    <Button
                      key={state}
                      danger={state === 'closed'}
                      disabled={change.isPending || (state === 'closed' && !reason.trim())}
                      onClick={
                        /* 不取消活动作业。 */ () =>
                          change.mutate({ path: 'state', body: { state, reason } })
                      }
                    >
                      {label}
                    </Button>
                  ),
                )}
            </div>
          </section>}
          <Failure error={change.error} />
        </aside>
      </div>
      {editor && (
        <Editor
          book={book}
          split={editor !== 'edit'}
          investigation={typeof editor === 'object' ? editor : undefined}
          projects={projects}
          initial={book.project_id}
          close={/* 关闭当前编辑器。 */ () => setEditor(undefined)}
        />
      )}
    </>
  );
}

/** 展示 issue 当时的验收条件，只关联 latest 中相同版本的回执。 */
function Report({ issue, latest }: { issue: RunIssue; latest?: Candidate }) {
  return (
    <>
      <dl className="ib-facts">
        <dt>实际表现</dt><dd>{issue.actual}</dd>
        <dt>预期表现</dt><dd>{issue.expected}</dd>
        {issue.delivery && (!!issue.delivery.paths.length || !issue.delivery.tests) && <>
          <dt>交付范围</dt><dd>{issue.delivery.paths.join('、') || '全仓库'}{!issue.delivery.tests && ' · 禁止提交测试文件'}</dd>
        </>}
        {issue.repair_limit !== undefined && issue.repair_limit < 2 && <>
          <dt>自动返修</dt><dd>{issue.repair_limit === 0 ? '已关闭' : '最多 1 次'}</dd>
        </>}
        {issue.steps && <><dt>复现步骤</dt><dd>{issue.steps}</dd></>}
        {issue.constraints && <><dt>已知约束</dt><dd>{issue.constraints}</dd></>}
        {issue.affected_version && <><dt>受影响版本</dt><dd>{issue.affected_version}</dd></>}
      </dl>
      <strong className="ib-method">{issue.verification_mode === 'standard' ? '普通修复 · 预期行为' : '严格验收 · 逐项对照'}</strong>
      {issue.criteria.map(
        /* 逐项核对全部绑定。 */ (c) => {
          const current = latest?.revision === issue.revision ? latest.review : undefined;
          const result = criterionResult(boundCriterion(issue, c), current);
          return (
            <div className="ib-condition" key={c.id}>
              <div>
                {c.text}
                {result.rows.map(/* 工单摘要与审阅页使用同一组冻结检查，旧修订不引用新结果。 */ ({ name, entry }) =>
                  <small key={name ?? ''} data-result={entry?.status}>
                    {name ? name + ' · ' + (current?.checking ? '验收中' : issueCheckLabels[entry?.status ?? 'unverified'])
                      : '未绑定独立检查'}
                  </small>)}
              </div>
            </div>
          );
        },
      )}
      <details>
        <summary>原始报告</summary>
        <pre>{issue.description}</pre>
      </details>
    </>
  );
}
