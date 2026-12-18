import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { decideIssue, getDiff, getIssueReview, getProjectReview, getRepairReport, reviewRun, runIssueChecks } from '../api';
import { makeProject, makeRun } from '../test/fixtures';
import type { WorkerNode, IssueReview, ProjectReview, RunIssue, RunView, ValidationStatus, VerificationResult } from '../types';
import { ProjectReviewPanel } from './ProjectReviewPanel';

vi.mock(
  '../api',
  /* 本地替身只模拟 HTTP 响应，不运行 Git、子进程或模型。 */ () => ({
    getDiff: vi.fn(),
    getProjectReview: vi.fn(),
    reviewRun: vi.fn(),
    getIssueReview: vi.fn(),
    getRepairReport: vi.fn(),
    runIssueChecks: vi.fn(),
    decideIssue: vi.fn(),
    patchUrl: (id: string) => `/api/runs/${id}/patch`, // 模拟稳定附件 URL。
    errorMessage: (error: unknown) => (error instanceof Error ? error.message : '请求失败'), // 安全错误说明。
  }),
);

/** 通过真实 Query 缓存读取审阅快照，验证成功响应更新与失败保留，active 表示后台占用状态，node 缺省表示普通本机连接。 */
function setup(project: ProjectReview = makeProject(), active = false, canManage = true,
  issue?: RunIssue, projectTest?: ValidationStatus, node?: WorkerNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  if (node) client.setQueryData(['options'], { node });
  client.setQueryData(['run', project.run_id], makeRun({ project, active }));
  /** 订阅任务缓存；无额外 RunView 读取，由恢复或审阅响应更新当前项目事实。 */
  function ReviewHost() {
    const run = useQuery<RunView>({ queryKey: ['run', project.run_id], enabled: false }).data!;
    return <ProjectReviewPanel project={run.project!} active={run.active} canManage={canManage}
      issue={issue} projectTest={projectTest} />;
  }
  render(
    <QueryClientProvider client={client}>
      <ReviewHost />
    </QueryClientProvider>,
  );
  return userEvent.setup();
}

beforeEach(
  /* 每个场景清除决定与预览，并提供最小普通文本补丁。 */ () => {
    vi.mocked(reviewRun).mockReset();
    vi.mocked(getIssueReview).mockReset();
    vi.mocked(getRepairReport).mockReset();
    vi.mocked(runIssueChecks).mockReset();
    vi.mocked(decideIssue).mockReset();
    vi.mocked(getProjectReview)
      .mockReset()
      .mockResolvedValue(makeProject({ snapshot_status: 'pending' }));
    vi.mocked(getDiff).mockReset().mockResolvedValue({
      content: 'diff --git a/app.py b/app.py\n+fixed',
      truncated: false,
      size_bytes: 42,
    });
  },
);

/** 两条验收项对应同一页面的不同状态，公用回归结果无法代替逐项核对。 */
const issue: RunIssue = {
  verification_mode: 'strict',
  id: 'issue-id', revision: 2, actual: '出现转义字符', expected: '显示中文', steps: '打开页面',
  description: '后台中文字段', timeout_seconds: 45,
  criteria: [{ id: 'editable', text: '编辑字段', checks: ['编辑'] }, { id: 'readonly', text: '只读字段', checks: ['只读'] }],
  commands: { 编辑: ['python', 'edit.py'], 只读: ['python', 'view.py'] },
};

/** 构造一条真实形状的检查回执；code 为退出码，只有零代表通过。 */
function rawCheck(code: number): VerificationResult {
  return {
    status: code ? 'failed' : 'passed', reason: 'exit_code', exit_code: code, stdout: '收到的值 <script>literal</script>',
    stderr: '', timed_out: false, cancelled: false, output_limit_exceeded: false, cleanup_status: 'complete',
    elapsed_ms: 10, truncated: false, artifacts: [],
  };
}

/** 生成当前候选的检查记录；partial 为真时第二项失败，便于测试同页部分修复。 */
function issueResult(partial: boolean): IssueReview {
  return {
    version: 2, patch_sha256: 'd'.repeat(64), decision: null, note: '', checking: false, error: null,
    checks: issue.criteria.map(/* 两项在原版本均复现。 */ (item, index) => {
      const failed = partial && index === 1;
      return { criterion_id: item.id, check: item.checks[0], argv: issue.commands[item.checks[0]], status: failed ? 'failed' : 'passed',
        reason: failed ? 'still_failing' : 'fixed', baseline: rawCheck(1), candidate: rawCheck(failed ? 1 : 0) };
    }),
  };
}

