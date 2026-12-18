import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { Alert, Button, Checkbox, Empty, Input, Select, Skeleton } from 'antd';
import { ArrowUpOutlined, ArrowRightOutlined, HistoryOutlined, RobotOutlined } from '@ant-design/icons';
import { Link, useSearchParams } from 'react-router';
import { errorMessage, getOptions, request } from '../api';
import { type Summary, send } from './issueBook';
import { ActionComposer, type Proposal, type Receipt, ReceiptLink, type Reference, channels } from './AssistantActions';
import './Assistant.css';

/** 查询上下文中不包含任何代码和凭据。 */
interface Question {
  message: string; // 原问题，仅显式选择智能理解才会发给模型。
  project_id: string; // 空串表示整个工作台。
  references: string[]; // 已引用的上一轮对象编号，空集表示不限定。
  interpret: boolean; // 一次性授权解释查询，不允许模型操作工单。
  scope?: string; // 快捷分组、翻页或刷新时使用已确认的筛选。
  keyword?: string; // 重查时沿用宿主确认的关键词，空串表示不筛选标题。
  offset?: number; // 从零开始的记录偏移量。
}

/** 只读回答来源于同一个工单快照。 */
interface Answer {
  answer: string; // 服务端从真实工单数汇总的回答。
  scope: string; keyword: string; // 可核对的实际筛选。
  total: number; // 全部匹配数，不含尚未转换的外部报告。
  items: (Reference & Summary & { project: string; next: string })[]; // 当前页可明确选择的对象。
  pending: Record<string, number>; // 外部报告单独提醒。
  proposal?: Proposal; // 明确指向待修复工单的首修预览，只保存在当前页面。
  ambiguous: string[]; missing: string[]; // 同号与未找到项禁止直接执行。
}

/** 已查询过的问题和范围，切换历史时重新核对最新事实。 */
interface Turn {
  question: Question; // 保留本页问句，离开页面时丢弃。
  answer: Answer; // 不用旧快照直接执行。
}

/** 从用户看过的问句 turn 得到不再次调用模型的只读重查参数，offset 默认回第一页。 */
function repeat(turn: Turn, offset = 0): Question {
  const { question, answer } = turn;
  return { ...question, keyword: answer.keyword, scope: answer.scope, offset, interpret: false };
}

