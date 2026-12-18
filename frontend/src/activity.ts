import type { BudgetHandoffTrigger, PublicSelfTestStatus, RunEvent } from './types';
import { executionFailureLabel } from './format';

export const publicSelfTestStatusLabels: Record<PublicSelfTestStatus, string> = {
  passed: '通过', failed: '断言失败', error: '执行异常', not_run: '未运行',
  timed_out: '超时', skipped: '跳过', no_tests: '未收集到用例', all_skipped: '用例全部跳过', cancelled: '已取消',
}; // 公开自测的回执状态，独立于 Run 与官方评分。

export const budgetHandoffTriggerLabels: Record<BudgetHandoffTrigger, string> = {
  last_model_turn: '仅余最后一轮', input_rejected: '普通输入达到上限',
}; // 取实际触发条件，便于区分两种收尾路径。

const publicSelfTestReasonLabels: Record<string, string> = {
  candidate_changed: '候选已变化', candidate_archive_invalid: '候选归档无效',
  self_test_environment: '自测环境异常', self_test_candidate_import: '未加载当前候选源码',
  self_test_assertion_failed: '测试断言失败', self_test_no_tests: '未收集到用例',
  self_test_all_skipped: '用例全部跳过', self_test_timeout: '自测超时', self_test_output_limit: '自测输出超出上限',
  permission_denied: '命令未获许可', approval_pending: '等待审批', no_verified_write: '没有已核验写入',
  cleanup_unconfirmed: '清理待确认', runtime_interrupted: '运行已中断', model_budget_exhausted: '模型轮次不足',
  tool_budget_exhausted: '工具次数不足', time_budget_exhausted: '剩余时间不足',
  self_test_not_passed: '公开自测未通过', self_test_not_current: '自测结果不对应当前候选',
}; // 固定原因使用与评测页一致的用户文案。

/** 返回自测或预算收尾 reason 的可读原因，未记录时返回空串。 */
export function publicSelfTestReason(reason: unknown): string {
  return typeof reason === 'string' ? publicSelfTestReasonLabels[reason] ?? reason : '';
}


/** 一项由实际事件投影的操作；缺少配对记录时保持未知，不推断成功。 */
export interface ActivityStep {
  id: string; // 工具调用编号或事件唯一序号。
  label: string; // 面向使用者的操作名称。
  state: 'running' | 'passed' | 'failed' | 'skipped' | 'unknown'; // 预算退回的调用未执行，不能计为工具失败。
  arguments: unknown; // 工具原始参数，展示时按纯文本转义。
  result: unknown; // 实际结果；尚未返回时为空。
  errorMessage: string | null; // 实际失败说明或整批未执行原因，正常时为空。
}
const toolLabels: Record<string, string> = {
  delegate_readonly: '委派只读子 Agent',
  delegate_develop: '委派开发子 Agent',
  read_subagent: '回读子 Agent 报告',
  list_subagents: '查看子 Agent',
  wait_subagents: '等待子 Agent',
  cancel_subagent: '停止子 Agent',
  memory_search: '搜索项目记忆',
  memory_get: '回读项目记忆',
  memory_propose: '提出记忆候选',
  read_file: '读取文件',
  list_files: '列举目录',
  search_files: '搜索内容',
  write_file: '写入文件',
  edit_file: '局部编辑文件',
  run_command: '执行命令',
  read_context: '回读历史证据',
  open_scope: '开启子任务范围',
  close_scope: '结束子任务范围',
  read_plan: '读取计划记录',
  enter_plan_mode: '进入规划',
  ask_user_question: '向你提问',
  submit_plan: '提交计划',
  task_create: '创建工作项',
  task_get: '读取工作项',
  task_list: '查看任务清单',
  task_update: '更新工作项',
}; // 文件、命令及只读历史工具的操作语义。