it.each([true, false])('普通修复显示证据缺口并执行批准门槛，可批准 %s', /* 按服务端预检结果和当前版号操作。 */ async (allowed) => {
  const project = makeProject();
  const review = { ...issueResult(false), checks: [] };
  vi.mocked(getIssueReview).mockResolvedValue(review);
  vi.mocked(getRepairReport).mockResolvedValue({
    version: review.version, mode: 'standard', run_id: project.run_id, command: '', source: 'none',
    build_command: 'npm run build', build_attempts: [{ attempt: 0, run_id: project.run_id,
      result: { status: 'passed', reason: 'checks_passed', output: '', elapsed_ms: 111, exit_code: 0, truncated: false } }],
    baseline: null, baseline_run: null, regression: null, attempts: [], repair_attempts: 0, commands: [],
    files: [], test_files: [], stop_reason: 'completed', accepted: false, requires_ack: true,
    analysis: { cause: '库存回滚遗漏', change: '恢复库存', risk: '' },
    gaps: ['未取得本轮项目回归结果。'], unverified: ['取消订单时恢复库存'],
    can_approve: allowed, blocked: allowed ? '' : '检测到候选已变化',
  });
  vi.mocked(decideIssue).mockResolvedValue({ ...review, version: 3, decision: 'approve', accept_unverified: true });
  setup(project, false, true, { ...issue, verification_mode: 'standard', commands: {},
    criteria: [{ id: 'case-1', text: '取消订单时恢复库存', checks: [] }] });
  expect(await screen.findByText('库存回滚遗漏')).toBeInTheDocument();
  expect(screen.getByText('npm run build')).toBeInTheDocument();
  expect(screen.getByText(/首次构建 · 通过/)).toBeInTheDocument();
  expect(screen.getByText('取消订单时恢复库存')).toBeInTheDocument();
  expect(screen.queryByText('运行工单验收')).toBeNull();
  expect(screen.queryByText(/已修复/)).toBeNull();
  const approve = screen.getByRole('button', { name: '批准候选' });
  expect(approve).toBeDisabled();
  if (!allowed) {
    expect(screen.getByText('检测到候选已变化')).toBeInTheDocument();
    expect(decideIssue).not.toHaveBeenCalled();
    return;
  }
  fireEvent.click(screen.getByRole('checkbox', { name: '我已核对未验证项并接受风险' }));
  fireEvent.click(approve);
  await waitFor(/* 接受风险与批准同请求提交。 */ () => expect(decideIssue).toHaveBeenCalledWith(project.run_id, {
    decision: 'approve', version: 2, note: '', accept_unverified: true,
  }));
});

it('原版或候选未执行用例时解释阻塞原因，即使命令退出码为零也不能批准', /* 逐项展示独立证据。 */ async () => {
  const result = issueResult(false);
  result.checks[0] = { ...result.checks[0], status: 'blocked', reason: 'baseline_empty_suite' };
  result.checks[1] = { ...result.checks[1], status: 'blocked', reason: 'candidate_empty_suite' };
  vi.mocked(getIssueReview).mockResolvedValue(result);
  setup(makeProject(), false, true, issue, 'passed');
  expect(await screen.findByText(/原版本检查未执行任何用例/)).toBeVisible();
  expect(screen.getByText(/候选版本检查未执行任何用例/)).toBeVisible();
  expect(screen.getByRole('button', { name: '批准候选' })).toBeDisabled();
});

it('预览明确命令后才验收，部分修复仅允许填写意见并退回', async () => {
  // 项目回归即使通过，仍需单独确认两种用户状态。
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(true), version: 1, checks: [] });
  vi.mocked(runIssueChecks).mockResolvedValue(issueResult(true));
  vi.mocked(decideIssue).mockResolvedValue({ ...issueResult(true), version: 3, decision: 'return', note: '修复只读' });
  const project = makeProject();
  setup(project, false, true, issue, 'passed');
  fireEvent.click(await screen.findByRole('button', { name: '运行工单验收' }));
  expect(await screen.findByText('python edit.py')).toBeInTheDocument();
  expect(screen.getByText('python view.py')).toBeInTheDocument();
  expect(runIssueChecks).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '确认并运行' }));
  expect(await screen.findByText('1/2 已修复')).toBeInTheDocument();
  expect(runIssueChecks).toHaveBeenCalledWith(project.run_id, 1, expect.any(String), false, null);
  expect(screen.getByText('候选补丁 · 未通过 · 退出码 1')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '批准候选' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '退回返修' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText('工单审阅意见'), { target: { value: '修复只读' } });
  fireEvent.click(screen.getByRole('button', { name: '退回返修' }));
  expect(await screen.findByText('已退回')).toBeInTheDocument();
  expect(decideIssue).toHaveBeenCalledWith(project.run_id, { version: 2, decision: 'return', note: '修复只读' });
});

