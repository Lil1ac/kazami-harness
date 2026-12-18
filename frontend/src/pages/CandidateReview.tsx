import { ForgeDelivery } from './ForgeDelivery';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { useState } from 'react';
import { useIsMutating, useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router';
import { Alert, Button, Input, Select, Checkbox, Popconfirm } from 'antd';
import { request } from '../api';
import { IssueReviewPanel } from '../components/IssueReviewPanel';
import { type Book, type Candidate, type Block, type Thread, useChange } from './issueBook';
import { Start, Failure } from './IssuesPage';
import { Materials } from './IssueResearch';

import { policyLabel, reviewHome, type ReviewStamp } from './reviewPolicy';

interface Diff {
  strategy: ReviewStamp; // 当前项目默认策略，已有审阅使用各自独立的签发记录。
  regression: Candidate['regression'] | null; // 未配置回归的工单由逐项对照决定能否批准。
  digest: string; // 当前比较的指纹。
  patch: string; // 候选相对基线的原始补丁指纹。
  blocks: Block[]; // 不过滤未归组块。
}
interface Position {
  block: Block; // 原始补丁区块。
  line?: number; // 可选单行定位。
  side: 'old' | 'new'; // 删除行使用旧坐标。
}
const states: Record<string, string> = {
  open: '待处理',
  answered: '已回应',
  recheck: '待复核',
  resolved: '已解决',
  dismissed: '已驳回',
}; // 只有最后两项解除阻塞。
const failures: Record<string, string> = {
  transient: '临时网络故障',
  behavior: '行为错误',
  timeout: '超时',
  invalid: '验证失效',
  information: '信息不足或未复现',
  environment: '环境异常',
}; // 分类来自实际回执。

/** 将标准统一补丁的上下文、删除、新增映射到正确一侧。 */
export function codeLines(block: Block) {
  let old = block.old,
    next = block.new;
  return block.text
    .replace(/\n$/, '')
    .split('\n')
    .map(
      /* 头部与文件元数据不占用源代码行。 */ (text, i) => {
        const valid = i > 0 && block.text.startsWith('@@ ') && /^[ +\-]/.test(text);
        const left = valid && !text.startsWith('+') ? old++ : undefined;
        const right = valid && !text.startsWith('-') ? next++ : undefined;
        return { text, left, right };
      },
    );
}

/** 根据 URL 还原候选和对比对象，切换后销毁旧锚点与未提交意见。 */
export function CandidateReview({ book }: { book: Book }) {
  const node = useWorkerNode();
  const [params, setParams] = useSearchParams();
  const run = book.runs.find(
    /* 默认当前有效运行。 */ (r) => r.available && r.run_id === (params.get('run') || book.summary.latest?.run_id),
  );
  const previous = params.get('previous') || '';
  const revisions = book.runs.map(
    /* 轮次和需求修订是不同维度。 */ (r, i) => ({
      label: '第 ' + (i + 1) + ' 轮 · ' + r.run_id.slice(0, 7),
      value: r.run_id,
      disabled: !r.available, // 保留实际轮次，尚无清单时不允许拉取补丁。
    }),
  );
  return (
    <>
      <div className="ib-row">
        <Link to={'/issues/' + book.id}>← 工单详情</Link>
        <h1>{book.summary.title}</h1>
        {run && !node && <Link to={'/evaluations?lab=edit&project='+encodeURIComponent(book.summary.project_id)+'&issue='+book.id+'&run='+run.run_id}>保存为评测题</Link>}
        {run && <Link to={'/runs/' + run.run_id + '?tab=files'}>{node?.role === 'viewer' ? '查看会话' : '返回会话与采纳'}</Link>}
      </div>
      <div className="ib-row ib-versions">
        <Select
          virtual={false}
          aria-label="审阅候选"
          value={run?.run_id}
          options={revisions}
          onChange={/* 切换候选重置比较对象。 */ (id) => setParams({ run: id })}
        />
        {run && (
          <>
            <span>对比</span>
            <Select
              virtual={false}
              aria-label="对比版本"
              value={previous}
              options={[
                { value: '', label: '原始基线 · ' + book.base_commit.slice(0, 8) },
                ...revisions.slice(0, book.runs.indexOf(run)),
              ]}
              onChange={
                /* 固定两棵历史树。 */ (id) =>
                  setParams(id ? { run: run.run_id, previous: id } : { run: run.run_id })
              }
            />
            <a href={'/api/runs/' + run.run_id + '/patch'} download>
              下载完整补丁
            </a>
          </>
        )}
      </div>
      {run ? (
        <Workspace key={run.run_id + previous} book={book} run={run} previous={previous} />
      ) : (
        <p>当前工单没有可审阅的候选。</p>
      )}
    </>
  );
}

/** 左侧导航、中间逐行差异、右侧意见；真实检查和人工决定始终对应完整候选。 */
function Workspace({ book, run, previous }: { book: Book; run: Candidate; previous: string }) {
  const node = useWorkerNode();
  const viewer = node?.role === 'viewer';
  const [position, setPosition] = useState<Position>();
  const [group, setGroup] = useState('');
  const [raw, setRaw] = useState(false);
  const [criterion, setCriterion] = useState('');
  const [text, setText] = useState('');
  const [blocking, setBlocking] = useState(false);
  const change = useChange(book);
  const id = run.run_id;
  const latest = book.summary.latest?.run_id === id && book.state === 'active';
  const issue = book.revisions.find(
    /* 按修订读取固定条件。 */ (item) => item.revision === run.revision,
  )!;
  const diff = useQuery({
    queryKey: ['issue-diff', book.id, id, previous],
    retry: false,
    enabled: !['queued', 'running', 'preparing'].includes(run.status),
    queryFn: /* 后端不接受任意 Git 参数。 */ () =>
      request<Diff>(
        '/api/issues/' + book.id + '/candidates/' + id + (previous ? '?previous=' + previous : ''),
      ),
  });
  const checksBusy =
    useIsMutating({ mutationKey: ['issue-action', id] }) > 0 || run.review.checking;
  const repair = run.review.repair;
  const blocks = diff.data?.blocks ?? [];
  const groups = Array.from(new Set(blocks.map(/* 所有块都归入分组。 */ (block) => block.group)));
  const ordered = raw
    ? blocks
    : groups.flatMap(
        /* 保持同组内部的 Git 顺序。 */ (title) =>
          blocks.filter(/* 只重排，不隐藏。 */ (b) => b.group === title),
      );
  const analysis = book.reviews
    .slice()
    .reverse()
    .find(/* 仅当前候选。 */ (r) => r.run_id === id);
  const open = book.threads.filter(
    /* 继续保留跨轮待处理的反馈。 */ (t) => !['resolved', 'dismissed'].includes(t.state),
  );
  /** 固定本次定位；滚动到编辑器，不自动发出评论。 */
  function select(point: Position) {
    setPosition(point);
    setGroup(point.block.group);
    document.getElementById('ib-comment')?.scrollIntoView({ block: 'nearest' });
  }
  /** 提交一条意见，只有服务端保存成功才清除正文。 */
  function comment() {
    change.mutate(
      {
        path: 'threads',
        body: {
          run_id: id,
          criterion_id: criterion,
          anchor: position?.block.anchor,
          line: position?.line,
          side: position?.side,
          text,
          blocking,
        },
      },
      {
        onSuccess: /* 保留用户选中的验收条件。 */ () => {
          setText('');
          setPosition(undefined);
          setBlocking(false);
        },
      },
    );
  }
  /** 独立审阅只基于完整候选；启用模型前显示发送范围。 */
  function analyze(use_model: boolean) {
    change.mutate({ path: 'analysis', body: { run_id: id, use_model } });
  }
  return (
    <>
      <Failure error={diff.error} />
      {!diff.isEnabled && <Link to={'/jobs/' + run.job}>修复尚未完成，查看作业</Link>}
      <div className="ib-review">
        <aside>
          <h2>变更意图</h2>
          <Checkbox
            checked={raw}
            onChange={/* 可恢复原补丁顺序。 */ (e) => setRaw(e.target.checked)}
          >
            按文件顺序
          </Checkbox>
          {groups.map(
            /* 入口只滚动，不移走其他修改。 */ (label) => (
              <article key={label}>
                <strong>{label}</strong>
                {blocks
                  .filter(/* 同一文件可有多个意图。 */ (b) => b.group === label)
                  .map(
                    /* 选择代码块。 */ (b) => (
                      <a className="ib-file" key={b.anchor} href={'#b' + b.anchor}>
                        {b.path} · {b.new || b.old}
                      </a>
                    ),
                  )}
              </article>
            ),
          )}
          <p>
            <a href="#ib-checks">查看验收与批准</a>
          </p>
          <small>{diff.data?.digest.slice(0, 16)}</small>
        </aside>
        <div className="ib-code">
          {previous && (
            <Alert type="info" title="仅显示两轮之间的变化。请切回原始基线添加行级意见。" />
          )}
          {diff.data && !blocks.length && <p>两个版本没有差异。</p>}
          {ordered.map(
            /* 显示真实文件名、分组来源和两侧行号。 */ (b) => (
              <article key={b.anchor} id={'b' + b.anchor}>
                <header>
                  <strong>
                    {b.old_path !== b.path ? b.old_path + ' → ' : ''}
                    {b.path}
                  </strong>
                  <small>
                    {b.group} · {b.origin}
                  </small>
                  {!viewer && !previous && (
                    <Button
                      size="small"
                      onClick={
                        /* 整块评论也适用于二进制。 */ () => select({ block: b, side: 'new' })
                      }
                    >
                      评论或改组
                    </Button>
                  )}
                </header>
                <div className="ib-lines">
                  {codeLines(b).map(
                    /* 点击新增、上下文或删除行分别绑定真实坐标。 */ (
                      { text, left, right },
                      index,
                    ) => {
                      const line = right ?? left;
                      return (
                        <button
                          key={index}
                          className={
                            text.startsWith('+') ? 'add' : text.startsWith('-') ? 'del' : ''
                          }
                          disabled={viewer || !!previous || line === undefined}
                          aria-label={line ? '评论 ' + b.path + ' 第 ' + line + ' 行' : undefined}
                          onClick={
                            /* 行号由宿主再次校验。 */ () =>
                              select({ block: b, line, side: right ? 'new' : 'old' })
                          }
                        >
                          <span>{left}</span>
                          <span>{right}</span>
                          <code>{text}</code>
                        </button>
                      );
                    },
                  )}
                </div>
              </article>
            ),
          )}
        </div>
        <aside className="ib-stack">
          {(!viewer || analysis) && <h2>独立审阅</h2>}
          {!viewer && diff.data?.strategy && <div className="ib-row">
            <span>{policyLabel(diff.data.strategy)}</span>
            {!node && <Link to={reviewHome + (diff.data.strategy.evolution ? '&id=' + diff.data.strategy.evolution : '')}>审阅策略详情</Link>}
          </div>}
          {!viewer && <div className="ib-row">
            <Button
              disabled={!diff.data || checksBusy}
              loading={change.isPending}
              onClick={/* 无模型的规则检查。 */ () => analyze(false)}
            >
              核对证据
            </Button>
            <Popconfirm
              title="将工单、完整文本改动、已选引用和检查结论发送给审阅模型？"
              okText="调用模型"
              cancelText="取消"
              onConfirm={/* 每次调用需要点击确认。 */ () => analyze(true)}
            >
              <Button disabled={!diff.data || checksBusy || change.isPending}>模型审阅</Button>
            </Popconfirm>
          </div>}
          {analysis && (
            <div>
              <small>
                {analysis.strategy && policyLabel(analysis.strategy) + ' · '}
                {analysis.model || '规则检查'}
                {analysis.usage?.total_tokens != null && ' · ' + analysis.usage.total_tokens + ' Token'}
                {analysis.elapsed_ms != null && ' · ' + (analysis.elapsed_ms / 1000).toFixed(1) + ' 秒'}
                {analysis.model ? ' · ' + analysis.attempts + ' 次请求' : ''} ·{' '}
                {new Date(analysis.at).toLocaleString()}
              </small>
              {!analysis.findings.length && <p>本次未提出意见</p>}
              {analysis.findings
                .filter(/* 模型意见已在下方可回复。 */ (f) => f.source === '规则')
                .map(
                  /* 规则只提供提示。 */ (f, i) => (
                    <p key={i}>{f.text}</p>
                  ),
                )}
            </div>
          )}
          <h2 id="ib-comment">审阅意见 · {open.length} 待处理</h2>
          {!viewer && <>
          {position && (
            <div>
              <p>
                {position.side === 'old' ? position.block.old_path : position.block.path}{' '}
                {position.line
                  ? ' · ' +
                    (position.side === 'old' ? '原版' : '候选') +
                    ' ' +
                    position.line +
                    ' 行'
                  : ''}{' '}
                <Button size="small" onClick={/* 取消定位。 */ () => setPosition(undefined)}>
                  清除
                </Button>
              </p>
              <div className="ib-row">
                <Input
                  value={group}
                  aria-label="变更意图"
                  onChange={/* 人工分组草稿。 */ (e) => setGroup(e.target.value)}
                />
                <Button
                  onClick={
                    /* 只调整当前块。 */ () =>
                      change.mutate({
                        path: 'groups',
                        body: { run_id: id, anchor: position.block.anchor, label: group },
                      })
                  }
                >
                  改组
                </Button>
              </div>
            </div>
          )}
          <Select
            virtual={false}
            aria-label="关联验收条件"
            value={criterion}
            onChange={setCriterion}
            options={[
              { label: '选择条件或点击代码行', value: '' },
              ...issue.criteria.map(
                /* 条件级意见允许无位置。 */ (c) => ({ value: c.id, label: c.text }),
              ),
            ]}
          />
          <Input.TextArea
            placeholder="具体问题或修改要求"
            value={text}
            onChange={/* 保留到保存成功。 */ (e) => setText(e.target.value)}
            autoSize={{ minRows: 2, maxRows: 8 }}
          />
          <Checkbox
            checked={blocking}
            onChange={/* 只有明确选择才阻止批准。 */ (e) => setBlocking(e.target.checked)}
          >
            解决前阻止批准
          </Checkbox>
          <Button
            disabled={!diff.data || !text.trim() || (!criterion && !position)}
            onClick={comment}
            loading={change.isPending}
          >
            提交意见
          </Button>
          <Failure error={change.error} />
          </>}
          {book.threads
            .slice()
            .reverse()
            .map(
              /* 每条意见有独立草稿。 */ (item) => (
                <Reply
                  key={item.id}
                  item={item}
                  book={book}
                  run={run}
                  blocks={previous ? [] : blocks}
                />
              ),
            )}
          {!viewer && latest && diff.data && open.length > 0 && !repair?.eligible && (
            <Start book={book} run={run} />
          )}
        </aside>
      </div>
      {!viewer && <ForgeDelivery book={book} run={run} />}
      <div className="ib-layout" id="ib-checks">
        <section>
          {open.some(/* 未处理高风险项由服务端再校验。 */ (t) => t.blocking) && (
            <Alert type="warning" title="仍有阻塞意见，处理后才能批准" />
          )}
          <IssueReviewPanel
            key={id}
            embedded
            runId={id}
            issue={issue}
            review={run.review}
            busy={checksBusy}
            projectTest={diff.data?.regression ?? undefined}
            changed={!!diff.data && !open.some(/* 阻塞时只禁用批准。 */ (t) => t.blocking)}
            readOnly={!latest || !diff.data}
          />
          {repair && repair.failures.length > 0 && (
            <article>
              <h2>返修建议</h2>
              <p>
                {repair.reason} · 剩余 {repair.remaining} 次
              </p>
              {repair.failures.map(
                /* 根据指纹追溯，不向客户端授予无限重试。 */ (f) => (
                  <details key={f.fingerprint}>
                    <summary>
                      {failures[f.kind]} · {f.fingerprint.slice(0, 10)}
                    </summary>
                    <pre>{f.detail}</pre>
                  </details>
                ),
              )}
              {!viewer && latest && repair.eligible && (
                <Start key={run.review.version} book={book} run={run} repair />
              )}
            </article>
          )}
          {!viewer && run.review.decision === 'approve' && (
            <Link className="ib-cta" to={'/runs/' + id + '?tab=files'}>
              准备合并与采纳
            </Link>
          )}
        </section>
        <aside>
          <Materials book={book} run={id} />
          {!node && book.summary.stage === '已采纳' && latest && <Experience book={book} run={run} />}
        </aside>
      </div>
    </>
  );
}

/** 历史意见只在代码上下文唯一一致时给出新定位，原始候选永远可追溯。 */
function Reply({
  item,
  book,
  run,
  blocks,
}: {
  item: Thread;
  book: Book;
  run: Candidate;
  blocks: Block[];
}) {
  const viewer = useWorkerNode()?.role === 'viewer';
  const [note, setNote] = useState('');
  const [state, setState] = useState('resolved');
  const change = useChange(book);
  const matches = blocks.filter(
    /* 完整上下文匹配。 */ (block) => block.previous_comments.includes(item.id),
  );
  return (
    <article className="ib-stack">
      <strong>
        {item.blocking ? '阻塞 · ' : ''}
        {states[item.state]} · {item.source}
      </strong>
      <Link to={'/issues/' + book.id + '/review?run=' + item.run_id}>
        {item.path || '原始候选'}
        {item.line ? ' · ' + (item.side === 'old' ? '原版 ' : '候选 ') + item.line +
          (item.end && item.end !== item.line ? '–' + item.end : '') + ' 行' : ''}
      </Link>
      {item.path &&
        (matches.length === 1 ? (
          <a href={'#b' + matches[0].anchor}>定位到当前代码块</a>
        ) : (
          <small>原位置已变化或存在歧义，请核对</small>
        ))}
      <p>{item.text}</p>
      {item.basis && (
        <small>
          {item.basis} · {item.suggestion}
        </small>
      )}
      {item.replies.map(
        /* 回应保留对应轮次。 */ (r, i) => (
          <small key={i}>
            {states[r.state]} · {r.run_id.slice(0, 8)}　{r.note}
          </small>
        ),
      )}
      {!viewer && <>
      <Input
        placeholder="填写处理依据"
        value={note}
        onChange={/* 提交前保持本地。 */ (e) => setNote(e.target.value)}
      />
      <div className="ib-row">
        <Select
          virtual={false}
          aria-label="意见状态"
          value={state}
          onChange={setState}
          options={Object.entries(states).map(
            /* 明确状态。 */ ([value, label]) => ({ value, label }),
          )}
        />
        <Button
          disabled={!note.trim()}
          onClick={
            /* 关闭意见必须有依据。 */ () =>
              change.mutate(
                {
                  path: 'threads/' + item.id,
                  body: { run_id: run.run_id, note, state, blocking: item.blocking },
                },
                { onSuccess: /* 服务端已保存。 */ () => setNote('') },
              )
          }
        >
          记录处理
        </Button>
      </div>
      <Failure error={change.error} />
      </>}
    </article>
  );
}

/** 在确认实际目标复验后保存项目经验，历史事实不会替代下一次测试。 */
function Experience({ book, run }: { book: Book; run: Candidate }) {
  const [action, setAction] = useState('');
  const [limits, setLimits] = useState('');
  const [key] = useState(/* 保存请求幂等。 */ () => crypto.randomUUID());
  const change = useChange(book);
  return (
    <section className="ib-stack">
      <h2>项目经验</h2>
      <p>
        {book.summary.title} · {run.review.accept_unverified ? '普通修复，已人工审核' : run.review.checks.length + ' 项验收'}
      </p>
      {book.experiences.some(/* 只显示链接，不缓存记忆正文。 */ (e) => e.run_id === run.run_id) ? (
        <Link to={'/projects/' + book.project_id}>管理已保存的项目记忆</Link>
      ) : (
        <>
          <Input.TextArea
            placeholder="根因、实际修复与检查建议"
            value={action}
            onChange={/* 人工核对原因。 */ (e) => setAction(e.target.value)}
          />
          <Input
            placeholder="适用范围与失效条件"
            value={limits}
            onChange={/* 限制经验外推。 */ (e) => setLimits(e.target.value)}
          />
          <Button
            disabled={!action.trim() || !limits.trim()}
            onClick={
              /* 只有明确确认后写入记忆。 */ () =>
                change.mutate({
                  path: 'experiences',
                  body: { run_id: run.run_id, action, limits, request_id: key },
                })
            }
          >
            确认保存项目经验
          </Button>
          <Failure error={change.error} />
        </>
      )}
    </section>
  );
}
