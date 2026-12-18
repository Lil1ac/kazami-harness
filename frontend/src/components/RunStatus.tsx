import { reviewLabels, executionFailureLabel } from '../format';
import { checkKind, checkLabel, type CheckSource } from '../runOutput';
import type {
  CleanupStatus,
  ExecutionStatus,
  RunView,
  RunResult,
} from '../types';

const executionLabels: Record<ExecutionStatus, string> = {
  created: '待执行',
  running: '执行中',
  completed: '执行完成',
  failed: '执行失败',
  cancelled: '已取消',
  timed_out: '已超时',
  limit_exceeded: '预算耗尽',
  waiting_input: '等待你的决定',
};
const cleanupLabels: Record<CleanupStatus, string> = {
  not_needed: '无需清理',
  complete: '清理完成',
  incomplete: '清理不完整',
  unknown: '清理未确认',
};

/** 列表与完整运行共用相同状态规则，项目布尔值仅控制测试文案。 */
export interface RunStatusSnapshot extends CheckSource {
  active: boolean; // 服务是否实际持有任务。
  cancelling: boolean; // 是否等待取消收尾。
  interrupted: boolean; // 是否缺少可信终态。
  phase: string; // 最新真实执行阶段。
  result: Pick<RunResult, 'execution_status' | 'validation_status' | 'cleanup_status'> &
    Partial<Pick<RunResult, 'repair_attempts' | 'stop_reason'>>; // 列表可省略结束原因，完整快照用于说明修复次数与证书失败。
}

/** 根据真实终态生成概览，active/中断/清理异常优先，completed 本身不等于成功。 */
export function runSummary(run: RunStatusSnapshot): { label: string; color?: string } {
  const kind = checkKind(run); // 测试类型独立于工作树审阅。
  if (run.interrupted) return { label: '运行已中断', color: 'warning' };
  if (run.cancelling) return { label: '正在取消', color: 'processing' };
  if (run.active)
    return {
      label:
        run.phase === 'hook_execution'
          ? '执行 Hook'
          : run.phase === 'project_snapshot'
          ? '整理代码改动'
          : run.phase === 'verification'
            ? kind === 'regression' ? '项目回归中' : kind === 'project' ? '测试中' : '验收中'
            : run.result.execution_status === 'running' && run.result.repair_attempts
              ? `正在修复 ${run.result.repair_attempts}${typeof run.issue === 'object' && run.issue ? '/' + (run.issue.repair_limit ?? 2) : run.issue ? ' 次' : '/2'}`
              : '运行中',
      color: 'processing',
    };
  if (['unknown', 'incomplete'].includes(run.result.cleanup_status))
    return { label: '需检查清理', color: 'warning' };
  if (run.result.stop_reason === 'user_paused') return { label: '已暂停', color: 'warning' };
  if (run.phase === 'subagent_paused') return { label: '子 Agent 已暂停', color: 'warning' };
  if (run.phase === 'team_attention_required') return { label: '等待处理团队任务', color: 'warning' };
  const reason = executionFailureLabel(run.result.stop_reason);
  if (['failed', 'limit_exceeded'].includes(run.result.execution_status) && reason)
    return { label: reason, color: 'error' };
  if (run.phase === 'planning_complete') return { label: '规划已结束' };
  if (run.phase === 'plan_rejected') return { label: '已拒绝计划' };
  if (run.phase === 'user_question') return { label: '等待回答', color: 'warning' };
  if (run.phase === 'plan_approval') return { label: '等待批准', color: 'warning' };
  if (run.phase === 'action_approval') return { label: '等待动作审批', color: 'warning' };
  if (run.phase === 'permission_rejected') return { label: '已拒绝动作' };
  if (run.phase === 'permission_cancelled') return { label: '已取消动作' };
  if (run.result.execution_status === 'completed') {
    const status = run.result.validation_status;
    return {
      label: (status === 'unverified' ? '完成 · ' : '') +
        checkLabel(status, kind, run.result.stop_reason),
      color: status === 'passed' ? 'success' : status === 'unverified' ? undefined : 'error',
    };
  }
  return {
    label: executionLabels[run.result.execution_status],
    color: ['failed', 'timed_out', 'limit_exceeded'].includes(run.result.execution_status)
      ? 'error'
      : undefined,
  };
}

/** 展示概览标签；run 为服务端快照，不根据模型最终回答推断成功。 */
export function RunStatus({ run }: { run: RunStatusSnapshot }) {
  const status = runSummary(run);
  return (
    <span className="run-state-badge" data-tone={status.color || 'neutral'}>
      {status.label}
    </span>
  );
}

/** 分别展示执行、验收或测试、人工审阅和清理；项目审阅不会覆盖执行或测试事实。 */
export function StateBreakdown({ run }: { run: RunView }) {
  const kind = checkKind(run);
  return (
    <dl className={`state-breakdown${run.project ? ' project-state' : ''}`}>
      <div>
        <dt>执行</dt>
        <dd data-state={run.interrupted ? 'interrupted' : run.result.execution_status}>
          {run.interrupted ? '运行已中断' : executionLabels[run.result.execution_status]}
        </dd>
      </div>
      <div>
        <dt>{kind === 'regression' ? '回归' : kind === 'project' ? '测试' : '验收'}</dt>
        <dd data-state={run.result.validation_status}>{checkLabel(run.result.validation_status, kind, run.result.stop_reason)}</dd>
      </div>
      {run.project && (
        <div>
          <dt>审阅</dt>
          <dd>{reviewLabels[run.project.status]}</dd>
        </div>
      )}
      <div>
        <dt>清理</dt>
        <dd data-state={run.result.cleanup_status}>{cleanupLabels[run.result.cleanup_status]}</dd>
      </div>
    </dl>
  );
}
