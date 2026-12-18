import { useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react';
import type { Ref } from 'react';
import { Alert, Button, Checkbox, Input, Select, Popover, Tooltip } from 'antd';
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  ReloadOutlined,
  UnorderedListOutlined,
  AuditOutlined,
  TeamOutlined,
  StopOutlined,
  ThunderboltOutlined,
  PauseOutlined,
  SettingOutlined,
  PlayCircleOutlined,
} from '@ant-design/icons';
import './ConversationComposer.css';
import { ModeSelect } from './ModeSelect';
import { phaseLabel, executionFailureLabel } from '../format';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { useConversationSend } from '../hooks/useConversationSend';
import { useProjectFileDraft } from '../hooks/useProjectFileDraft';
import { useRuntimeControl } from '../hooks/useRuntimeControl';
import { RuntimePanel } from './RuntimePanel';
import { useRunPlanning } from '../hooks/useRunPlanning';
import { MarkdownMessage } from './MarkdownMessage';
import { TurnActivity } from './TurnActivity';
import { runSummary } from './RunStatus';
import { hasService, type CompositionSnapshot } from '../composition';
import { SkillSelector } from './SkillSelector';
import { McpSelector } from './McpSelector';
import type { McpToolOption } from '../mcpTypes';
import { ConversationReview } from './ConversationReview';
import { DeliverySwitch } from './DeliverySwitch';
import { PermissionSelect } from './PermissionPanel';
import { MemoryPanel, SaveMemoryButton } from './MemoryPanel';
import { Link } from 'react-router';
import type { ConversationTurn, ConversationView, OptionsResponse, RunEvent, RunView, SkillOption } from '../types';
import { maxFollowupLength, pendingDecisionLabel, runDelivery } from '../conversation';
import { checkLabel, failureDraft, type CheckKind } from '../runOutput';
import type { FailureEvidence, OutputTarget } from '../runOutput';
import { modelChoices, modelChoiceValue, modelLabel } from '../modelSelection';
import { ExecutionContext } from './ExecutionContext';
import { ReviseIssue } from './IssueEditor';
import { ConversationSearch } from './ConversationSearch';
import { HistoricalFileReferences, ProjectReferences } from './ProjectReferences';

/** 详情把失败证据交给同一会话的编辑器；成功返回可聚焦的输入，失败返回说明。 */
export interface ConversationComposerHandle {
  appendFailure: (evidence: FailureEvidence) => HTMLTextAreaElement | string; // 只更新草稿，必须属于可续轮的最新运行。
}

/** 对话工作区输入；run始终为最新轮，查看旧轮通过onInspect单独选择右侧记录。 */
interface ConversationPanelProps {
  issueCommands?: Record<string, string>; // 最新轮所属项目的可选检查，修订时按登记名称提交。
  ref?: Ref<ConversationComposerHandle>; // 详情可把失败记录追加到现有输入。
  mcpTools?: McpToolOption[]; // 仅供下一轮选择，不覆盖当轮历史。
  composition?: CompositionSnapshot; // 当前宿主快照，控制下一轮可选择的能力。
  modelProviders?: OptionsResponse['model_providers']; // 当前可用的连接目录，用于下一条普通消息。
  run?: RunView; // 最新快照暂缺时保留消息与编辑，确认旧请求之外禁止新提交。
  conversation: ConversationView; // 当前会话的有序消息与继续条件。
  events: RunEvent[]; // 最新轮共享订阅，不为每条消息创建SSE。
  skills?: SkillOption[]; // 当前宿主目录仅用于下一条的选择，不改写旧轮证据。
  onInspect: (runId: string, tab?: string, output?: OutputTarget) => void; // 查看某轮详情或指定输出，不更改追加父轮。
  decisionOpen?: boolean; // 当前会话的 URL 是否指向实际待处理决定。
  onShowDecision?: (trigger: HTMLElement) => void; // 从消息摘要进入审批，记住触发位置。
  onCloseDecision?: () => void; // 关闭审批并清理路由选择。
  onDecisionClosed?: () => void; // 抽屉退出后恢复键盘焦点。
  searchId?: string; // 有值时显示与顶栏按钮关联的查找栏。
  onCloseSearch?: () => void; // 关闭后交还顶栏焦点。
  onConfirmed: (run: RunView) => void; // 服务确认新运行后原地更新会话与路由。
  onStop?: () => void; // 用户点击停止后由宿主取消当前运行；缺省不提供停止入口。
  stopping?: boolean; // 宿主正在清理或取消请求尚未返回。
}

