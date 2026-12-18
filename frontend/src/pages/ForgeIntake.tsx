import { useState } from 'react';
import { Button, Checkbox, Input, Modal, Select } from 'antd';
import { GithubOutlined, ImportOutlined } from '@ant-design/icons';
import { Link, useNavigate } from 'react-router';
import { type LocalProjectOption } from '../types';
import { useForge, useForgeAction, type Revision, type PendingIssue } from './forge';
import { ForgeError } from './ForgeSettings';
import { type Investigation } from './issueBook';

/** 经过远端核对的原文版本，保存时再次验证。 */
export interface ImportInfo {
  source: 'github' | 'tapd'; // 服务端已核验来源，确认时不得跨平台替换。
  item_type?: 'bug' | 'story' | 'task'; // TAPD 数字编号对应的业务类型。
  attachments: { id: string; filename: string; mime: string; supported: boolean }[]; // 仅元数据，不含下载地址。
  project: string; // 本地目标。
  url: string; // 绑定 Issue。
  version: string; // 远端指纹。
  title: string; // 待确认标题。
  body: string; // 待确认正文。
  comments: Revision[]; // 默认不纳入上下文。
  base: string; // 远端分支。
  issue?: string; // 重复导入时提供原工单编号。
}

/** 单条待办的澄清或接手，按版本重建草稿。所有补充都只进入本地处理流程。 */
export function PendingItem({ item, preview }: {
  item: PendingIssue; // 已按项目筛选的待办。
  preview: () => void; // 用户主动核对原文，不会授权修复。
}) {
  const [text, setText] = useState(''); // 按版本提交，避免回答旧问题。
  const submit = useForgeAction();
  const questions = item.stage === 'questions';
  /** action 决定补答后重新分析或仅停止本项，返回结果由共享查询刷新。 */
  function apply(action: 'take' | 'retry') {
    submit.mutate({ path: 'pending/' + item.id, body: { action, version: item.version, text: action === 'retry' ? text.trim() : '' } });
  }
  return <div className="fg fg-line fg-pending">
    <span>{item.source === 'tapd' ? 'TAPD' : 'GitHub'} #{item.number}　{item.title}</span>
    {item.stage === 'analyzing' && <small>分析中</small>}
    {item.stage === 'pending' && <small>等待分析</small>}
    {item.error && <small role="alert">{item.error}</small>}
    {questions && <label>{item.questions.join('　')}
      <Input.TextArea value={text} maxLength={4000} autoSize={{ minRows: 2, maxRows: 6 }} placeholder="补充给本地助手，不发布评论"
        onChange={/* 不自动提交。 */ e => setText(e.target.value)} />
    </label>}
    <div className="fg-row">
      {(questions || item.stage === 'error') && <Button type="primary" size="small"
        disabled={submit.isPending || questions && !text.trim()} onClick={/* 仅重试当前版本。 */ () => apply('retry')}>
        {questions ? '补充并继续' : '重新分析'}</Button>}
      {item.stage !== 'manual' && <Button size="small" disabled={submit.isPending}
        onClick={/* 在分析收尾前撤销自动提交。 */ () => apply('take')}>人工接手</Button>}
      <Button size="small" onClick={preview}>预览工单</Button>
    </div>
    <ForgeError error={submit.error} />
  </div>;
}

