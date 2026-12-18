import { expect, it } from 'vitest';
import { changeIssueMode, editableIssue, emptyIssue, isIssueDraft, issueProblem } from './issues';

/** 构造已确认预期的严格草稿，便于测试复制和边界校验。 */
function fixture() {
  const issue = emptyIssue('打开失败', 'strict');
  issue.expected = issue.criteria[0].text = '打开页面';
  return issue;
}

it('切回普通修复清空严格绑定，旧快照保持不变', () => {
  // 普通路径不会将残留的名称传给后端。
  const issue = fixture();
  issue.criteria[0].checks = ['旧命令'];
  const ordinary = changeIssueMode(issue, 'standard');
  expect(issue.criteria[0].checks).toEqual(['旧命令']);
  expect(ordinary.criteria[0].checks).toEqual([]);
  expect(editableIssue(ordinary).verification_mode).toBe('standard');
  expect(issueProblem(ordinary, {})).toBe('');
});

it('提取结果超出可选字段上限时阻止提交，边界值可通过', () => {
  // 自动提取不会经过输入框的长度限制，提交前仍须独立核对。
  const issue = fixture();
  issue.affected_version = '甲'.repeat(200);
  issue.constraints = '乙'.repeat(2000);
  expect(issueProblem(issue, {})).toBe('');
  expect(issueProblem({ ...issue, affected_version: issue.affected_version + '甲' }, {})).toContain(
    '受影响版本限 200 字',
  );
  expect(issueProblem({ ...issue, constraints: issue.constraints + '乙' }, {})).toContain(
    '已知约束限 2000 字',
  );
});

it('修订逐一核对已选检查，恢复草稿拒绝损坏的检查列表', () => {
  // 缺失的后续检查同样需要用户重新选择，不能只核对首个名称。
  const issue = fixture();
  issue.criteria[0].checks = ['编辑', '只读'];
  expect(issueProblem(issue, { 编辑: 'python edit.py' })).toContain('检查“只读”已移除');
  const draft = editableIssue(issue);
  issue.criteria[0].checks.pop();
  expect(draft.criteria[0].checks).toEqual(['编辑', '只读']);
  expect(isIssueDraft(draft)).toBe(true);
  expect(isIssueDraft({ ...draft, constraints: false })).toBe(false);
  expect(isIssueDraft({ ...draft, criteria: [{ ...draft.criteria[0], checks: [null] }] })).toBe(
    false,
  );
});
