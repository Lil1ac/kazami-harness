import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, Button } from 'antd';
import { AimOutlined, ArrowRightOutlined, CheckCircleOutlined, ClockCircleOutlined, CodeOutlined, OrderedListOutlined, UndoOutlined } from '@ant-design/icons';
import { Link } from 'react-router';
import { dispatchNextInput, errorMessage, getRuntime, jobAction, retractRuntimeInput } from '../api';
import type { RuntimeMessage } from '../runtimeTypes';
import { lastFailedCommand } from '../runOutput';
import type { OutputTarget } from '../runOutput';
import './RuntimePanel.css';

const messageLabels: Record<RuntimeMessage['status'], string> = {
  received: '已接收，待处理',
  delivered: '已投递，待确认',
  processed: '已处理',
  retracted: '已撤回',
  queued: '已排队',
  forwarded: '已转入后续执行',
}; // 接纳成功不能直接标记模型已遵循。

/** 按宿主回执展示一条输入。只允许撤回未被读取和派发的消息，长正文保留原有换行。 */
function RuntimeReceipt({ message, onRetract, retracting }: {
  message: RuntimeMessage; // 消息内容、投递时机和当前状态均来自同一份快照。
  onRetract?: (id: string) => void; // 只读轮次不传，只按原消息编号发起撤回。
  retracting?: string; // 当前在途的撤回编号，等待时锁定其他撤回按钮。
}) {
  const queued = message.delivery === 'next';
  const canRetract = onRetract && message.status === 'received' &&
    !message.job_id && !Object.keys(message.consumers).length;
  return (
    <article className="runtime-message" data-status={message.status} data-delivery={message.delivery}>
      <div className="runtime-message-heading">
        <strong>
          {queued ? <OrderedListOutlined aria-hidden /> : <AimOutlined aria-hidden />}
          {queued ? '下一轮' : '本轮插入'}
        </strong>
        <span className="receipt-state">
          {message.status === 'processed' ? <CheckCircleOutlined aria-hidden /> :
            message.status === 'received' && <ClockCircleOutlined aria-hidden />}
          {messageLabels[message.status]}
        </span>
        {canRetract && (
          <Button type="text" size="small" icon={<UndoOutlined aria-hidden />}
            loading={retracting === message.id} disabled={Boolean(retracting)}
            onClick={/* 接纳与读取可能并发，最终结果以宿主复核为准。 */ () => onRetract(message.id)}>
            撤回
          </Button>
        )}
        {message.job_id && message.status === 'queued' && (
          <Link to={`/jobs/${message.job_id}`}>查看作业 <ArrowRightOutlined aria-hidden /></Link>
        )}
      </div>
      <div className="runtime-message-body">{message.prompt}</div>
      {message.error && <p role="alert">{message.error}</p>}
    </article>
  );
}