/** 待分拣列表与人工导入共用预览，读取评论不会授权执行。 */
export function ForgeIntake({
  project,
  showInbox,
  onReport,
}: {
  project: string;
  showInbox?: boolean; // 助手深链接进入时展开待办。
  onReport: (info: ImportInfo) => void;
}) {
  const { data, error } = useForge();
  const [open, setOpen] = useState(false);
  const [source, setSource] = useState<ImportInfo['source']>('github'); // 只通过对应入口切换。
  const [kind, setKind] = useState<NonNullable<ImportInfo['item_type']>>('bug'); // 长编号默认导入缺陷。
  const [selected, setSelected] = useState('');
  const [url, setUrl] = useState('');
  const navigate = useNavigate();
  const load = useForgeAction<ImportInfo>();
  const mark = useForgeAction();
  const tapd = source === 'tapd';
  const bindings = tapd ? (data?.tapd ?? []) :
    (data?.bindings.filter(/* 仅允许已绑定仓库。 */ (b) => b.enabled) ?? []);
  const active = selected || bindings.find(/* 只继承可用的筛选项目。 */ (b) => b.project === project)?.project ||
    (!project ? bindings[0]?.project : undefined);
  const notices = data?.notices ?? [];
  const pending =
    data?.pending.filter(/* 与入口所选项目同步。 */ (a) => !project || project === a.project) ?? [];
  /** 打开 next 对应的预览请求，清空上次项目和链接，不向外部发送请求。 */
  function begin(next: ImportInfo['source']) {
    setSource(next);
    setSelected('');
    setUrl('');
    setKind('bug');
    load.reset();
    setOpen(true);
  }
  /** 按项目 id 和 link 读取所选来源，待分拣默认来自 GitHub，重复链接进入原工单。 */
  function read(id: string | undefined, link: string, origin: ImportInfo['source'] = 'github') {
    if (!id || !link || load.isPending) return;
    load.mutate(
      { path: 'projects/' + id + '/import', body: {
        source: origin, url: link, item_type: origin === 'tapd' ? kind : undefined,
      } },
      {
        onSuccess: /* 预览不会直接建单。 */ (info) => {
          setOpen(false);
          if (info.issue) navigate('/issues/' + info.issue);
          else onReport({ ...info, url: link, project: id });
        },
      },
    );
  }
  return (
    <>
      <div className="fg-row fg-intake">
        {data?.enabled && <Button type="text" icon={<GithubOutlined aria-hidden />}
          onClick={/* GitHub 使用仓库链接。 */ () => begin('github')}>导入 GitHub Issue</Button>}
        {data?.tapd_enabled && <Button type="text" icon={<ImportOutlined aria-hidden />}
          onClick={/* TAPD 使用已绑定的单个空间。 */ () => begin('tapd')}>导入 TAPD</Button>}
        {!!(notices.length + pending.length) && (
          <details className="fg-inbox" open={showInbox || undefined}>
            <summary>待处理 · {notices.length + pending.length}</summary>
            {notices.map(
              /* 处理通知不会触发修复。 */ (n) => (
                <div className="fg-row fg-line" key={n.id}>
                  <Link
                    to={
                      '/issues/' +
                      n.issue +
                      (n.run ? '/review?run=' + n.run : '') +
                      '#forge-delivery'
                    }
                    onClick={
                      /* 已读与接手独立。 */ () => mark.mutate({ path: 'notifications/' + n.id })
                    }
                  >
                    {n.project} · {n.source || n.issue.slice(0, 8)}　{n.title}　{n.detail}
                  </Link>
                  <Button
                    type="text"
                    size="small"
                    onClick={/* 标为已读。 */ () => mark.mutate({ path: 'notifications/' + n.id })}
                  >
                    已读
                  </Button>
                </div>
              ),
            )}
            {pending.map(
              /* 同步结果进入待分拣，最终由用户核对条件。 */ (i) => (
                <PendingItem key={i.id + i.version} item={i}
                  preview={/* 使用待办的来源与链接。 */ () => read(i.project, i.url, i.source)} />
              ),
            )}
          </details>
        )}
      </div>
      {!open && <ForgeError error={load.error || mark.error} />}
      <Modal
        open={open}
        title={tapd ? '从 TAPD 导入' : '从 GitHub 导入'}
        onCancel={/* 关闭后丢弃延迟返回的请求回调。 */ () => { load.reset(); setOpen(false); }}
        onOk={/* 验证远端身份后才显示原始资料。 */ () => read(active, url.trim(), source)}
        okText={tapd ? '读取工单' : '读取 Issue'}
        cancelText="取消"
        okButtonProps={{
          disabled:
            !url.trim() || !bindings.some(/* 必须与项目对应。 */ (b) => b.project === active),
        }}
        confirmLoading={load.isPending}
      >
        <div className="fg">
          <ForgeError error={error || load.error} />
          {!bindings.length && tapd ? (
            <p>请先在<Link to={project ? '/projects/' + encodeURIComponent(project) + '?settings=1' : '/projects'}>项目管理</Link>绑定 TAPD 空间。</p>
          ) : !bindings.length ? (
            <p>
              请先<Link to="/settings#forge">连接 GitHub 账号</Link>，再到<Link to="/projects">项目管理</Link>绑定仓库。
            </p>
          ) : (
            <>
              <Select
                aria-label="导入目标"
                value={active}
                options={bindings.map(
                  /* 按项目展示授权范围。 */ (b) => ({
                    value: b.project,
                    label: ('repo' in b ? b.repo : b.name) + ' · ' + b.project,
                  }),
                )}
                onChange={setSelected}
                disabled={load.isPending}
                placeholder="选择绑定的项目"
              />
              {tapd && <Select aria-label="TAPD 工单类型" value={kind} onChange={setKind}
                disabled={load.isPending} options={[
                  { label: '缺陷', value: 'bug' }, { label: '需求', value: 'story' }, { label: '任务', value: 'task' },
                ]} />}
              <Input
                aria-label={tapd ? 'TAPD 工单链接或编号' : 'GitHub Issue 链接'}
                placeholder={tapd ? '粘贴工单链接或完整数字编号' : 'https://github.com/owner/repository/issues/128'}
                disabled={load.isPending}
                maxLength={420}
                value={url}
                onChange={/* 不解析外部地址。 */ (e) => setUrl(e.target.value)}
              />
            </>
          )}
        </div>
      </Modal>
    </>
  );
}

