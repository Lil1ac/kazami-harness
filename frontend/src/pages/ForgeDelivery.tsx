import { useState } from 'react';
import { Alert, Button, Checkbox, Input, Modal, Popconfirm } from 'antd';
import { GithubOutlined } from '@ant-design/icons';
import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router';
import { request } from '../api';
import { type Book, type Candidate, useChange } from './issueBook';
import { type Delivery, type Preview, type Revision, useForge, useForgeAction } from './forge';
import { ForgeError } from './ForgeSettings';

/** 统一远端结论的显示，未知结果保留原值供核对。 */
const states: Record<string, string> = {
  queued: '排队',
  in_progress: '执行中',
  completed: '完成',
  waiting: '等待',
  pending: '待定',
  success: '通过',
  failure: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
  timed_out: '超时',
  action_required: '需确认',
  neutral: '中立',
  unknown: '待核对',
  error: '异常',
  open: '开放',
  closed: '关闭',
  merged: '已合并',
  published: '已发布',
  pushing: '正在推送',
  writing: '正在写入 PR',
  pushed: '已推送',
  committed: '已生成提交',
  retry: '待重新确认',
  preview: '待确认',
};

/** 展示仓库外部修订，只有显式选中的资料会进入下一轮模型输入。 */
function RemoteMaterial({ item, book }: { item: Revision; book: Book }) {
  const change = useChange(book);
  const name =
    (item.kind === 'review' ? 'PR 意见' : item.kind === 'comment' ? 'Issue 评论' : 'Issue 原文') +
    ' · ' +
    (item.author || 'GitHub');
  return (
    <details className="fg-record">
      <summary>
        {name}　<time>{item.updated?.slice(0, 10)}</time>
      </summary>
      {item.title && <strong>{item.title}</strong>}
      {item.path && (
        <code>
          {item.path}:{item.line} {item.sha?.slice(0, 8)}
        </code>
      )}
      <pre>{item.body || '未填写正文'}</pre>
      {item.body && (
        <Button
          size="small"
          disabled={change.isPending || change.isSuccess}
          onClick={
            /* 使用现有脱敏材料入口。 */ () =>
              change.mutate({
                path: 'materials',
                body: { kind: 'comment', name, text: item.body, share: true },
              })
          }
        >
          {change.isSuccess ? '已加入材料' : '加入下轮上下文'}
        </Button>
      )}
      <ForgeError error={change.error} />
    </details>
  );
}