/** 全局助手的任务查询和协调工作台。列表与预览不创建作业，多轮指代由用户明确引用。 */
export function AssistantPage() {
  const [params] = useSearchParams();
  const [project, setProject] = useState(params.get('project') ?? ''); // 当前提问范围。
  const [text, edit] = useState(''); // 用户自由输入的问题或补充，不能自动解释为执行指令。
  const [smart, setSmart] = useState(false); // 一次性选择，不随下一次自动继承。
  const [chosen, setChosen] = useState<Reference[]>([]); // 只保留当前页明确选中的记录。
  const [composer, setComposer] = useState<{ selected: Reference[]; initial: string; plan?: Proposal }>(); // 投递前冻结。
  const [turns, setTurns] = useState<Turn[]>([]); // 最近六次只读问题，不额外复制到浏览器存储。
  const options = useQuery({ queryKey: ['options'], queryFn: /* 读取登记的可见项目。 */ ({ signal }) => getOptions(signal) });
  const viewer = options.data?.node?.role === 'viewer';
  const homeQuestion = { message: '', project_id: project, references: [], interpret: false };
  const home = useQuery({
    queryKey: ['assistant-home', project],
    queryFn: /* 默认只读，刷新不调用模型。 */ () => send<Answer>('/api/assistant/query', homeQuestion),
    enabled: !turns.length,
    refetchInterval: chosen.length || composer ? false : 12000,
  });
  const history = useQuery({
    queryKey: ['assistant-history'],
    queryFn: /* 刷新页面后仍可打开已接纳动作。 */ () =>
      request<(Receipt & { title: string; project: string; at: string })[]>('/api/assistant/history'),
  });
  const search = useMutation({
    retry: false,
    mutationFn: /* 一次提问只有这一次可选的模型调用。 */ (question: Question) =>
      send<Answer>('/api/assistant/query', question),
    onSuccess: /* 回答换版，旧勾选不跟随新列表。 */ (answer, question) => {
      setTurns(/* 保留最近六次问题。 */ previous => [...previous.slice(-5), { question, answer }]);
      setChosen([]);
      if (!viewer && answer.proposal) {
        setComposer({ selected: answer.items, initial: '', plan: answer.proposal });
      }
      edit('');
      setSmart(false);
    },
  });
  const turn = turns.at(-1);
  const result = turn?.answer ?? home.data;
  const error = search.error || home.error || options.error;
  const projects = options.data?.recent_projects.filter(/* 只有 Git 项目接受工单。 */ p => p.kind === 'project') ?? [];
  const newIssueUrl = project ? '/issues?new=1&project=' + encodeURIComponent(project) : '/issues?new=1';
  const offset = turn?.question.offset ?? 0;
  const pending = Object.values(result?.pending ?? {}).reduce(/* 外部报告独立计数。 */ (sum, n) => sum + n, 0);

  /** 提交一条只读问题或 scope 快捷分组，不创建工单。引用范围只取用户勾选的项目。 */
  function ask(scope?: string) {
    if (search.isPending) return;
    search.mutate({ ...homeQuestion, scope, message: scope || text.trim(),
      references: chosen.map(/* 精确引用这几张。 */ item => item.id), interpret: !scope && smart && !!text.trim() });
  }

  /** 按 item 切换当前勾选，项目和版本随引用固定，最多同时处理十张。 */
  function select(item: Reference) {
    setChosen(/* 不能因为同号工单而撤销其他项目的选择。 */ prior =>
      prior.some(/* 按 UUID 识别。 */ row => row.id === item.id)
        ? prior.filter(/* 只删除本项。 */ row => row.id !== item.id) : [...prior, item].slice(0, 10));
  }

  /** 重置为 projectId 的实时总览，不保留前一个仓库的澄清内容和引用。 */
  function reset(projectId: string) {
    setProject(projectId);
    setChosen([]);
    setTurns([]);
    edit('');
    setSmart(false);
    search.reset();
  }

  return <section className="desk ib">
    <header className="desk-heading">
      <h1><RobotOutlined className="page-emblem" aria-hidden />全局助手</h1>
      {!viewer && <Link to={newIssueUrl}>新建工单</Link>}
      {!viewer && <Link to="/automations">接单规则</Link>}
    </header>
    <div className="desk-columns">
      <div className="desk-main">
        <div className="desk-search">
          <Input.TextArea aria-label="向全局助手提问" placeholder={viewer ? '输入工单编号、链接或进度问题' : '哪些工单在等我处理？也可以说「开始修复 #17 和 #22」'}
            maxLength={4000} variant="borderless" autoSize={{ minRows: 2, maxRows: 6 }} value={text}
            disabled={search.isPending} onChange={/* 输入只改变本地问题。 */ e => edit(e.target.value)}
            onPressEnter={/* 中文组字或换行不立即查询。 */ e => {
              if (!e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); ask(); }
            }} />
          <div className="desk-controls">
            <Select aria-label="提问项目" value={project} onChange={reset} disabled={search.isPending}
              options={[{ value: '', label: '全部项目' }, ...projects.map(/* 编号消除同名项目歧义。 */ p => ({ value: p.id, label: p.label + ' · ' + p.id }))]} />
            <Checkbox checked={smart} disabled={viewer || search.isPending}
              onChange={/* 只授权本次脱敏问题。 */ e => setSmart(e.target.checked)}>模型理解问题</Checkbox>
            <Button type="primary" loading={search.isPending} icon={<ArrowUpOutlined aria-hidden />}
              onClick={/* 默认只读。 */ () => ask()}>{chosen.length ? '追问所选' : '查询'}</Button>
          </div>
          {smart && <small>仅将这次问题脱敏后发给主模型，工单列表和源码留在宿主。</small>}
        </div>
        <div className="desk-shortcuts">
          {['待我处理', '待修复', '执行中', '被阻塞', '待我审阅', '已交付'].map(/* 快捷提问不使用模型。 */ group =>
            <Button key={group} type={result?.scope === group ? 'primary' : 'text'} size="small"
              disabled={search.isPending} onClick={/* 以所见选择为范围。 */ () => ask(group)}>{group}</Button>)}
          {turn && <Button size="small" type="link" disabled={search.isPending}
            onClick={/* 取消所有问题筛选。 */ () => reset(project)}>回到总览</Button>}
        </div>
        {error && <Alert showIcon type="error" title={errorMessage(error)} />}
        {result ? <section className="desk-results" aria-label="查询结果">
          {turn && <p className="desk-question">{turn.question.message || '当前工单'}
            {turn.question.references.length > 0 && ' · 引用 ' + turn.question.references.length + ' 张'}</p>}
          <h2 aria-live="polite">{result.answer}</h2>
          {!!pending && (viewer ? <small>待处理报告 {pending} 条</small> :
            <Link to={'/issues?inbox=1&project=' + encodeURIComponent(project)}>查看 {pending} 条待处理报告</Link>)}
          {!!result.ambiguous.length && <Alert type="warning" title={'编号重复，请按项目选择 · ' + result.ambiguous.join('、')} />}
          {!!result.missing.length && <small>没有找到 {result.missing.join('、')}</small>}
          {!!result.items.length && <div className="desk-actions desk-choose">
            <span>{chosen.length ? '已引用 ' + chosen.length + ' 张' : viewer ? '选择工单后可追问' : '选择工单后可追问或投递要求'}</span>
            {chosen.length > 0 && <Button type="text" size="small" onClick={/* 清空引用。 */ () => setChosen([])}>清空</Button>}
            {!viewer && <Button disabled={!chosen.length || search.isPending} onClick={/* 仅已选项进入预览。 */ () =>
              setComposer({ selected: chosen, initial: text })}>发要求</Button>}
          </div>}
          <div className="desk-list">
            {result.items.map(/* 用项目、来源和短号区分同名对象。 */ row => {
              const checked = chosen.some(/* 比较完整 UUID。 */ item => item.id === row.id);
              const path = '/issues/' + row.id;
              return <article key={row.id} className="desk-item" data-checked={checked}>
                <Checkbox checked={checked} aria-label={'引用 ' + row.project + ' ' + row.title}
                  disabled={search.isPending || (!checked && chosen.length >= 10)}
                  onChange={/* 选中本行。 */ () => select(row)} />
                <div><Link to={path}>{row.title}</Link><small>{row.project} · {row.source || row.id.slice(0, 8)} · {row.stage}
                  {row.open ? ' · ' + row.open + ' 条意见' : ''}</small>
                  {row.intake?.reason && <small>{row.intake.reason}</small>}</div>
                <Link className="desk-next" to={row.group === '待我审阅' ? path + '/review'
                  : ['待审批', '待澄清'].includes(row.group ?? '') && row.latest ? '/runs/' + row.latest.run_id : path}>
                  {viewer ? '查看详情' : row.next}<ArrowRightOutlined aria-hidden /></Link>
              </article>;
            })}
          </div>
          {!result.items.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无工单">
            {!viewer && <Link to={projects.length ? newIssueUrl : '/projects'}>{projects.length ? '新建工单' : '登记 Git 项目'}</Link>}
          </Empty>}
          {turn && result.total > 30 && <div className="desk-actions">
            <Button disabled={!offset || search.isPending} onClick={/* 复用已解释的分组。 */ () => search.mutate(repeat(turn, offset - 30))}>上一页</Button>
            {offset + 1}–{offset + result.items.length} / {result.total}
            <Button disabled={offset + 30 >= result.total || search.isPending} onClick={/* 不再次调用模型。 */ () =>
              search.mutate(repeat(turn, offset + 30))}>下一页</Button>
          </div>}
          {!turn && result.total > 30 && <Button onClick={/* 开启分页查询。 */ () => ask('进行中')}>查看全部 {result.total} 张</Button>}
        </section> : !error && <Skeleton active />}
      </div>
      <aside className="desk-history">
        {turns.length > 0 && <>
          <h2>本次提问</h2>
          {turns.slice().reverse().map(/* 点击旧问题只刷新事实，不重复解释。 */ (item, index) =>
            <Button key={index} type="text" disabled={search.isPending}
              onClick={/* 沿用原引用。 */ () => search.mutate(repeat(item))}>{item.question.message || item.answer.scope}</Button>)}
        </>}
        <h2><HistoryOutlined aria-hidden /> 最近投递</h2>
        {history.error && <Alert type="error" title={errorMessage(history.error)} />}
        {history.data?.length === 0 && <p>尚无投递记录</p>}
        {history.data?.map(/* 作业、会话和工单分别可追踪。 */ row =>
          <article key={row.request_id}>
            <Link to={'/issues/' + row.issue_id}>{row.title}</Link>
            <small>{row.project} · {row.channel && channels[row.channel]}</small>
            <ReceiptLink receipt={row} />
          </article>)}
      </aside>
    </div>
    {composer && <ActionComposer selected={composer.selected} initial={composer.initial} initialPlan={composer.plan}
      close={/* 不清空上次查询。 */ () => setComposer(undefined)}
      after={/* 投递后不沿用旧工单版本。 */ () => reset(project)} />}
  </section>;
}