it('工单原文、版本和约束可核对，同一命令的别名和重复绑定只预览一个对照', async () => {
  // 同一条条件同时选中多个别名，使用人数仍为两条条件。
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(true), version: 1, checks: [] });
  setup(makeProject(), false, true, {
    ...issue, affected_version: 'v2.7', constraints: '不更改接口',
    criteria: [{ ...issue.criteria[0], checks: ['只读', '编辑'] }, issue.criteria[1]],
    commands: { 编辑: ['python', 'both.py'], 只读: ['python', 'both.py'] },
  }, 'passed');
  fireEvent.click(await screen.findByText('问题描述与复现步骤'));
  expect(screen.getByLabelText('工单原文')).toHaveTextContent(issue.description);
  expect(screen.getByText(/受影响版本.*v2.7/)).toBeInTheDocument();
  expect(screen.getByText(/已知约束.*不更改接口/)).toBeInTheDocument();
  fireEvent.click(await screen.findByRole('button', { name: '运行工单验收' }));
  expect(await screen.findByText(/2 条验收条件共享一次对照结果/)).toBeInTheDocument();
  expect(screen.getAllByText('python both.py')).toHaveLength(1);
  expect(screen.getByText('编辑、只读')).toBeInTheDocument();
  expect(runIssueChecks).not.toHaveBeenCalled();
});

it('同一条件中的失败检查不能被随后成功的检查覆盖', async () => {
  // 服务器乱序返回两条证据，页面应逐条展示，并阻止批准。
  const review = issueResult(true);
  review.checks[1].criterion_id = 'editable';
  review.checks.reverse();
  vi.mocked(getIssueReview).mockResolvedValue(review);
  setup(makeProject({ files: [{ path: 'page.py', status: 'modified', binary: false }] }), false, true, {
    ...issue, criteria: [{ ...issue.criteria[0], checks: ['编辑', '只读'] }],
  }, 'passed');
  expect(await screen.findByText('1/2 项检查通过')).toBeInTheDocument();
  expect(screen.getByText('0/1 已修复')).toBeInTheDocument();
  expect(screen.getByText('候选补丁 · 未通过 · 退出码 1')).toBeInTheDocument();
  expect(screen.getByText('候选补丁 · 通过 · 退出码 0')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '批准候选' })).toBeDisabled();
});

it('一个条件的所有检查都通过后只计一次修复且允许批准', async () => {
  // 两个检查对应同一项用户需求，统计的分母始终为条件数。
  const review = issueResult(false);
  review.checks[1].criterion_id = 'editable';
  vi.mocked(getIssueReview).mockResolvedValue(review);
  setup(makeProject({ files: [{ path: 'page.py', status: 'modified', binary: false }] }), false, true, {
    ...issue, criteria: [{ ...issue.criteria[0], checks: ['编辑', '只读'] }],
  }, 'passed');
  expect(await screen.findByText('2/2 项检查通过')).toBeInTheDocument();
  expect(screen.getByText('1/1 已修复')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '批准候选' })).toBeEnabled();
});

it('未绑定检查和缺失的证据均保留为未验证', async () => {
  // 同一条件缺失一个检查，另一条件尚未绑定；不能按已返回的单个成功结果计算全部通过。
  const review = issueResult(false);
  review.checks[1] = { ...review.checks[1], check: null, argv: [], status: 'unverified',
    reason: 'not_configured', baseline: null, candidate: null };
  vi.mocked(getIssueReview).mockResolvedValue(review);
  setup(makeProject(), false, true, { ...issue, criteria: [
    { ...issue.criteria[0], checks: ['编辑', '只读'] }, { ...issue.criteria[1], checks: [] },
  ] }, 'passed');
  expect(await screen.findByText('1/2 项检查通过')).toBeInTheDocument();
  expect(screen.getByText('0/2 已修复')).toBeInTheDocument();
  expect(screen.getByText('未绑定检查')).toBeInTheDocument();
  expect(screen.getAllByText('未验证')).toHaveLength(2);
  expect(screen.getByRole('button', { name: '批准候选' })).toBeDisabled();
});

