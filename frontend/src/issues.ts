import type { IssueCheck, IssueCriterion, IssueDraft, IssueReview, RunIssue } from './types';

/** 创建独立验收项，text 默认为空草稿；后续改动保留此编号。 */
export function newCriterion(text = ''): IssueCriterion {
  return { id: crypto.randomUUID(), text, checks: [] };
}

/** 新建手填草稿，原文只作为现象初值，不猜测预期行为或选择检查。 */
export function emptyIssue(description = '', mode: IssueDraft['verification_mode'] = 'standard'): IssueDraft {
  return {
    verification_mode: mode, actual: description.slice(0, 4000), expected: '', steps: '',
    affected_version: '', constraints: '', criteria: [newCriterion()],
  };
}

/** 按用户指定的模式重建可编辑快照，普通修复移除所有逐项绑定。 */
export function changeIssueMode(draft: IssueDraft, mode: IssueDraft['verification_mode']): IssueDraft {
  return {
    ...draft, verification_mode: mode,
    criteria: draft.criteria.map(/* 绑定不跨模式继承。 */ (item) =>
      mode === 'standard' ? { ...item, checks: [] } : item),
  };
}

/** 只保留可编辑的报告内容；过滤工单修订号和固定 argv，受影响版本属于原始问题描述。 */
export function editableIssue(issue: IssueDraft): IssueDraft {
  return {
    verification_mode: issue.verification_mode,
    ...(issue.repair_limit === undefined ? {} : { repair_limit: issue.repair_limit }),
    ...(issue.delivery ? { delivery: {
      tests: issue.delivery.tests,
      paths: issue.delivery.paths.map(/* 一行一个文件，提交时清理空白。 */ (p) => p.trim()).filter(Boolean),
    } } : {}),
    actual: issue.actual.trim(),
    expected: issue.expected.trim(),
    steps: issue.steps.trim(),
    affected_version: issue.affected_version?.trim() ?? '',
    constraints: issue.constraints?.trim() ?? '',
    criteria: issue.criteria.map(
      /* 复制检查名数组，避免后续编辑影响已冻结的消息。 */ (item) => ({
        id: item.id,
        text: item.text.trim(),
        checks: [...item.checks],
      }),
    ),
  };
}

/** 返回用户可操作的首个工单缺口，空字符串表示结构可提交；未绑定检查的条件允许留待人工验证。 */
export function issueProblem(issue: IssueDraft, commands: Record<string, string>): string {
  if (!issue.actual.trim()) return '请补充实际表现';
  if (!issue.expected.trim()) return '请补充预期表现';
  if (Math.max(issue.actual.length, issue.expected.length, issue.steps.length) > 4000)
    return '实际表现、预期表现和复现步骤各限 4000 字，请精简提取结果';
  if ((issue.affected_version?.length ?? 0) > 200) return '受影响版本限 200 字，请精简提取结果';
  if ((issue.constraints?.length ?? 0) > 2000) return '已知约束限 2000 字，请精简提取结果';
  if (!issue.criteria.length || issue.criteria.length > 12) return '请保留 1 至 12 条验收条件';
  for (const [index, item] of issue.criteria.entries()) {
    if (!item.text.trim()) return '请填写验收条件 ' + (index + 1);
    if (item.text.length > 1000) return '每条验收条件限 1000 字，请精简提取结果';
    if (issue.verification_mode === 'standard' && item.checks.length) return '普通修复无需绑定检查';
    for (const name of item.checks) {
      if (!Object.hasOwn(commands, name)) return '检查“' + name + '”已移除，请重新选择';
    }
  }
  return '';
}

/** 判断存储内容能否用于表单编辑；允许未填完的草稿，提交前仍另行检查业务限制。 */
export function isIssueDraft(value: unknown): value is IssueDraft {
  if (!value || typeof value !== 'object') return false;
  const draft = value as Partial<IssueDraft>;
  return (
    (draft.verification_mode === 'standard' || draft.verification_mode === 'strict') &&
    (draft.repair_limit === undefined || [0, 1, 2].includes(draft.repair_limit)) &&
    (draft.delivery === undefined || (!!draft.delivery && typeof draft.delivery.tests === 'boolean'
      && Array.isArray(draft.delivery.paths) && draft.delivery.paths.every(/* 忽略不可信的非字符串路径。 */ (path) => typeof path === 'string'))) &&
    typeof draft.actual === 'string' &&
    typeof draft.expected === 'string' &&
    typeof draft.steps === 'string' &&
    (draft.affected_version === undefined || typeof draft.affected_version === 'string') &&
    (draft.constraints === undefined || typeof draft.constraints === 'string') &&
    Array.isArray(draft.criteria) &&
    draft.criteria.length > 0 &&
    draft.criteria.every(
      /* 只有稳定编号与名称能恢复。 */ (item) =>
        item &&
        typeof item.id === 'string' &&
        typeof item.text === 'string' &&
        Array.isArray(item.checks) &&
        item.checks.every(
          /* 登记名称由项目设置限定。 */ (name: unknown) => typeof name === 'string',
        ),
    )
  );
}

/** 读取当前项目的工单草稿；损坏时返回空值，不据此授予执行权限。 */
export function readIssueDraft(key: string): IssueDraft | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (isIssueDraft(value)) return editableIssue(value);
  } catch {
    // 存储禁用时只保留页面中的编辑内容。
  }
  return null;
}

/** 把宿主给出的判定原样分类，避免将原版本通过误显示为候选修复。 */
export const issueCheckLabels: Record<IssueCheck['status'], string> = {
  passed: '已修复',
  failed: '验证失败',
  not_reproduced: '未复现',
  blocked: '检查受阻',
  unverified: '未验证',
};

/** 在展示时合并宿主冻结的唯一匹配与人工选择，不改变可编辑的验收条件。 */
export function boundCriterion(issue: RunIssue, item: IssueCriterion): IssueCriterion {
  const name = issue.matched?.[item.id];
  return name ? { ...item, checks: [name] } : item;
}

/** 按声明的检查名逐项匹配，缺少任何一条证据或尚未绑定检查时都不能判为已修复。 */
export function criterionResult(item: IssueCriterion, review?: IssueReview) {
  const names = item.checks.length ? item.checks : [null];
  const rows = names.map(
    /* 不依赖服务器返回顺序。 */ (name) => ({
      name,
      entry: review?.checks.find(
        /* 其他条件即便共用命令也只读各自的记录。 */ (row) =>
          row.criterion_id === item.id && row.check === name,
      ),
    }),
  );
  const passed = rows.filter(
    /* 尚未绑定的占位记录永远不是通过证据。 */ ({ name, entry }) =>
      name !== null && entry?.status === 'passed',
  ).length;
  return { item, rows, passed, fixed: passed === rows.length };
}