/** 根据单轮结果生成文本；kind 为创建会话时的来源，缺失时仅使用中性的检查术语。 */
function turnStatus(
  status: string | null,
  validation: ConversationTurn['validation_status'],
  interrupted = false,
  reason?: string | null,
  kind?: CheckKind | null,
): string {
  const failure = executionFailureLabel(reason);
  if (!interrupted && (status === 'failed' || status === 'limit_exceeded') && failure)
    return failure;
  if (!interrupted && reason === 'planning_complete') return '规划已结束';
  if (!interrupted && reason === 'plan_rejected') return '已拒绝计划';
  if (!interrupted && reason === 'user_paused') return '已暂停';
  if (!interrupted && status === 'waiting_input') return '当轮等待确认';
  const labels: Record<string, string> = {
    created: '已创建',
    running: '执行中',
    completed: '执行完成',
    failed: '执行失败',
    cancelled: '已取消',
    timed_out: '已超时',
    limit_exceeded: '达到运行限制',
  };
  return `${interrupted ? '运行已中断' : status ? labels[status] || status : '记录待确认'}${validation ? ` · ${checkLabel(validation, kind, reason)}` : ''}`;
}

/** 展示一轮用户要求对应的执行、回答和详情；历史轮只读取原记录。 */
function TurnMessage({
  turn,
  run,
  sourceKind,
  latestId,
  events,
  onInspect,
  readOnly,
  memoryEnabled,
  onRevealActivity,
}: {
  turn: ConversationTurn; // 本轮唯一已接纳运行及独立结果。
  run?: RunView; // 最新运行快照，缺省时不伪造活动状态。
  sourceKind?: RunView['source_kind']; // 会话创建时固定的来源，可缺省，与整理归属无关。
  latestId: string; // 唯一实时订阅对应的运行。
  events: RunEvent[]; // 最新运行共享的真实事件。
  onInspect: ConversationPanelProps['onInspect']; // 只改变检查器选择。
  readOnly: boolean; // 归档会话仍展示旧消息，但不提供会话写入入口。
  memoryEnabled: boolean; // 当前宿主有记忆能力才可保存回答。
  onRevealActivity: () => void; // 用户展开过程时暂停自动滚动。
}) {
  const selected = turn.run_id === run?.run_id;
  const awaitingDecision = selected && Boolean(pendingDecisionLabel(run)); // 待决定的具体内容紧接在执行过程后展示。
  const answer = selected && run?.active ? null : turn.final_answer; // 宿主检查和自动修复结束前，文字仍属于过程。
  const interrupted = turn.interrupted ?? (selected && Boolean(run?.interrupted));
  const delivery = selected && run ? runDelivery(run) : turn.delivery;
  const execution = selected && run ? run.result.execution_status : turn.execution_status;
  const validation = selected && run ? run.result.validation_status : turn.validation_status;
  const reason = selected && run ? run.result.stop_reason : turn.stop_reason;
  return (
    <div className="assistant-message">
      <div className="assistant-content">
        <div className="assistant-heading">
          <strong><ThunderboltOutlined aria-hidden="true" /> Agent</strong>
          <span>第 {turn.turn_index} 轮</span>
          <button
            type="button"
            className="text-button turn-inspect"
            onClick={/* 每轮详情始终指向本轮独立记录。 */ () => onInspect(turn.run_id, 'result')}
            aria-label={'查看第 ' + turn.turn_index + ' 轮详情'}
          >
            本轮详情
          </button>
        </div>
        <TurnActivity
          runId={turn.run_id}
          liveEvents={turn.run_id === latestId ? events : undefined}
          active={Boolean(selected && run?.active)}
          phase={phaseLabel(run?.phase || 'created')}
          finalAnswer={answer}
          onReveal={onRevealActivity}
          onOpenOutput={
            /* 工具调用只定位本轮日志，不会重放命令。 */ (callId) =>
              onInspect(turn.run_id, 'output', `call:${callId}`)
          }
          onInspect={
            /* 查看本轮轨迹，不改变下一条消息的发送目标。 */ () =>
              onInspect(turn.run_id, 'diagnostics')
          }
        />
        {awaitingDecision && run?.result.planning.pending?.kind === 'question' ? null : answer ? (
          <div data-find-part="answer">
            <MarkdownMessage text={answer} />
          </div>
        ) : awaitingDecision || (selected && run?.active) ? null : (
          <p className="message-waiting">
            {turn.execution_status
              ? turnStatus(turn.execution_status, null, interrupted, turn.stop_reason) +
                '，本次执行没有最终回答。'
              : '运行记录待确认，请查看本次详情。'}
          </p>
        )}
        <div className="message-actions">
          {!awaitingDecision && (!selected || !run?.active) && (
            <div className="turn-delivery" role="group" aria-label="本轮交付">
              <span>{selected && run
                ? runSummary(run).label
                : turnStatus(execution, validation, interrupted, reason, run?.issue ? 'regression' : sourceKind)}</span>
              {(delivery && (delivery.changed_files ?? 0) > 0) || (selected && run?.project) ? (
                <button
                  type="button"
                  onClick={
                    /* 文件数来自本轮快照，点击只读取该轮差异。 */ () =>
                      onInspect(turn.run_id, 'files')
                  }
                >
                  {delivery?.changed_files == null
                    ? '查看工作树'
                    : '代码改动 · ' + delivery.changed_files + ' 个文件'}
                </button>
              ) : (
                delivery?.changed_files === 0 &&
                execution === 'completed' && <span>变更文件 0</span>
              )}
              {delivery?.has_verification && (
                <button
                  type="button"
                  onClick={
                    /* 最新检查定位仍使用该轮自己的固定记录。 */ () =>
                      onInspect(turn.run_id, 'output', 'check:latest')
                  }
                >
                  {validation === 'failed' || validation === 'error'
                    ? '查看错误'
                    : '查看检查输出'}
                </button>
              )}
              {delivery && delivery.artifacts > 0 && (
                <button
                  type="button"
                  onClick={
                    /* 产物来自固定记录，不重新读取项目目录。 */ () =>
                      onInspect(turn.run_id, 'artifacts')
                  }
                >
                  产物 {delivery.artifacts}
                </button>
              )}
            </div>
          )}
          {answer && !awaitingDecision && memoryEnabled && !readOnly && <SaveMemoryButton runId={turn.run_id} text={answer} />}
        </div>
        <RuntimePanel
          runId={turn.run_id}
          active={Boolean(selected && run?.active)}
          completed={execution === 'completed' && !interrupted && !awaitingDecision}
          readOnly={readOnly || !selected}
          onOpenOutput={
            /* 从会话摘要直达该轮实际命令。 */ (target) => onInspect(turn.run_id, 'output', target)
          }
        />
      </div>
    </div>
  );
}