it('历史工单可以查看原始检查和人工意见，但不能重新验收', async () => {
  // 历史记录不提供当前工作树的写操作。
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(false), decision: 'approve' });
  setup(makeProject(), false, false, issue, 'passed');
  expect(await screen.findByText('已批准候选')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '重新验收' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '退回返修' })).not.toBeInTheDocument();
});

it('全部条件和项目回归通过后才能批准本轮候选', async () => {
  // 审阅决定按服务器版本保存，点击批准本身不写回本地目录。
  const project = makeProject({ files: [{ path: 'page.py', status: 'modified', binary: false }] });
  vi.mocked(getIssueReview).mockResolvedValue(issueResult(false));
  vi.mocked(decideIssue).mockResolvedValue({ ...issueResult(false), version: 3, decision: 'approve' });
  setup(project, false, true, issue, 'passed');
  fireEvent.click(await screen.findByRole('button', { name: '批准候选' }));
  expect(await screen.findByText('已批准候选')).toBeInTheDocument();
  expect(decideIssue).toHaveBeenCalledWith(project.run_id, { version: 2, decision: 'approve', note: '' });
  expect(reviewRun).not.toHaveBeenCalled();
});

it('项目回归失败时即使两条工单条件已通过也不可批准', async () => {
  // 公开回归仍是独立的必要条件。
  vi.mocked(getIssueReview).mockResolvedValue(issueResult(false));
  setup(makeProject({ files: [{ path: 'page.py', status: 'modified', binary: false }] }), false, true, issue, 'failed');
  expect(await screen.findByText('2/2 已修复')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '批准候选' })).toBeDisabled();
});

