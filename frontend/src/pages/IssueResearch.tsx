import { useState } from 'react';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { Button, Input, Select, Checkbox, Modal, Popconfirm } from 'antd';
import { useQuery } from '@tanstack/react-query';
import { request } from '../api';
import type { LocalProjectOption } from '../types';
import { type Book, type Investigation, useChange } from './issueBook';
import { Failure } from './IssuesPage';

const kinds: Record<string, string> = {
  comment: '评论',
  trace: '异常堆栈',
  log: '运行日志',
  image: '图片',
  snippet: '代码片段',
  http: 'HTTP 请求与响应',
  cli: '命令与输出',
}; // 只接收材料，不把命令当成执行权限。
const sides: Record<string, string> = {
  report: '原始报告',
  baseline: '修复前',
  candidate: '修复后',
}; // 人工记录独立于宿主实测。
const directions: Record<string, string> = {
  search: '综合检索',
  definition: '定义',
  references: '引用',
  callers: '调用方',
  callees: '被调用方',
  impact: '影响范围',
  tests: '相关测试',
}; // 查询方向由宿主校验。
const roles: Record<string, string> = {
  call: '调用',
  definition: '定义',
  reference: '引用',
  text: '文本',
}; // 文本结果只作为线索。

/** 将简短字典转为可键盘选择的下拉选项。 */
function choices(labels: Record<string, string>) {
  return Object.entries(labels).map(
    /* 业务键不随文案变化。 */ ([value, label]) => ({ value, label }),
  );
}

/** 在本机读取用户选中的图片，限制原件大小并仅返回编码部分。 */
async function imageData(file: File) {
  if (file.size > 2 * 1024 * 1024) throw new Error('图片不能超过 2 MiB');
  const bytes = new Uint8Array(await file.arrayBuffer());
  let data = '';
  for (let i = 0; i < bytes.length; i += 8192)
    data += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(data);
}