/** 持续展示同一session的消息和底部输入栏；只在用户位于底部时跟随真实新内容。 */
export function ConversationPanel({
  ref,
  run,
  conversation,
  events,
  onInspect,
  decisionOpen = false,
  onShowDecision,
  onCloseDecision,
  onDecisionClosed,
  searchId,
  onCloseSearch,
  onConfirmed,
  onStop,
  stopping = false,
  skills = [],
  mcpTools = [],
  modelProviders = {},
  issueCommands = {},
  composition = run?.composition,
}: ConversationPanelProps) {
  const referenceTarget =
    run && run.run_id === conversation.latest_run_id ? { run_id: run.run_id } : undefined;
  const references = useProjectFileDraft(
    'harness-chat:' + conversation.session_id,
    referenceTarget,
  );
  const worker = useWorkerNode();
  const viewer = worker?.role === 'viewer';
  const send = useConversationSend(
    conversation.session_id,
    run,
    conversation,
    /* 只有收到真实的新轮确认才移除已提交引用。 */ (view) => {
      references.change([]);
      onConfirmed(view);
    },
    references.items,
    modelProviders,
  );
  const nextModels = modelChoices(modelProviders).map(/* 目录可保留缺少凭据的连接，提交前只允许切至可用端点。 */ (choice) => {
    const service = modelProviders[choice.selection.provider];
    return { ...choice, disabled: service.auth === 'bearer' && !service.key_configured };
  });
  const runtime = useRuntimeControl(run?.run_id, Boolean(run?.active));
  const { tasks, planning } = useRunPlanning(run);
  const decisionLabel = pendingDecisionLabel(run);
  const modelLocked = Boolean(!run || run.active || run.interrupted || run.result.stop_reason === 'user_paused'
    || decisionLabel || send.pending || send.permissionBlocked || !conversation.can_continue);
  const decisionVisible = decisionOpen && Boolean(decisionLabel);
  const pendingAction = run?.result.permissions.pending;
  const reviewing = Boolean((send.permissionBlocked || planning?.pending) && !run?.active);
  const runtimeInput = Boolean(run?.active || runtime.pending);
  const delivery = runtime.pending?.delivery ?? runtime.delivery; // 重试时界面和原始投递意图保持一致。
  const paused = run?.result.stop_reason === 'user_paused';
  const compact = reviewing || paused;
  const pendingReview = Boolean(send.pending?.body.decision || send.pending?.body.action_decision);
  const reviewFeedback = Boolean(decisionLabel && (pendingReview || decisionVisible || (reviewing && send.error)));
  const separateRetry = send.confirming && !reviewFeedback && (compact || pendingReview); // 不允许普通回车确认授权。
  const canSubmit = runtimeInput
    ? conversation.management.state === 'active' && !runtime.sending &&
      (Boolean(runtime.pending) || (!stopping && !runtime.pausing && !references.items.length &&
        Boolean(send.text.trim()) && send.text.length <= 16000 && runtime.query.data?.state?.status === 'running'))
    : send.canSend && !compact && !pendingReview;
  const executionMode = run?.execution_mode ?? conversation.source?.execution_mode;
  const executionProject = conversation.source?.label || run?.project?.project_label || '执行目录';
  const viewport = useRef<HTMLDivElement>(null); // 唯一消息纵向滚动区域。
  const content = useRef<HTMLDivElement>(null); // 仅在跟随时用尺寸变化补偿流式内容或字体加载。
  const composerForm = useRef<HTMLFormElement>(null); // 返回输入元素给详情的焦点恢复逻辑。
  const atBottom = useRef(true); // 用户上翻后关闭跟随，不打断历史阅读。
  const composing = useRef(false); // 中文输入法选字期间不能把Enter当发送。
  const [showJump, setShowJump] = useState(false); // 上翻后提供明确回到底部操作。

  useImperativeHandle(
    ref,
    /* 写入同一份持久化草稿，沿用发送、权限与文件引用的原状态。 */ () => ({
      /** 核对 evidence 对应的运行仍可续轮，返回输入节点或可展示的失败原因。 */
      appendFailure(evidence) {
        if (
          !run ||
          viewer || evidence.runId !== run.run_id ||
          run.run_id !== conversation.latest_run_id ||
          !conversation.can_continue ||
          conversation.management.state !== 'active' ||
          run.active ||
          run.result.stop_reason === 'user_paused' ||
          decisionLabel ||
          send.pending ||
          send.queuedJob ||
          runtime.pending ||
          send.permissionBlocked
        ) return '当前会话暂时无法继续，请先处理待确认事项。';
        const input = composerForm.current?.querySelector('textarea');
        if (!input) return '未找到会话输入框。';
        const draft = failureDraft(send.text, evidence);
        if (draft.length > maxFollowupLength) return '草稿空间不足，请缩短草稿后再添加错误记录。';
        send.setText(draft);
        return input;
      },
    }),
  );

  /** 将消息区域移到最新位置；只改变浏览器滚动，不重新读取或执行任务。 */
  function jumpToLatest(): void {
    if (viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight;
    atBottom.current = true;
    setShowJump(false);
  }

  /** 用户主动展开历史内容时停在触发位置；再次跟随由滚动到底或按钮触发。 */
  const pauseFollowing = useCallback(
    /* 由过程展开和查找共同使用，不因消息刷新重新定位。 */ () => {
      atBottom.current = false;
      setShowJump(true);
    },
    [],
  );
  useLayoutEffect(
    /* 新消息、过程或发送状态改变时仅跟随底部读者。 */ () => {
      if (atBottom.current) jumpToLatest();
    },
    [conversation.turns, events, send.pending, run?.phase],
  );
  useEffect(
    /* 真实内容尺寸改变后保持底部跟随，卸载释放观察器。 */ () => {
      if (!content.current) return;
      const observer = new ResizeObserver(
        /* 上翻查看历史时不强行滚动。 */ () => {
          if (atBottom.current) jumpToLatest();
        },
      );
      observer.observe(content.current);
      return /* 会话卸载只释放尺寸订阅。 */ () => observer.disconnect();
    },
    [],
  );

  /** 原生表单提交与Enter共用同一防重入口；不会发送空白要求。 */
  function submit(event: React.FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    sendMessage();
  }

  /** 将当前草稿按活动状态投递；运行中输入固定意图，成功确认后才清除对应正文。 */
  function sendMessage(): void {
    if (!canSubmit) return; // 键盘与按钮遵循同样的暂停、审批和长度限制。
    if (runtimeInput) {
      const original = runtime.pending?.prompt ?? send.text.trim();
      void runtime.send(original).then(
        /* 不清空等待期间新写入的另一份草稿。 */ (confirmed) => {
          if (confirmed) send.setText(/* 重试原请求时不能删除新草稿。 */ (previous) =>
            previous.trim() === original ? '' : previous);
        },
      );
    } else send.send();
  }
  const pendingVisible =
    send.pending &&
    !send.pending.body.decision && !send.pending.body.action_decision &&
    !conversation.turns.some(
      /* 未收到POST确认但GET已发现相同后续要求时，避免重复显示同一用户正文。 */ (turn) =>
        turn.parent_run_id === send.pending?.parentId && turn.prompt === send.pending?.body.prompt,
    );
  const taskItems =
    tasks.data?.items.filter(/* 分组不重复计入完成进度。 */ (item) => !item.is_group) || [];
  const completedTasks = taskItems.filter(
    /* 待复核项不展示为完成。 */ (item) => item.status === 'completed' && !item.blocked_reason,
  ).length;
  const currentTask = taskItems.find(
    /* 优先展示当前执行项。 */ (item) => item.status === 'in_progress',
  );
  return (
    <section className="conversation-surface" aria-label="连续对话">
      {searchId && onCloseSearch && (
        <ConversationSearch
          id={searchId}
          turns={conversation.turns}
          hiddenAnswerRunId={
            run?.active || run?.result.planning.pending?.kind === 'question'
              ? run?.run_id
              : undefined
          }
          viewport={viewport}
          onReveal={pauseFollowing}
          onClose={onCloseSearch}
        />
      )}
      {run &&
      (run.issue ||
        taskItems.length > 0 ||
        planning?.plans.length ||
        run.result.subagents?.length ||
        run.result.team) ? (
        <div className="conversation-context-bar" aria-label="当前工作">
          {run.issue && (
            <button type="button" onClick={/* 直达最新候选的逐项证据和审阅决定。 */ () => onInspect(run.run_id, 'files')}>
              <AuditOutlined />{run.issue.verification_mode === 'standard' ? '修复报告' : '工单验收'} <small>第 {run.issue.revision} 版</small>
            </button>
          )}
          {!viewer && run.issue && run.project && send.canEditIssue && conversation.management.state === 'active' && (
            <ReviseIssue key={run.run_id} value={send.issue ?? run.issue} projectId={run.project.project_id}
              commands={issueCommands} disabled={Boolean(runtime.pending)}
              onChange={/* 保留已有消息，空草稿补充可编辑的返修要求。 */ (draft) => {
                send.reviseIssue(draft);
                if (!send.text.trim()) send.setText('按修订后的工单继续修复，逐项核对验收条件。');
              }} />
          )}
          {taskItems.length > 0 && (
            <button
              type="button"
              onClick={/* 打开任务，不改变消息和执行目标。 */ () => onInspect(run.run_id, 'tasks')}
            >
              <UnorderedListOutlined />
              <span>任务</span>
              <small>
                {completedTasks}/{taskItems.length}
              </small>
            </button>
          )}
          {Boolean(planning?.plans.length) && (
            <button
              type="button"
              onClick={/* 查看当前计划全文。 */ () => onInspect(run.run_id, 'plan')}
            >
              <AuditOutlined />
              <span>计划</span>
            </button>
          )}
          {Boolean(run.result.team || run.result.subagents?.length) && (
            <button
              type="button"
              onClick={/* 查看本轮子执行列表。 */ () => onInspect(run.run_id, 'agents')}
            >
              <TeamOutlined />
              <span>{run.result.team ? '团队' : 'Agent'}</span>
              <small>
                {run.result.team ? run.result.team.members.length : run.result.subagents!.length}
              </small>
            </button>
          )}
          {currentTask && (
            <span className="context-current-task" title={currentTask.subject}>
              {currentTask.subject}
            </span>
          )}
        </div>
      ) : null}
      <div
        className="conversation-scroll"
        ref={viewport}
        role="log"
        aria-label="会话消息"
        aria-live="polite"
        aria-relevant="additions text"
        tabIndex={0}
        onScroll={
          /* 距底部64px以外视为主动阅读历史，停止后续自动跟随。 */ () => {
            const node = viewport.current;
            if (!node) return;
            atBottom.current = node.scrollHeight - node.scrollTop - node.clientHeight < 64;
            setShowJump(!atBottom.current);
          }
        }
      >
        <div className="conversation-content" ref={content}>
          {conversation.turns.map(
            /* 每条用户消息与本轮执行一一对应，稳定保留历史阅读位置。 */ (turn) => (
              <article key={turn.run_id} className="chat-turn" data-run-id={turn.run_id}>
                {turn.recovery_source_id ? (
                  <div className="composer-notice">已接续中断的运行</div>
                ) : <div className="user-message" aria-label="你的消息">
                  <div className="user-message-body" data-find-part="prompt">
                    {turn.prompt}
                  </div>
                  {Boolean(turn.file_references?.length) && (
                    <HistoricalFileReferences runId={turn.run_id} items={turn.file_references!} />
                  )}
                </div>}
                <TurnMessage
                  turn={turn}
                  memoryEnabled={hasService(composition, 'memory.factory')}
                  run={run}
                  sourceKind={conversation.source?.kind}
                  latestId={conversation.latest_run_id}
                  events={events}
                  onInspect={onInspect}
                  readOnly={viewer || conversation.management.state !== 'active'}
                  onRevealActivity={pauseFollowing}
                />
              </article>
            ),
          )}
          {pendingVisible && (
            <div className="user-message pending-message">
              <span className="message-author">你 · {send.sending ? '发送中' : '发送待确认'}</span>
              <div className="user-message-body">{send.pending!.body.prompt}</div>
            </div>
          )}
          {hasService(composition, 'memory.factory') && run?.context?.memory?.proposals?.length ? (
            <MemoryPanel runId={run.run_id} readOnly={viewer || conversation.management.state !== 'active'} />
          ) : null}
          {decisionLabel && run && planning && (
            <ConversationReview
              key={pendingAction?.id ?? planning.pending?.id}
              run={run}
              planning={planning}
              title={decisionLabel}
              open={decisionVisible}
              onExpand={onShowDecision}
              onClose={onCloseDecision}
              onClosed={onDecisionClosed}
              disabled={viewer || !send.canDecide || conversation.management.state !== 'active'}
              onAction={send.decideAction}
              onDecision={send.decide}
              feedback={
                reviewFeedback &&
                (send.error || send.confirming || send.queuedJob || send.sending) ? (
                  <div className="decision-feedback" role="status">
                    {send.error && <Alert type="error" showIcon title={send.error} />}
                    {send.confirming ? (
                      <Button onClick={send.send} disabled={!send.canSend}>重试确认</Button>
                    ) : send.queuedJob ? (
                      <Link to={'/jobs/' + send.queuedJob.id}>决定已接纳 · 查看排队详情</Link>
                    ) : send.sending && '正在提交决定…'}
                  </div>
                ) : null
              }
            />
          )}
        </div>
      </div>
      {viewer ? <p className="composer-notice">只读连接 · {worker.id}</p> : <div className="conversation-composer">
        {showJump && (
          <Button className="jump-latest" icon={<ArrowDownOutlined />} onClick={jumpToLatest}>
            回到最新
          </Button>
        )}
        <div className="composer-inner">
          {send.issue && !send.pending && (
            <p className="composer-notice" role="status">
              已附工单修订 · {send.issue.criteria.length} 条验收条件
              <Button size="small" type="link" onClick={/* 只移除工单变更，保留用户文字。 */ () => send.reviseIssue(null)}>撤下</Button>
            </p>
          )}
          {send.queuedJob && !reviewFeedback && (
            <p role="status">
              请求已接纳 · <Link to={'/jobs/' + send.queuedJob.id}>查看排队详情</Link>
            </p>
          )}
          {runtime.error && <Alert type="error" title={runtime.error} />}
          {runtime.pending && !runtime.sending && (
            <p role="status">运行中输入尚未确认，重试会核对原内容。</p>
          )}
          {send.error && !reviewFeedback && (
            <Alert
              type="error"
              showIcon
              title={send.confirming ? '发送结果尚未确认' : '发送未完成'}
              description={send.error}
            />
          )}
          {separateRetry && <Button onClick={send.send} disabled={!send.canSend}>重试确认</Button>}
          {send.confirming && !send.error && !reviewFeedback && (
            <p className="composer-notice" role="status">
              上一条发送尚未确认。点击“重试确认”核对原请求，草稿不会自动发送。
            </p>
          )}
          {conversation.blocked_reason &&
            conversation.blocked_code !== 'run_busy' &&
            !send.confirming && (
              <p className="composer-notice" role="status">
                {conversation.blocked_reason}
              </p>
            )}
          {conversation.continuation_notice && !conversation.blocked_reason && !send.confirming && (
            <p className="composer-notice" role="status">
              {conversation.continuation_notice}
            </p>
          )}
          {(run?.active || run?.result.stop_reason === 'user_paused') && (
            <div className="composer-run-state" aria-label="运行控制">
              <span className="composer-run-label" role="status">
                <span className={run.active ? 'run-indicator is-active' : 'run-indicator'} />
                {stopping
                  ? '正在停止…'
                  : run.active
                    ? runtime.query.data?.state?.status === 'pausing'
                      ? '正在安全暂停…'
                      : phaseLabel(run.phase || 'running')
                    : '已暂停'}
              </span>
              <div className="composer-run-actions">
                {run.active ? (
                  <>
                    {conversation.management.state === 'active' && (
                      <Button
                        type="text"
                        size="small"
                        aria-label="暂停"
                        icon={<PauseOutlined />}
                        loading={runtime.pausing}
                        disabled={stopping || runtime.query.data?.state?.status !== 'running'}
                        onClick={/* 暂停意图提交后，等待宿主确认安全收尾。 */ () => runtime.pause()}
                      >
                        暂停
                      </Button>
                    )}
                    {onStop && (
                      <Tooltip title="立即停止当前执行">
                        <Button
                          type="text"
                          size="small"
                          aria-label="停止当前执行"
                          icon={<StopOutlined />}
                          loading={stopping}
                          disabled={stopping}
                          onClick={onStop}
                        />
                      </Tooltip>
                    )}
                  </>
                ) : (
                  <Tooltip title="沿用原授权和剩余预算">
                    <Button
                      type="text"
                      size="small"
                      aria-label="恢复执行"
                      icon={<PlayCircleOutlined />}
                      onClick={send.resume}
                      disabled={
                        conversation.management.state !== 'active' ||
                        !conversation.can_continue ||
                        send.sending ||
                        !!send.pending
                      }
                    >
                      继续
                    </Button>
                  </Tooltip>
                )}
              </div>
            </div>
          )}
          <form className="message-composer" data-compact={compact} ref={composerForm} onSubmit={submit}>
            {run && executionMode && !compact && (
              <ExecutionContext
                project={executionProject}
                path={run.workspace}
                mode={executionMode}
                model={modelLabel(
                  run.config,
                  run.result.response_model,
                  run.config.provider
                    ? run.config.custom_providers?.[run.config.provider]?.name
                    : undefined,
                )}
                details={
                  run.project && (
                    <p>
                      提交基线 <code>{run.project.base_commit}</code>
                    </p>
                  )
                }
              />
            )}
            <Input.TextArea
              aria-label="输入消息"
              placeholder={reviewing ? '可先写下后续要求，处理上方请求后发送…'
                : paused ? '可先写下后续要求，继续执行后发送…'
                : run?.active ? delivery === 'steer' ? '补充当前任务的要求…' : '当前任务结束后要做什么？'
                : '描述接下来要做的事…'}
              value={send.text}
              maxLength={maxFollowupLength}
              autoSize={{ minRows: compact ? 1 : 2, maxRows: compact ? 3 : 6 }}
              onChange={
                /* 执行期间也能预写下一条，切换检查轮次不会清空。 */ (event) =>
                  send.setText(event.target.value)
              }
              onCompositionStart={
                /* 输入法开始组词，暂时禁用Enter发送。 */ () => {
                  composing.current = true;
                }
              }
              onCompositionEnd={
                /* 组词结束后恢复正常快捷键。 */ () => {
                  composing.current = false;
                }
              }
              onKeyDown={
                /* Enter发送，Shift+Enter换行；兼容输入法的isComposing与229键码。 */ (event) => {
                  if (
                    event.key === 'Enter' &&
                    !event.shiftKey && (!compact || runtime.pending) &&
                    !composing.current &&
                    !event.nativeEvent.isComposing &&
                    event.keyCode !== 229
                  ) {
                    event.preventDefault();
                    sendMessage();
                  }
                }
              }
            />
            <div className="composer-toolbar" hidden={(compact || separateRetry) && !runtime.pending}>
              {conversation.management.state === 'active' && !compact &&
                (!run?.active || references.items.length > 0) && (
                  <ProjectReferences
                    target={run?.active || !conversation.can_continue || decisionLabel ? undefined : referenceTarget}
                    scope={references.scope}
                    items={send.pending?.body.file_references ?? references.items}
                    onChange={references.change}
                    disabled={Boolean(send.pending)}
                  />
                )}
              {run?.active && references.items.length > 0 && (
                <p className="composer-notice">当前运行结束后可发送已选文件。</p>
              )}
              {!run?.active && (
                <ModeSelect label="下一轮工作模式" value={send.mode} onChange={send.setMode} />
              )}
              <PermissionSelect
                value={run?.active
                  ? run.config.permission_mode
                  : send.pending?.body.config?.permission_mode || send.permissionMode}
                onChange={send.setPermissionMode}
                disabled={send.permissionBlocked || Boolean(run?.active) || paused}
              />
              {run && !run.active && nextModels.length > 0 && (
                <Select
                  aria-label="下一轮模型"
                  className="start-model-select"
                  size="small"
                  variant="borderless"
                  popupMatchSelectWidth={false}
                  virtual={false}
                  showSearch={{ optionFilterProp: 'label' }}
                  options={nextModels}
                  value={modelChoiceValue(send.nextModel)}
                  labelRender={/* 收起时显示模型 ID，列表中保留服务商名称。 */ () => send.nextModel?.requested_model}
                  disabled={modelLocked}
                  onChange={/* 显式选中的模型只影响随后发送的普通消息。 */ (value) => {
                    const choice = nextModels.find((item) => item.value === value);
                    if (choice) send.setNextModel(choice.selection);
                  }}
                />
              )}
              {run && (
                <Popover
                  trigger="click"
                  placement="topLeft"
                  title="下一轮设置"
                  content={
                    <div className="composer-settings">
                      {' '}
                      {hasService(composition, 'agent.delegation') && nextModels.length > 0 && (['explore', 'review'] as const).map(/* 清除角色选择将跟随这一轮的主模型。 */ (role) => (
                        <label key={role}>{role === 'explore' ? '探索模型' : '评审模型'}
                          <Select
                            aria-label={role === 'explore' ? '下一轮探索模型' : '下一轮评审模型'}
                            allowClear virtual={false} showSearch={{ optionFilterProp: 'label' }}
                            placeholder="继承本轮主模型" value={modelChoiceValue(send.nextRoles[role])}
                            disabled={modelLocked} options={nextModels}
                            onChange={/* 未选中任何模型时清除该角色的独立配置。 */ (value) => send.setRoleModel(role, nextModels.find((choice) => choice.value === value)?.selection)}
                          />
                        </label>
                      ))}
                      {!worker && hasService(composition, 'mcp.factory') && <McpSelector
                        options={mcpTools}
                        selected={send.mcpTools}
                        onChange={send.setMcpTools}
                        disabled={Boolean(send.pending)}
                      />}
                      {!worker && hasService(composition, 'skills.library') && <SkillSelector
                        label="下一轮技能"
                        options={skills}
                        selected={send.skills}
                        onChange={send.setSkills}
                        automatic={send.skillAuto}
                        onAutomaticChange={send.setSkillAuto}
                        disabled={!run}
                      />}
                      {hasService(composition, 'memory.factory') && <>
                      <Checkbox
                        checked={send.memory.use}
                        onChange={
                          /* 下一轮读取选择不改变当前快照。 */ (event) =>
                            send.setMemory({ ...send.memory, use: event.target.checked })
                        }
                      >
                        使用项目记忆
                      </Checkbox>
                      <Checkbox
                        checked={send.memory.capture}
                        onChange={
                          /* 候选仍需人工确认。 */ (event) =>
                            send.setMemory({ ...send.memory, capture: event.target.checked })
                        }
                      >
                        允许提出记忆候选
                      </Checkbox>
                      </>}
                      {run?.verification_kind === 'project_tests' && (
                        <Checkbox
                          checked={send.autoRepair}
                          onChange={
                            /* 下一条要求沿用自己的预算；重试使用原请求冻结值。 */ (event) =>
                              send.setAutoRepair(event.target.checked)
                          }
                        >
                          测试失败自动修复（最多2次）
                        </Checkbox>
                      )}
                      {send.confirming && (
                        <p className="muted">
                          重试确认仍使用原请求的技能选择；这里的修改用于下一条新消息。
                        </p>
                      )}
                    </div>
                  }
                >
                  <Tooltip title="技能、工具与下一轮设置">
                    <Button
                      type="text"
                      className="composer-settings-trigger"
                      aria-label="下一轮设置"
                      icon={<SettingOutlined />}
                    >
                      {send.skills.length > 0 ? `技能 ${send.skills.length}` : null}
                    </Button>
                  </Tooltip>
                </Popover>
              )}
              <div className="composer-send-area">
                {runtimeInput && (
                  <DeliverySwitch
                    value={delivery}
                    onChange={runtime.setDelivery}
                    disabled={Boolean(runtime.pending)}
                  />
                )}
                <Button
                  type="primary"
                  htmlType="submit"
                  className="send-message"
                  aria-label={runtime.pending || send.confirming ? '重试确认' : '发送消息'}
                  disabled={!canSubmit}
                  loading={runtime.sending || send.sending}
                  icon={
                    runtime.pending || send.confirming ? <ReloadOutlined /> : <ArrowUpOutlined />
                  }
                >
                  {runtime.pending || send.confirming
                    ? '重试确认'
                    : run?.active
                      ? delivery === 'next'
                        ? '排队'
                        : '插入'
                      : '发送'}
                </Button>
              </div>
            </div>
          </form>
        </div>
      </div>}
    </section>
  );
}