/** 展示本轮输入回执与命令摘要；活动轮刷新，历史或归档禁止修改。 */
export function RuntimePanel({
  runId,
  active,
  completed = false,
  readOnly = false,
  onOpenOutput,
}: {
  runId: string; // 当前查看的运行编号。
  active: boolean; // 活动轮需要刷新快照；历史只读取。
  completed?: boolean; // 仅可信的正常完成段允许手动补投下一轮，未确认时默认关闭。
  readOnly?: boolean; // 归档及历史禁止命令停止和输入写入。
  onOpenOutput: (target: OutputTarget) => void; // 直接定位实际失败的命令或最近一次命令。
}) {
  const cache = useQueryClient();
  const query = useQuery({
    queryKey: ['runtime', runId],
    queryFn: /* 读取持久事实，不恢复旧任务。 */ () => getRuntime(runId),
    refetchInterval: active ? 1500 : false,
    retry: false,
  });
  const retract = useMutation({
    mutationFn: /* 只能撤回尚未投递的 id，冲突由宿主返回。 */ (id: string) =>
      retractRuntimeInput(runId, id),
    onSuccess: /* 重新读取回执，不在页面猜测撤回是否成功。 */ () => {
      void cache.invalidateQueries({ queryKey: ['runtime', runId] });
    },
  });
  const dispatch = useMutation({
    mutationFn: /* 必须用户明确操作才恢复未自动入队的请求。 */ () =>
      dispatchNextInput(runId, crypto.randomUUID()),
    onSuccess: /* 后台作业与当前会话一起更新。 */ () => {
      void cache.invalidateQueries({ queryKey: ['runtime', runId] });
      void cache.invalidateQueries({ queryKey: ['jobs'] });
      void cache.invalidateQueries({ queryKey: ['conversation'] });
    },
  });
  const data = query.data;
  const review = useMutation({
    mutationFn: /* 仅复核宿主返回的作业，不提交对话或重试命令。 */ (id: string) =>
      jobAction(id, 'resolve'),
    onSuccess: /* 重新读取发送条件、运行状态和资源占用。 */ async () => {
      await Promise.all(['runtime', 'conversation', 'conversations', 'run', 'job', 'jobs', 'options'].map(
        /* 列表和对应详情共用宿主复核结论。 */ (key) => cache.invalidateQueries({ queryKey: [key] }),
      ));
    },
  });
  const messages =
    data?.state?.messages.filter(
      /* 已撤回的要求不再占用会话阅读区域。 */ (item) => item.status !== 'retracted',
    ) || [];
  const canDispatch = completed && !active && !readOnly && messages.some(
    /* 接口按会话顺序派发，不能在某一条旁边暗示可以跳过较早的请求。 */ (item) =>
      item.delivery === 'next' && item.status === 'received',
  );
  const forwarded = messages.filter(/* 暂停后转入新轮的原文只保留一份展开入口。 */ (item) => item.status === 'forwarded');
  const commands = data?.commands || [];
  const failure = lastFailedCommand(commands);
  const command = failure ?? commands.at(-1);
  const diagnostic = failure?.result?.stderr?.trim().split(/\r?\n/).at(-1)?.slice(0, 320);
  if (!messages.length && !commands.length && data?.state?.status !== 'needs_review') return null;
  return (
    <section className="runtime-panel" aria-label="命令与运行中要求">
      {diagnostic && <code className="runtime-diagnostic">{diagnostic}</code>}
      {data?.state?.cleanup_reviewed_at && <span className="muted">已复核进程和工作区，原命令未重放。</span>}
      {data?.state?.status === 'needs_review' && (
        <Alert
          type="warning"
          title={data.cleanup_job_id
            ? '主进程已退出，子进程清理尚未确认。请核对相关进程和工作区，检查通过后可继续对话。'
            : '上次执行未留下安全停止记录；请先核对进程与工作区，旧命令不会自动重放。'}
          action={data.cleanup_job_id && !active && !readOnly && (
            <Button size="small" loading={review.isPending}
              onClick={/* 只检查该轮实际绑定的作业。 */ () => review.mutate(data.cleanup_job_id!)}>
              重新检查清理状态
            </Button>
          )}
        />
      )}
      {review.error && <Alert type="error" title={errorMessage(review.error)} />}
      {(retract.error || dispatch.error) && (
        <Alert type="error" title={errorMessage(retract.error || dispatch.error)} />
      )}
      {forwarded.length > 0 && (
        <details className="runtime-forwarded">
          <summary>{forwarded.length} 条要求已转入后续执行</summary>
          {forwarded.map(/* 保留旧轮原文核对，不能在这里撤回新轮消息。 */ (item) =>
            <RuntimeReceipt key={item.id} message={item} />)}
        </details>
      )}
      {messages.filter(/* 已转交的输入在独立只读区。 */ (item) => item.status !== 'forwarded').map(
        /* 每条输入使用宿主稳定身份，不与普通续轮消息合并。 */ (message) => (
          <RuntimeReceipt key={message.id} message={message}
            retracting={retract.isPending ? retract.variables : undefined}
            onRetract={readOnly || dispatch.isPending ? undefined : retract.mutate} />
        ),
      )}
      {canDispatch && (
        <Button className="runtime-dispatch" size="small" loading={dispatch.isPending} disabled={retract.isPending}
          onClick={/* 只派发会话中最早一条尚未入队的下一轮消息。 */ () => dispatch.mutate()}>
          发送下一轮
        </Button>
      )}
      {command && (
        <button
          type="button"
          className="runtime-output-link"
          data-failed={Boolean(failure)}
          onClick={
            /* 定位实际失败的命令，避免先打开同一轮的检查或成功命令。 */ () =>
              onOpenOutput(`command:${command.id}`)
          }
        >
          <CodeOutlined aria-hidden />{failure ? '查看命令错误' : '查看命令输出'}
          {commands.length > 1 && <span>{commands.length}</span>}
        </button>
      )}
    </section>
  );
}