/** 项目级问答不创建工作树，转工单时将用户看到的版本与命中一并保留。 */
export function ResearchEntry({
  projects,
  initial,
  close,
  convert,
}: {
  projects: LocalProjectOption[];
  initial: string;
  close: () => void;
  convert: (i: Investigation) => void;
}) {
  const [project, setProject] = useState(initial || projects[0]?.id);
  const [query, setQuery] = useState('');
  const [mode, setMode] = useState('search');
  const [answer, setAnswer] = useState(false);
  const ask = useForgeAction<Investigation>();
  const data = ask.data;
  return (
    <Modal open title="代码问答" width={700} onCancel={close} footer={null}>
      <div className="fg fg-research">
        <div className="fg-row">
          <Select
            aria-label="调查项目"
            value={project}
            options={projects.map(/* Git 项目。 */ (p) => ({ value: p.id, label: p.label }))}
            onChange={
              /* 不跨项目复用结果。 */ (v) => {
                setProject(v);
                ask.reset();
              }
            }
          />
          <Select
            aria-label="查询范围"
            value={mode}
            options={Object.entries({
              search: '文本',
              definition: '定义',
              references: '引用',
              callers: '调用方',
              callees: '被调用方',
              impact: '影响范围',
              tests: '相关测试',
            }).map(/* 与现有索引选项一致。 */ ([value, label]) => ({ value, label }))}
            onChange={setMode}
          />
        </div>
        <Input.TextArea
          aria-label="代码问题"
          autoSize={{ minRows: 3, maxRows: 8 }}
          placeholder="输入符号名、异常或关键词"
          value={query}
          onChange={/* 仅记录尚未提交的问题。 */ (e) => setQuery(e.target.value)}
        />
        <div className="fg-row fg-research-actions">
          <Checkbox
            checked={answer}
            onChange={/* 每次由用户同意模型读取命中。 */ (e) => setAnswer(e.target.checked)}
          >
            向模型发送问题和命中代码
          </Checkbox>
          <Button
            type="primary"
            loading={ask.isPending}
            disabled={!query.trim() || !project}
            onClick={
              /* 纯检索不调用模型。 */ () =>
                ask.mutate({
                  path: 'research',
                  body: { project_id: project, query, mode, answer, version: 1 },
                })
            }
          >
            开始调查
          </Button>
        </div>
        <ForgeError error={ask.error} />
        {data && (
          <>
            <small>
              {data.commit.slice(0, 12)}　{data.hits.length} 处命中
              {data.limited ? ' · 结果已截断' : ''}
            </small>
            {data.answer && <p>{data.answer.text}</p>}
            <div className="fg-hits">{data.hits.slice(0, 20).map(
              /* 固定版本位置。 */ (h, i) => (
                <code key={i}>
                  {h.path}:{h.line}　{h.symbol}
                  {h.uncertain ? '（待核对）' : ''}
                </code>
              ),
            )}</div>
            <Button onClick={/* 用户决定是否建立工单。 */ () => convert(data)}>转为修复工单</Button>
          </>
        )}
      </div>
    </Modal>
  );
}