/** 管理本机材料。run 可将人工观察限定到一个实际候选及验收条件。 */
export function Materials({ book, run }: { book: Book; run?: string }) {
  const viewer = useWorkerNode()?.role === 'viewer';
  const [kind, setKind] = useState('comment');
  const [name, setName] = useState('');
  const [text, setText] = useState('');
  const [share, setShare] = useState(false);
  const [editing, setEditing] = useState(false);
  const [side, setSide] = useState(run ? 'candidate' : 'report');
  const [criterion, setCriterion] = useState('');
  const [file, setFile] = useState<File>();
  const [problem, setProblem] = useState('');
  const [original, setOriginal] = useState('');
  const [loading, setLoading] = useState(false);
  const change = useChange(book);
  const observed = book.runs.find(/* 观察归属。 */ (r) => r.run_id === run);
  const version = observed?.revision;
  const issue = book.revisions.find(/* 仅显示当时条件。 */ (i) => i.revision === version);
  const base = '/api/issues/' + book.id + '/materials/';
  const items = book.materials.filter(
    /* 审阅时不把其他版本的观察并入当前候选。 */ (m) => !run || m.run_id === run,
  );
  /** 上传材料到本地工作存储，只有明确选择的预览参与下一轮。 */
  async function save() {
    setLoading(true);
    setProblem('');
    try {
      const image = kind === 'image' && file ? await imageData(file) : '';
      await change.mutateAsync({
        path: 'materials',
        body: {
          kind,
          name: name.trim() || file?.name || kinds[kind],
          text,
          share,
          image,
          side,
          criterion_id: criterion,
          run_id: run,
        },
      });
      setFile(undefined);
      setText('');
      setName('');
      setShare(false);
      setEditing(false);
    } catch (error) {
      if (error instanceof Error) setProblem(error.message);
    } finally {
      setLoading(false);
    }
  }
  return (
    <section>
      <div className="ib-row">
        <h2>
          {run ? '前后观察' : '问题材料'} · {items.length}
        </h2>
        {!viewer && <Button onClick={/* 仅展开本地表单。 */ () => setEditing(!editing)}>
          {editing ? '收起' : '补充材料'}
        </Button>}
      </div>
      {!viewer && editing && (
        <div className="ib-stack">
          <div className="ib-row">
            <Select
              aria-label="材料类型"
              value={kind}
              options={choices(kinds)}
              onChange={
                /* 切换类型移除未上传文件。 */ (value) => {
                  setKind(value);
                  setFile(undefined);
                }
              }
            />
            <Input
              placeholder="出处或文件名"
              value={name}
              onChange={/* 文本标签不参与路径解析。 */ (e) => setName(e.target.value)}
            />
          </div>
          {run && (
            <div className="ib-row">
              <Select
                aria-label="观察版本"
                value={side}
                onChange={setSide}
                options={choices(sides).slice(1)}
              />
              <Select
                aria-label="观察条件"
                placeholder="关联条件"
                value={criterion || undefined}
                onChange={setCriterion}
                options={issue?.criteria.map(
                  /* 绑定条件编号。 */ (c) => ({ label: c.text, value: c.id }),
                )}
              />
            </div>
          )}
          {kind === 'image' && (
            <label>
              <input
                aria-label="选择图片"
                type="file"
                accept="image/png,image/jpeg"
                onChange={/* 浏览器仅提供用户选中的文件。 */ (e) => setFile(e.target.files?.[0])}
              />
              <small>单帧 PNG 或 JPEG，最多 2 MiB、1600 万像素</small>
            </label>
          )}
          <Input.TextArea
            placeholder={kind === 'image' ? '图片说明（可选）' : '粘贴材料原文'}
            autoSize={{ minRows: 3, maxRows: 9 }}
            maxLength={65536}
            value={text}
            onChange={/* 本地草稿。 */ (e) => setText(e.target.value)}
          />
          <Checkbox
            checked={share}
            onChange={/* 不发送图片原件。 */ (e) => setShare(e.target.checked)}
          >
            下一轮修复可引用脱敏文字预览
          </Checkbox>
          <Button
            loading={loading}
            disabled={(run && !criterion) || (kind === 'image' ? !file : !text.trim())}
            onClick={/* 防止重复提交原件。 */ () => void save()}
          >
            保存材料
          </Button>
          {problem && <p role="alert">{problem}</p>}
        </div>
      )}
      <div className={run ? 'ib-evidence' : ''}>
        {items.map(
          /* 展示原始证据与预览的分界。 */ (m) => (
            <article key={m.id}>
              <strong>
                {sides[m.side]} · {m.name}
                {m.check_request_id &&
                m.check_request_id !==
                  book.runs.find(/* 截图按原批次匹配。 */ (row) => row.run_id === m.run_id)?.review
                    .check_request_id
                  ? ' · 历史批次'
                  : ''}
              </strong>
              <small>
                {kinds[m.kind]} · {m.share ? '可引用摘要' : '仅本机'} ·{' '}
                {new Date(m.at).toLocaleString()}
              </small>
              {m.criterion_id && (
                <p>
                  {issue?.criteria.find(/* 对应条件。 */ (c) => c.id === m.criterion_id)?.text ??
                    m.criterion_id}{' '}
                  · {m.patch?.slice(0, 10)}
                </p>
              )}
              {m.kind === 'image' && (
                <a href={base + m.id} target="_blank" rel="noreferrer">
                  <img alt={m.name} src={base + m.id} />
                </a>
              )}
              {m.kind === 'image' && (
                <>
                  <small>
                    {m.check_request_id
                      ? '登记检查 · ' + m.check_request_id.slice(0, 8)
                      : '人工上传'}
                  </small>
                  {!viewer && <Popconfirm
                    title="将未脱敏的原图发给已配置模型？需要模型支持图片输入。"
                    okText="发送原图"
                    cancelText="取消"
                    onConfirm={
                      /* 仅发送此原件一次。 */ () =>
                        change.mutate({ path: 'materials/' + m.id + '/analysis', body: {} })
                    }
                  >
                    <Button size="small" loading={change.isPending}>
                      分析图片
                    </Button>
                  </Popconfirm>}
                  {m.observation && <p>模型观察　{m.observation.text}</p>}
                </>
              )}
              {m.preview && <pre>{m.preview}</pre>}
              {m.locations.length > 0 && <small>{m.locations.join(' → ')}</small>}
              {m.signals.length > 0 && (
                <details>
                  <summary>提取线索</summary>
                  {m.signals.map(
                    /* 只展示原文片段，不自动修改验收条件。 */ (s, i) => (
                      <p key={i}>{s}</p>
                    ),
                  )}
                </details>
              )}
              <details>
                <summary>原件 · {m.bytes} B</summary>
                <small>SHA-256　{m.sha256}</small>
                {m.kind !== 'image' && (
                  <Button
                    onClick={
                      /* 原件可能含未脱敏信息，仅明确点击读取。 */ async () => {
                        const res = await fetch(base + m.id, { cache: 'no-store' });
                        setOriginal(res.ok ? await res.text() : '原件不可用');
                      }
                    }
                  >
                    查看未脱敏原文
                  </Button>
                )}
              </details>
            </article>
          ),
        )}
      </div>
      {!editing && <Failure error={change.error} />}
      <Modal
        title="本地原文"
        open={!!original}
        footer={null}
        onCancel={/* 关闭后清空原件。 */ () => setOriginal('')}
      >
        <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{original}</pre>
      </Modal>
    </section>
  );
}