/** 草稿的任何编辑都会撤销本页发布确认，重新核对完整文件树。 */
function PublishPanel({
  path,
  run,
  previous,
}: {
  path: string;
  run: Candidate;
  previous?: Preview;
}) {
  const action = useForgeAction<Preview>();
  const confirm = useForgeAction<{ id: string }>();
  const navigate = useNavigate();
  const [draft, setDraft] = useState<Preview>();
  const [fixed, setFixed] = useState(false);
  const [reference, setReference] = useState(true);
  /** 根据当前表单生成可确认预览，无远端写入。 */
  function prepare() {
    const fields = draft
      ? {
          title: draft.title,
          body: draft.body,
          base: draft.base,
          branch: draft.branch,
          message: draft.message,
          reference,
        }
      : {};
    action.mutate(
      { path: path + 'preview', body: { ...fields, run: run.run_id } },
      {
        onSuccess: /* 存储宿主确认过的正文。 */ (p) => {
          setDraft(p);
          setFixed(true);
        },
      },
    );
  }
  /** 发布请求只传预览标识与指纹，重试沿用同一份提交。 */
  function submit(item: Preview) {
    confirm.mutate(
      { path: path + 'publish', body: { preview: item.id, fingerprint: item.fingerprint } },
      { onSuccess: /* 转到统一后台队列。 */ (job) => navigate('/jobs/' + job.id) },
    );
  }
  /** 修改任一字段使刚才的确认内容失效。 */
  function change(key: keyof Preview, value: string) {
    if (draft) setDraft({ ...draft, [key]: value });
    setFixed(false);
  }
  return (
    <>
      {previous &&
      ['unknown', 'pushed', 'writing', 'pushing', 'committed', 'retry'].includes(previous.state) ? (
        <div className="fg-row">
          <span>{states[previous.state]}</span>
          {previous.state === 'retry' ? (
            <Popconfirm
              title="继续发布原草稿？"
              description={
                <div className="fg-resume">
                  <strong>
                    {previous.repo} · {previous.branch} → {previous.base}
                  </strong>
                  <div>提交说明 · {previous.message}</div>
                  <div>PR 标题 · {previous.title}</div>
                  <pre>{previous.body}</pre>
                  {previous.pushed
                    ? '已核对推送结果，仅写入草稿 PR。'
                    : '将推送原提交并写入草稿 PR。'}
                </div>
              }
              okText="确认继续发布"
              cancelText="取消"
              onConfirm={/* 只在对账后重试未完成的步骤。 */ () => submit(previous)}
            >
              <Button loading={confirm.isPending}>查看原稿并继续</Button>
            </Popconfirm>
          ) : (
            <Button
              loading={action.isPending}
              onClick={
                /* 先只读查分支与 PR。 */ () =>
                  action.mutate({
                    path: path + 'reconcile',
                    body: { preview: previous.id, fingerprint: previous.fingerprint },
                  })
              }
            >
              核对远端结果
            </Button>
          )}
        </div>
      ) : (
        <Button loading={action.isPending} onClick={prepare}>
          预览草稿 PR
        </Button>
      )}
      {!draft && <ForgeError error={action.error || confirm.error} />}
      <Modal
        title={draft?.number ? '更新草稿 PR #' + draft.number : '发布草稿 PR'}
        open={!!draft}
        onCancel={/* 不保留已取消预览。 */ () => setDraft(undefined)}
        width={680}
        okText={
          fixed ? '确认推送并' + (draft?.number ? '更新' : '创建') + '草稿 PR' : '重新核对预览'
        }
        cancelText="取消"
        confirmLoading={confirm.isPending || action.isPending}
        onOk={/* 编辑后需要第二次明确确认。 */ () => (draft && fixed ? submit(draft) : prepare())}
      >
        {draft && (
          <div className="fg fg-publication">
            <strong className="fg-publication-target">
              {draft.repo}　目标 {draft.base_sha.slice(0, 10)}
            </strong>
            <div className="fg-row">
              <label>
                修复分支
                <Input
                  disabled={!!draft.number}
                  value={draft.branch}
                  onChange={/* 编辑来源分支。 */ (e) => change('branch', e.target.value)}
                />
              </label>
              <label>
                目标分支
                <Input
                  disabled={!!draft.number}
                  value={draft.base}
                  onChange={/* 编辑目标。 */ (e) => change('base', e.target.value)}
                />
              </label>
            </div>
            <label>
              提交说明
              <Input
                value={draft.message}
                onChange={/* 编辑提交说明。 */ (e) => change('message', e.target.value)}
              />
            </label>
            <label>
              PR 标题
              <Input
                value={draft.title}
                onChange={/* 编辑标题。 */ (e) => change('title', e.target.value)}
              />
            </label>
            <label>
              公开正文
              <Input.TextArea
                rows={9}
                value={draft.body}
                onChange={/* 编辑公开正文。 */ (e) => change('body', e.target.value)}
              />
            </label>
            <Checkbox
              checked={reference}
              onChange={
                /* 取消引用只移除自动生成的尾行。 */ (e) => {
                  setReference(e.target.checked);
                  change('body', draft.body.replace(/\n\nRefs #\d+$/, ''));
                }
              }
            >
              引用来源 Issue
            </Checkbox>
            <small>
              本次将推送已批准的候选 {draft.run.slice(0, 8)}，请检查对外内容。不会合并 PR。
            </small>
            <ForgeError error={action.error || confirm.error} />
          </div>
        )}
      </Modal>
    </>
  );
}

/** 文字仅在单独确认后发往已绑定的 Issue，结果不明沿用同一编号核对。 */
function PublicComment({
  path,
  repo,
  number,
  version,
}: {
  path: string;
  repo: string;
  number: number;
  version: string;
}) {
  const change = useForgeAction<{ remote: string }>();
  const [text, setText] = useState('');
  const [key, setKey] = useState(/* 每份评论独立编号。 */ () => crypto.randomUUID());
  return (
    <details>
      <summary>回复 Issue</summary>
      <div className="fg">
        <Input.TextArea
          placeholder="公开评论"
          value={text}
          maxLength={6000}
          onChange={
            /* 内容改变即开启独立草稿。 */ (e) => {
              setText(e.target.value);
              setKey(crypto.randomUUID());
              change.reset();
            }
          }
        />
        <Popconfirm
          title={'发送至 ' + repo + ' #' + number + '？'}
          description="评论将对该仓库的读者可见"
          okText="确认发送"
          cancelText="取消"
          onConfirm={
            /* 只发布确认过的用户正文。 */ () =>
              change.mutate({
                path: path + 'comment',
                body: { request: key, number, version, text },
              })
          }
        >
          <Button loading={change.isPending} disabled={!text.trim() || change.isSuccess}>
            {change.isSuccess ? '已发送' : change.isError ? '核对评论结果' : '发送评论'}
          </Button>
        </Popconfirm>
        <ForgeError error={change.error} />
      </div>
    </details>
  );
}

/** 远端检查显示实际受检版本和重跑批次，过期结果不提供返修动作。 */
function CheckRows({ checks }: { checks: Delivery['checks'] }) {
  return (
    <>
      {checks.map(
        /* 每次检查独立展开。 */ (x) => (
          <details className="fg-record" key={x.id}>
            <summary>
              <span className={'fg-dot ' + x.state} />
              {x.name}　{states[x.state] ?? x.state}　<code>{x.target.slice(0, 8)}</code>
            </summary>
            <small>
              第 {x.attempt} 次　{x.reason}　{x.started && new Date(x.started).toLocaleString()}
              {x.started && x.finished
                ? ' · ' +
                  Math.max(0, Math.round((Date.parse(x.finished) - Date.parse(x.started)) / 1000)) +
                  ' 秒'
                : ''}
            </small>
            {x.detail && <pre>{x.detail}</pre>}
            {x.url?.startsWith('https://github.com/') && (
              <a href={x.url} target="_blank" rel="noreferrer">
                查看远端日志
              </a>
            )}
          </details>
        ),
      )}
    </>
  );
}

/** 复用同一面板展示工单与候选交付，跨版本只展示事实，动作用真实来源限定。 */
export function ForgeDelivery({ book, run }: { book: Book; run?: Candidate }) {
  const options = useForge();
  const binding = options.data?.bindings.find(
    /* 当前仓库。 */ (b) => b.project === book.project_id,
  );
  const path = 'issues/' + book.id + '/';
  const { data, error } = useQuery({
    queryKey: ['delivery', book.id],
    queryFn: /* 重入后恢复公开回执。 */ () => request<Delivery>('/api/forge/issues/' + book.id),
    refetchInterval: binding?.enabled ? 5000 : false,
  });
  const act = useForgeAction<{ id: string }>();
  const [owner, setOwner] = useState('');
  const [note, setNote] = useState('');
  const navigate = useNavigate();
  if (!binding && !data?.source && !data?.pr) return null;
  if (!data) return <ForgeError error={error} />;
  const { pr, handoff, source } = data;
  const taking = handoff?.action === 'take';
  const current = book.summary.latest?.run_id;
  const allowed = !!binding?.enabled && book.state === 'active';
  const previous = data.publications.find(
    /* 忽略其他候选和取消预览。 */ (p) => p.run === run?.run_id && p.state !== 'preview',
  );
  const same = !!pr && (!run || run.run_id === pr.run);
  const older = data.history.filter(
    /* 留存原提交及早期批次。 */ (h) =>
      !data.checks.some(/* 过滤当前检查。 */ (x) => x.id === h.id),
  );
  return (
    <section className="fg fg-section" id="forge-delivery">
      <div className="fg-row">
        <h2><GithubOutlined aria-hidden />GitHub</h2>
        {source && binding && (
          <a
            href={'https://github.com/' + binding.repo + '/issues/' + source.number}
            target="_blank"
            rel="noreferrer"
          >
            Issue #{source.number} · {states[source.state]}
          </a>
        )}
        {pr && binding && (
          <a
            href={'https://github.com/' + binding.repo + '/pull/' + pr.number}
            target="_blank"
            rel="noreferrer"
          >
            PR #{pr.number} · {states[pr.state]}
          </a>
        )}
        {allowed && (
          <Button
            size="small"
            loading={act.isPending}
            onClick={
              /* 同步进入后台。 */ () =>
                act.mutate({ path: 'projects/' + book.project_id + '/sync' })
            }
          >
            同步
          </Button>
        )}
        {act.data && act.variables?.path.endsWith('/sync') && (
          <Link to={'/jobs/' + act.data.id}>查看进度</Link>
        )}
        {run &&
          run.run_id === current &&
          run.review.decision === 'approve' &&
          allowed &&
          (!same || previous?.state !== 'published') && (
            <PublishPanel key={run.run_id} path={path} run={run} previous={previous} />
          )}
      </div>
      {!allowed && <small>已暂停远端操作</small>}
      {source && (
        <small>
          {source.title}　{source.labels.join(' / ')}
        </small>
      )}
      {pr && (
        <div className="fg">
          <div className="fg-row">
            <b>CI · {pr.ci}</b>
            <code>{pr.head.slice(0, 10)}</code>
            {!same && <Link to={'/issues/' + book.id + '/review?run=' + pr.run}>查看对应候选</Link>}
            {pr.changed && <span>当前远端 {pr.actual?.slice(0, 10)}，请核对分支</span>}
          </div>
          {pr.gaps.length > 0 && (
            <Alert type="warning" title={'缺少检查数据 · ' + pr.gaps.join('、')} />
          )}
          <CheckRows checks={data.checks} />
          {older.length > 0 && (
            <details>
              <summary>历史检查 · {older.length}</summary>
              <CheckRows checks={older} />
            </details>
          )}
          {same && pr.run === current && pr.eligible && allowed && !taking && (
            <Button
              disabled={data.spent >= data.repair_limit}
              loading={act.isPending}
              onClick={
                /* 明确按本版证据启动返修。 */ () =>
                  act.mutate(
                    { path: path + 'repair', body: { version: pr.evidence } },
                    {
                      onSuccess: /* 定位原会话的后续作业。 */ (job) => navigate('/jobs/' + job.id),
                    },
                  )
              }
            >
              根据 CI 返修 · 已用 {data.spent}/{data.repair_limit}
            </Button>
          )}
        </div>
      )}
      {data.revisions.length > 0 && (
        <details>
          <summary>原文、评论与审阅 · {data.revisions.length}</summary>
          {data.revisions.map(
            /* 修改过的原文也单独呈现。 */ (r) => (
              <RemoteMaterial key={r.id} item={r} book={book} />
            ),
          )}
        </details>
      )}
      {source && binding && allowed && !run && (
        <PublicComment
          path={path}
          repo={binding.repo}
          number={source.number}
          version={binding.version}
        />
      )}
      {data.steps.length > 0 && (
        <details>
          <summary>发布记录</summary>
          {data.steps.map(
            /* 每一步有独立回执。 */ (s) => (
              <small key={s.id}>
                {new Date(s.at).toLocaleString()}　{states[s.state]}　{s.commit?.slice(0, 8)}
              </small>
            ),
          )}
        </details>
      )}
      <details>
        <summary>{taking ? '已由 ' + (handoff?.owner || '维护者') + ' 接手' : '人工接手'}</summary>
        <div className="fg">
          {data.transfers.map(
            /* 保留每次处理依据。 */ (t) => (
              <small key={t.id}>
                {t.owner} · {t.action === 'take' ? '接手' : '恢复'}　{t.note}
              </small>
            ),
          )}
          <small>已用返修 {data.spent}/{data.repair_limit}　接手会停止后续自动返修，运行中的任务请在队列处理。</small>
          <Input
            placeholder="接手人"
            value={owner}
            onChange={/* 只记录协作身份。 */ (e) => setOwner(e.target.value)}
          />
          <Input.TextArea
            placeholder="交接说明"
            value={note}
            onChange={/* 保留交接依据。 */ (e) => setNote(e.target.value)}
          />
          <Button
            disabled={!note.trim()}
            loading={act.isPending}
            onClick={
              /* 交接不自动授予其他权限。 */ () =>
                act.mutate(
                  {
                    path: path + 'handoff',
                    body: {
                      version: handoff?.version || '0',
                      action: taking ? 'resume' : 'take',
                      owner: owner || handoff?.owner || '维护者',
                      note,
                    },
                  },
                  { onSuccess: /* 清空已提交的说明。 */ () => setNote('') },
                )
            }
          >
            {taking ? '恢复自动处理' : '确认接手'}
          </Button>
        </div>
      </details>
      <ForgeError error={act.error || error} />
    </section>
  );
}