/** 安全解析工具参数 JSON；损坏输入保留原字符串，便于在完整轨迹中核对。 */
function argumentsValue(value: unknown): unknown {
  if (typeof value !== 'string') return value ?? null;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

/** 从 result 读取预执行阶段的整批跳过原因；缺少可信错误代码时返回 null。 */
export function skippedToolReason(result: unknown): string | null {
  const receipt = result as { ok?: unknown; error?: { code?: unknown } } | null;
  if (receipt?.ok !== false) return null;
  if (receipt.error?.code === 'skipped_delivery_reserve') return '整批未执行，保留复验机会';
  if (receipt.error?.code === 'skipped_limit') return '工具批次超额，未执行';
  return null;
}

/** 从result读取已确认失败的工具说明；字段不完整、非字符串或成功结果返回null，不推断原因。 */
export function toolFailureMessage(result: unknown): string | null {
  if (!result || typeof result !== 'object' || !('ok' in result) || result.ok !== false)
    return null;
  if (!('error' in result) || !result.error || typeof result.error !== 'object') return null;
  const error = result.error;
  return 'message' in error && typeof error.message === 'string' && error.message.trim()
    ? error.message
    : null;
}

/** 从有界events投影工具/验收；active默认false，缺少结果只在确认活动时显示执行中。 */
export function activitySteps(events: RunEvent[], active = false): ActivityStep[] {
  const steps: ActivityStep[] = [];
  const tools = new Map<string, ActivityStep>();
  const selfTests = new Map<string, ActivityStep>(); // 宿主启动的真实自测用自己的编号配对。
  let verification: ActivityStep | undefined; // 当前窗口中的验收开始，不能替代实际验收结果。
  let baseline: ActivityStep | undefined; // 修复前的项目测试与候选验收各自配对。
  for (const event of events) {
    const payload = event.payload;
    if (event.type === 'tool_started') {
      const id = typeof payload.call_id === 'string' ? payload.call_id : `event-${event.seq}`;
      const args = argumentsValue(payload.arguments_json);
      const path =
        args && typeof args === 'object' && 'path' in args && typeof args.path === 'string'
          ? args.path
          : '';
      const name = String(payload.name || '工具调用');
      const command =
        name === 'run_command' &&
        args &&
        typeof args === 'object' &&
        'argv' in args &&
        Array.isArray(args.argv)
          ? args.argv
              .filter(/* 只展示文本参数，不解释为 shell。 */ (value) => typeof value === 'string')
              .join(' ')
              .slice(0, 140)
          : '';
      const query =
        name === 'search_files' &&
        args &&
        typeof args === 'object' &&
        'query' in args &&
        typeof args.query === 'string'
          ? args.query.slice(0, 80)
          : '';
      const detail = path || command || query; // 文件、命令或搜索词帮助用户判断实际动作。
      const step: ActivityStep = {
        id,
        label: `${typeof payload.title === 'string' ? payload.title : toolLabels[name] || name}${detail ? ` · ${detail}` : ''}`,
        state: 'running',
        arguments: args,
        result: null,
        errorMessage: null,
      };
      tools.set(id, step);
      steps.push(step);
    } else if (event.type === 'tool_result') {
      const id = String(payload.call_id || `result-${event.seq}`);
      let step = tools.get(id);
      if (!step) {
        step = {
          id,
          label: toolLabels[String(payload.name)] || String(payload.name || '工具结果'),
          state: 'unknown',
          arguments: null,
          result: null,
          errorMessage: null,
        };
        steps.push(step);
      }
      const result = payload.result as { ok?: unknown } | null;
      step.result = payload.result;
      const skipped = skippedToolReason(result);
      if (skipped) {
        step.state = 'skipped';
        step.errorMessage = skipped;
        continue;
      }
      step.state = result?.ok === true ? 'passed' : result?.ok === false ? 'failed' : 'unknown';
      step.errorMessage = ['edit_file', 'search_files', 'read_file'].includes(String(payload.name))
        ? toolFailureMessage(payload.result)
        : null;
    } else if ((event.type === 'public_self_test_started' || event.type === 'public_self_test_finished') && payload.source === 'handoff') {
      const id = `self-test-${String(payload.self_test_id ?? event.seq)}`;
      let step = selfTests.get(id);
      if (!step) {
        step = { id, label: '公开自测', state: 'running', arguments: null, result: null, errorMessage: null };
        selfTests.set(id, step);
        steps.push(step);
      }
      if (event.type === 'public_self_test_finished') {
        step.result = payload;
        step.state = payload.status === 'passed' ? 'passed' : payload.status === 'not_run' || payload.status === 'skipped' ? 'unknown' : 'failed';
        step.errorMessage = publicSelfTestReason(payload.reason) || null;
      }
    } else if (event.type === 'issue_baseline_started' || event.type === 'issue_baseline_result'
      || event.type === 'issue_baseline_skipped') {
      if (!baseline || event.type === 'issue_baseline_started') {
        baseline = { id: 'baseline-' + event.seq, label: '修复前测试', state: 'running',
          arguments: payload.command ?? null, result: null, errorMessage: null };
        steps.push(baseline);
      }
      if (event.type !== 'issue_baseline_started') {
        const receipt = payload.verification as { status?: string; reason?: string } | undefined;
        baseline.result = receipt ?? null;
        baseline.state = event.type === 'issue_baseline_skipped' ? 'skipped'
          : receipt?.status === 'passed' ? 'passed' : receipt?.status === 'failed' ? 'failed' : 'unknown';
        baseline.errorMessage = executionFailureLabel(receipt?.reason || String(payload.reason ?? ''));
        baseline = undefined;
      }
    } else if (event.type === 'issue_coverage_requested') {
      steps.push({ id: 'coverage-' + event.seq, label: '请 Agent 核对并补充测试',
        state: 'unknown', arguments: null, result: null, errorMessage: null });
    } else if (event.type === 'verification_started' || event.type === 'issue_build_started') {
      verification = {
        id: `verification-${event.seq}`,
        label: event.type === 'issue_build_started' ? '项目构建' :
          Number(payload.repair_attempt) > 0
            ? `第 ${String(payload.repair_attempt)} 次修复后检查`
            : payload.kind === 'project_tests'
              ? '项目测试'
              : '宿主独立验收',
        state: 'running',
        arguments: payload.command ?? null,
        result: null,
        errorMessage: null,
      };
      steps.push(verification);
    } else if (event.type === 'verification_result' || event.type === 'issue_build_result') {
      verification ||= {
        id: `verification-${event.seq}`,
        label: event.type === 'issue_build_result' ? '项目构建' : '宿主独立验收',
        state: 'unknown',
        arguments: null,
        result: null,
        errorMessage: null,
      };
      if (!steps.includes(verification)) steps.push(verification);
      const result = payload.verification as { status?: string; reason?: string } | null;
      verification.result = result;
      verification.errorMessage = executionFailureLabel(result?.reason);
      verification.state =
        result?.reason === 'no_tests' ? 'unknown' : result?.status === 'passed'
          ? 'passed'
          : result?.status === 'failed' || result?.status === 'error'
            ? 'failed'
            : 'unknown';
    }
  }
  // 终态以后仍缺少工具结果时不能一直显示正在执行，保留为未确认事实。
  if (
    !active ||
    events.some(/* 仅可信终态事件表明调度已经结束。 */ (event) => event.type === 'run_finished')
  )
    for (const step of steps) if (step.state === 'running') step.state = 'unknown';
  return steps;
}
