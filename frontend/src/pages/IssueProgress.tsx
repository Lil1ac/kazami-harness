import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Skeleton } from 'antd';
import { CodeOutlined, MessageOutlined } from '@ant-design/icons';
import { Link } from 'react-router';
import { errorMessage, getRun } from '../api';
import { eventSummary, eventLabels } from '../components/EventTrail';
import { runSummary } from '../components/RunStatus';
import { useRunEvents } from '../hooks/useRunEvents';
import { progressSnapshot } from '../progress';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { ActionComposer, type Reference } from './AssistantActions';
import type { Book, Candidate } from './issueBook';

/** 活动工作树的增量事件摘要，订阅结束时主动刷新对应工单和最终交付证据。 */
function LiveEvents({ id, issue }: {
  id: string; // 已建立工作树的运行，切换时重新挂载。
  issue: string; // 失效工单查询的唯一编号。
}) {
  const cache = useQueryClient();
  const { events, error, connection } = useRunEvents(id, true, /* 只刷新这一张工单和当前运行。 */ () => {
    void cache.invalidateQueries({ queryKey: ['issue-book', issue] });
    void cache.invalidateQueries({ queryKey: ['run', id] });
  });
  const progress = progressSnapshot(events);
  const recent = events.filter(/* 只列可读的执行证据，不展示原始授权参数。 */ e =>
    ['run_started', 'tool_started', 'tool_result', 'verification_started', 'verification_result',
      'repair_started', 'repair_stopped', 'assistant_message', 'agent_progress'].includes(e.type)).slice(-6);
  return <>
    {error && <Alert type="warning" title={error} />}
    {connection === 'reconnecting' && <small role="status">正在恢复事件流…</small>}
    {progress && <div><strong>{progress.title}</strong>
      <small>剩余 {progress.turns} 轮 · {progress.tools} 次工具 · {progress.seconds} 秒</small></div>}
    <ol className="ib-trace">
      {recent.map(/* 同一运行内按单调序号展示。 */ event =>
        <li key={event.seq}>
          <time dateTime={event.time_utc}>{new Date(event.time_utc).toLocaleTimeString()}</time>
          <span>{eventLabels[event.type]}　{eventSummary(event).slice(0, 155)}</span>
        </li>)}
    </ol>
  </>;
}

/** 工单详情中仅展示当前运行的活动与真实快照，历史补丁仍从各自候选入口访问。 */
export function IssueProgress({ book, latest }: {
  book: Book; // 当前工单含版本、状态及活动候选。
  latest?: Candidate; // 缺省表示尚未开始，不能展示虚构的进展。
}) {
  const [chosen, choose] = useState<Reference>(); // 打开时固定用户实际看到的版本。
  const waiting = latest && ['queued', 'preparing'].includes(latest.status); // 作业已接纳，清单可能尚未创建。
  const id = latest?.run_id ?? '';
  const current = useQuery({
    queryKey: ['run', id],
    queryFn: /* 只获取本轮的公开视图。 */ ({ signal }) => getRun(id, signal),
    enabled: !!id && !!latest?.available,
    retry: false,
    refetchInterval: /* 事件已更新时仍按低频校正预算计数。 */ q => q.state.data?.active ? 5000 : false,
  });
  const run = current.data;
  const changes = run?.project?.snapshot_status === 'ready' ? run.project.files : undefined;
  const node = useWorkerNode();
  const canMessage = node?.role !== 'viewer' && latest?.available && book.state === 'active' &&
    ['修复中', '待返修', '待审阅', '待验收', '执行失败'].includes(book.summary.stage);
  return <section className="ib-progress">
    <h2><CodeOutlined aria-hidden />修复进度</h2>
    {node && <Link to="/settings#node">{node.id} · {node.role === 'viewer' ? '只读' : '断网容器'}</Link>}
    {book.summary.intake?.reason && <Alert type="info" title={book.summary.intake.reason} />}
    {!latest ? <p className="muted">尚未开始修复</p>
      : !latest.available ? <Link to={'/jobs/' + latest.job}>{waiting ? '查看排队与资源占用' : '查看作业详情与错误'}</Link>
      : current.error ? <Alert type="error" title={errorMessage(current.error)} />
      : !run ? <Skeleton active paragraph={{ rows: 2 }} />
      : <>
        <div><strong>{runSummary(run).label}</strong>
          <small>{run.result.model_turns} 轮模型 · {run.result.tool_calls} 次工具</small>
        </div>
        {run.active && <LiveEvents key={id} id={id} issue={book.id} />}
        {latest.review.checking && <p role="status">{latest.review.phase || '正在验收'}</p>}
        {latest.status === 'waiting_input' &&
          <Link to={'/runs/' + id}>前往原会话处理{book.summary.stage === '待审批' ? '审批' : '提问'}</Link>}
        {canMessage && <Button icon={<MessageOutlined aria-hidden />}
          onClick={/* 仅提交用户选择的可见版本。 */ () => choose({ id: book.id, version: book.version,
            title: book.summary.title, project_id: book.project_id })}>{run.active ? '补充实时意见' : '给本单发要求'}</Button>}
        {changes && <div className="ib-change-summary">
          <strong>改动 {changes.length} 个文件</strong>
          {changes.slice(0, 8).map(/* 仅展示已冻结的相对路径。 */ file =>
            <code key={file.path}>{file.previous_path && file.previous_path + ' → '}{file.path}</code>)}
          {changes.length > 0 && <Link to={'/issues/' + book.id + '/review?run=' + id}>核对改动与验收依据</Link>}
        </div>}
        {run.result.final_answer && !run.active && <details>
          <summary>本轮说明</summary><p>{run.result.final_answer.slice(0, 1800)}</p>
          <Link to={'/runs/' + id}>查看全部消息</Link>
        </details>}
      </>}
    {chosen && <ActionComposer selected={[chosen]} initial="" close={/* 丢弃未确认内容。 */ () => choose(undefined)} />}
  </section>;
}