/** 多项目调查始终固定一个只读仓库，选择其他仓库不改变修复目标。 */
export function InvestigationPanel({
  book,
  projects,
  split,
}: {
  book: Book;
  projects: LocalProjectOption[];
  split: (i: Investigation) => void;
}) {
  const [project, setProject] = useState(book.project_id);
  const [ref, setRef] = useState(book.base_commit);
  const [mode, setMode] = useState('search');
  const [query, setQuery] = useState('');
  const [hypothesis, setHypothesis] = useState('');
  const [answer, setAnswer] = useState(false);
  const [share, setShare] = useState(false);
  const change = useChange(book);
  const [focus, setFocus] = useState<{ item: Investigation; index: number }>();
  const preview = useQuery({
    queryKey: ['source', book.id, focus?.item.id, focus?.index],
    enabled: !!focus,
    retry: false,
    queryFn: /* 按命中序号回读，不接受本机文件路径。 */ () =>
      request<{ start: number; lines: string[] }>(
        '/api/issues/' + book.id + '/source/' + focus!.item.id + '/' + focus!.index,
      ),
  });
  /** 以当前表单执行只读查询，切换仓库或符号时重置模型授权。 */
  function investigate() {
    change.mutate(
      {
        path: 'investigations',
        body: { project_id: project, ref, query, mode, hypothesis, answer, share },
      },
      {
        onSuccess: /* 每次模型调用均单独选择。 */ () => {
          setAnswer(false);
          setShare(false);
        },
      },
    );
  }
  return (
    <section className="ib-stack">
      <h2>调查代码</h2>
      <div className="ib-row">
        <Select
          aria-label="只读调查项目"
          value={project}
          options={projects.map(/* 只允许已登记项目。 */ (p) => ({ value: p.id, label: p.label }))}
          onChange={
            /* 切换后默认所选项目当前 HEAD。 */ (id) => {
              setProject(id);
              setRef(id === book.project_id ? book.base_commit : 'HEAD');
              setAnswer(false);
              setShare(false);
            }
          }
        />
        <Input
          aria-label="调查分支或提交"
          value={ref}
          onChange={/* 调查时再解析。 */ (e) => setRef(e.target.value)}
        />
      </div>
      <div className="ib-row">
        <Select
          aria-label="调查方向"
          options={choices(directions)}
          value={mode}
          onChange={setMode}
        />
        <Input
          value={query}
          placeholder="异常、符号名或包含关键词的问题"
          onChange={/* 不自动发送。 */ (e) => setQuery(e.target.value)}
        />
        <Button
          type="primary"
          disabled={!query.trim() || !ref.trim() || book.state !== 'active'}
          loading={change.isPending}
          onClick={investigate}
        >
          开始调查
        </Button>
      </div>
      <Input
        placeholder="根因假设或反面证据（可选）"
        value={hypothesis}
        onChange={/* 与实际命中分开。 */ (e) => setHypothesis(e.target.value)}
      />
      <Checkbox
        checked={answer}
        onChange={/* 授权向审阅模型发送命中片段。 */ (e) => setAnswer(e.target.checked)}
      >
        将问题和最多 6 段源码交给模型分析
      </Checkbox>
      <Checkbox
        checked={share}
        onChange={/* 后续只传路径和假设。 */ (e) => setShare(e.target.checked)}
      >
        允许后续修复引用调查位置和假设
      </Checkbox>
      <Failure error={change.error} />
      {book.investigations
        .slice()
        .reverse()
        .map(
          /* 历史查询保持原项目和提交。 */ (i, n) => (
            <details key={i.id} open={n === 0}>
              <summary>
                {directions[i.mode]} · {i.query} · {i.hits.length} 处
              </summary>
              <small>
                {i.project_id} @ {i.commit.slice(0, 12)} · {i.provider} · 复用 {i.cached} / 解析{' '}
                {i.indexed}
                {i.fallback ? ' · 部分文件降级文本检索' : ''}
                {i.limited ? ' · 结果不完整' : ''}
              </small>
              {i.hypothesis && <p>人工记录　{i.hypothesis}</p>}
              {i.answer && (
                <p>
                  模型推断　{i.answer.text}　
                  {i.answer.refs.map(
                    /* 引用由宿主校验。 */ (index) => (
                      <Button
                        size="small"
                        key={index}
                        onClick={/* 打开固定来源。 */ () => setFocus({ item: i, index })}
                      >
                        [{index + 1}]
                      </Button>
                    ),
                  )}
                </p>
              )}
              <div className="ib-hits">
                {i.hits.map(
                  /* 固定行号可打开代码。 */ (hit, index) => (
                    <button
                      key={index}
                      onClick={/* 点击只回读。 */ () => setFocus({ item: i, index })}
                    >
                      <code>
                        {hit.path}:{hit.line}
                      </code>
                      <span>
                        {roles[hit.kind]} {hit.caller && hit.caller + ' → '}
                        {hit.symbol} {hit.test ? ' · 测试' : ''}
                        {hit.uncertain ? ' · 待核对' : ''}
                      </span>
                    </button>
                  ),
                )}
              </div>
              <Button onClick={/* 子工单独立确认写入仓库。 */ () => split(i)}>从调查拆单</Button>
            </details>
          ),
        )}
      <Modal
        width={900}
        title={
          focus &&
          focus.item.project_id +
            ' · ' +
            focus.item.hits[focus.index].path +
            ' @ ' +
            focus.item.commit.slice(0, 10)
        }
        open={!!focus}
        onCancel={/* 清理当前引用。 */ () => setFocus(undefined)}
        footer={null}
      >
        <Failure error={preview.error} />
        {preview.data && focus && (
          <pre className="ib-source">
            {preview.data.lines.map(
              /* 标出命中行。 */ (line, index) => {
                const number = preview.data.start + index;
                return (
                  <div
                    key={number}
                    className={number === focus.item.hits[focus.index].line ? 'ib-mark' : ''}
                  >
                    {String(number).padStart(4)}　{line}
                  </div>
                );
              },
            )}
          </pre>
        )}
      </Modal>
    </section>
  );
}