describe('代码审阅', /* 代码事实、测试和人工决定相互独立；不会预先假定操作成功。 */ () => {
  it('列出增改删和二进制文件，补丁中的标签仅按纯文本渲染', async () => {
    // 模型可以写入任何文本；浏览器不能把补丁变成 HTML。
    vi.mocked(getDiff).mockResolvedValue({
      content: '+<script>window.hacked = true</script>',
      truncated: true,
      size_bytes: 90000,
    });
    setup(
      makeProject({
        files: [
          { path: 'new.py', status: 'added', binary: false },
          { path: 'old.py', status: 'deleted', binary: false },
          { path: 'image.png', status: 'modified', binary: true },
        ],
      }),
    );
    const preview = await screen.findByLabelText('代码补丁预览');
    await waitFor(
      /* 补丁预览查询晚于文件清单。 */ () =>
        expect(preview).toHaveTextContent('+<script>window.hacked = true</script>'),
    );
    expect(preview.querySelector('script')).toBeNull();
    expect(screen.getByRole('button', { name: /new.py/ })).toBeInTheDocument();
    expect(screen.getByText('删除')).toBeInTheDocument();
    expect(screen.getByText('二进制文件')).toBeInTheDocument();
    expect(screen.getByText(/差异预览已截断/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /下载完整补丁/ })).toHaveAttribute(
      'href',
      '/api/runs/run-a/patch',
    );
  });
  it('切换文件只打开所选路径的固定差异', async () => {
    vi.mocked(getDiff).mockResolvedValue({
      content: '--- a/first.txt\n+++ b/first.txt\n@@ -1 +1 @@\n-old\n+first-only\n--- a/第二.txt\n+++ b/第二.txt\n@@ -1 +1 @@\n-old\n+second-only\n',
      truncated: false,
      size_bytes: 128,
    });
    const user = setup(makeProject({ files: [
      { path: 'first.txt', status: 'modified', binary: false },
      { path: '第二.txt', status: 'modified', binary: false },
    ] }));
    expect(await screen.findByText('+first-only')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /第二.txt/ }));
    expect(screen.getByRole('button', { name: /第二.txt/ })).toHaveAttribute('aria-current', 'true');
    expect(screen.getByText('+second-only')).toBeVisible();
    expect(screen.queryByText('+first-only')).not.toBeInTheDocument();
    // 路径已有标题，预览从实际差异开始，完整补丁仍可下载。
    expect(screen.queryByText('+++ b/第二.txt')).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: /下载完整补丁/ })).toBeInTheDocument();
  });
  it.each([
    { active: true, snapshot_status: 'ready' as const },
    { active: false, snapshot_status: 'pending' as const },
    { active: false, snapshot_status: 'error' as const },
  ])('运行或证据尚未就绪时禁止做决定：%s', ({ active, snapshot_status }) => {
    // 即使按钮被触发，后端还会独立检查；前端先明确呈现原因。
    setup(makeProject({ snapshot_status }), active);
    expect(screen.getByRole('button', { name: '保留工作树' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '丢弃工作树' })).toBeDisabled();
    expect(reviewRun).not.toHaveBeenCalled();
  });
  it('确认前不丢弃，取消确认后工作树状态仍等待审阅', async () => {
    // 打开危险操作确认本身不触发 mutation。
    const user = setup();
    await user.click(screen.getByRole('button', { name: '丢弃工作树' }));
    expect(reviewRun).not.toHaveBeenCalled();
    await user.click(await screen.findByRole('button', { name: '继续审阅' }));
    expect(screen.getByText('等待审阅')).toBeInTheDocument();
    expect(reviewRun).not.toHaveBeenCalled();
  });
  it('丢弃失败显示错误并保留已有补丁和等待审阅状态', async () => {
    // 网络或归属校验失败后不能伪称工作树已移除。
    vi.mocked(reviewRun).mockRejectedValue(new Error('工作树归属校验未通过'));
    const user = setup();
    await user.click(screen.getByRole('button', { name: '丢弃工作树' }));
    await user.click(await screen.findByRole('button', { name: '确认丢弃' }));
    expect(await screen.findByText('工作树归属校验未通过')).toBeInTheDocument();
    expect(screen.getByText('等待审阅')).toBeInTheDocument();
    expect(screen.getByLabelText('代码补丁预览')).toBeInTheDocument();
    expect(reviewRun).toHaveBeenCalledWith('run-a', 'discard');
  });
  it('服务端确认丢弃后显示证据保留且不能再次决定', async () => {
    // mutation 完成后才从缓存中的新审阅状态渲染。
    vi.mocked(reviewRun).mockResolvedValue(makeProject({ status: 'discarded' }));
    const user = setup();
    await user.click(screen.getByRole('button', { name: '丢弃工作树' }));
    await user.click(await screen.findByRole('button', { name: '确认丢弃' }));
    expect(await screen.findByText('本任务工作树已丢弃。')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '丢弃工作树' })).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: /下载完整补丁/ })).toBeInTheDocument();
  });
  it('保留只保存独立工作树，不提示已提交或已合并', async () => {
    // 此状态与测试是否通过无关，用户明确看到保留范围。
    vi.mocked(reviewRun).mockResolvedValue(makeProject({ status: 'kept' }));
    const user = setup();
    await user.click(screen.getByRole('button', { name: '保留工作树' }));
    await waitFor(
      /* 等待服务端返回并写入缓存。 */ () =>
        expect(screen.getByRole('button', { name: '已保留工作树' })).toBeDisabled(),
    );
    expect(screen.getByText(/不会自动提交或合并/)).toBeInTheDocument();
    expect(reviewRun).toHaveBeenCalledWith('run-a', 'keep');
  });
  it('空改动明确展示，不依赖补丁内容猜测文件数量', async () => {
    // 完成任务也可以没有修改，仍可保留或丢弃工作树。
    vi.mocked(getDiff).mockResolvedValue({ content: '', truncated: false, size_bytes: 0 });
    setup(makeProject({ files: [] }));
    expect(await screen.findByText('相对基线没有代码改动')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保留工作树' })).toBeEnabled();
  });
  it('已丢弃工作树的运行仍能读取保存的差异', async () => {
    // 历史视图完全依赖保存证据，不能因工作树不存在就丢失补丁。
    setup(makeProject({ status: 'discarded' }));
    const section = screen.getByRole('region', { name: '代码改动' });
    expect(within(section).getByText('已丢弃工作树')).toBeInTheDocument();
    expect(await screen.findByLabelText('代码补丁预览')).toBeInTheDocument();
  });
});

it('服务重启遗留的待捕获代码恢复后可继续审阅', async () => {
  // 恢复接口仅补捕获证据；不发新模型任务，不重新执行测试。
  vi.mocked(getProjectReview).mockResolvedValue(makeProject());
  setup(makeProject({ snapshot_status: 'pending', files: [], patch_available: false }));
  await waitFor(
    /* 等待宿主返回的已固化快照写入详情缓存。 */ () =>
      expect(screen.getByRole('button', { name: '保留工作树' })).toBeEnabled(),
  );
  expect(getProjectReview).toHaveBeenCalledWith('run-a', expect.any(AbortSignal));
  expect(await screen.findByLabelText('代码补丁预览')).toBeInTheDocument();
  expect(reviewRun).not.toHaveBeenCalled();
});

it('旧轮隐藏共享工作树管理操作，仍展示固定补丁下载', async () => {
  // 即使旧轮曾是最新轮且保留待审阅状态，历史入口也不提供删除共享目录的按钮。
  setup(makeProject(), false, false);
  expect(screen.getByText('历史轮次只读，请在最新一轮管理会话工作树。')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '丢弃工作树' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '保留工作树' })).not.toBeInTheDocument();
  expect(await screen.findByRole('link', { name: /下载完整补丁/ })).toBeInTheDocument();
  expect(reviewRun).not.toHaveBeenCalled();
});

it('托管验收锁定节点镜像且不允许网络重试', /* 使用虚构的节点和接口回执。 */ async () => {
  const image = 'sha256:' + 'e'.repeat(64);
  const project = makeProject();
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(true), version: 1, checks: [] });
  vi.mocked(runIssueChecks).mockResolvedValue({ ...issueResult(true), check_request_id: 'batch', docker_image: image });
  setup(project, false, true, issue, 'passed', { id: 'lab', image, projects: ['demo'], role: 'operator', protocol: 1 });
  fireEvent.click(await screen.findByRole('button', { name: '运行工单验收' }));
  await waitFor(/* 等待对话框进入动画完成，再核对节点名称和镜像。 */ () =>
    expect(screen.getByText(/节点 lab · Docker 断网验收/)).toBeVisible());
  expect(screen.queryByLabelText('本机镜像 ID')).toBeNull();
  expect(screen.queryByRole('checkbox', { name: /临时网络错误/ })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '确认并运行' }));
  await waitFor(/* 发送时必须绑定展示的镜像。 */ () =>
    expect(runIssueChecks).toHaveBeenCalledWith(project.run_id, 1, expect.any(String), false, image));
});

it('观察者能看补丁且没有验收、丢弃和批准入口', /* 只读连接不能绕过宿主权限。 */ async () => {
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(false), version: 1 });
  setup(makeProject(), false, true, issue, 'passed',
    { id: 'lab', image: 'sha256:' + 'a'.repeat(64), projects: ['demo'], role: 'viewer', protocol: 1 });
  expect(await screen.findByLabelText('代码补丁预览')).toBeVisible();
  expect(screen.queryByRole('button', { name: /运行工单验收|丢弃工作树|批准候选|成果采纳与历史/ })).toBeNull();
});

it('仅按本机完整镜像 ID 确认断网验收并展示实际批次', /* 确认前不能发起任何检查。 */ async () => {
  const image = 'sha256:' + 'c'.repeat(64);
  const project = makeProject();
  vi.mocked(getIssueReview).mockResolvedValue({ ...issueResult(true), version: 1, checks: [] });
  vi.mocked(runIssueChecks).mockResolvedValue({ ...issueResult(true), check_request_id: 'batch', docker_image: image });
  setup(project, false, true, issue, 'passed');
  fireEvent.click(await screen.findByRole('button', { name: '运行工单验收' }));
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Docker 断网验收' }));
  const input = screen.getByLabelText('本机镜像 ID');
  expect(screen.getByRole('checkbox', { name: /临时网络错误/ })).toBeDisabled();
  const confirm = screen.getByRole('button', { name: '确认并运行' });
  fireEvent.change(input, { target: { value: 'python:latest' } });
  expect(confirm).toBeDisabled();
  expect(runIssueChecks).not.toHaveBeenCalled();
  fireEvent.change(input, { target: { value: image } });
  fireEvent.click(confirm);
  expect(await screen.findByText('Docker · ' + image)).toBeInTheDocument();
  expect(screen.getByText('Docker 断网 · cccccccccccc')).toBeVisible();
  expect(runIssueChecks).toHaveBeenCalledWith(project.run_id, 1, expect.any(String), false, image);
});
