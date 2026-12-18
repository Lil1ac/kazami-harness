import { makeConversationManagement } from '../test/fixtures';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { beforeEach, expect, it, vi } from 'vitest';
import {
  getRun,
  getTasks,
  createFollowup,
  getConversation,
  getDiff,
  reviewRun,
  getRuntime,
  getPermissions,
  sendRuntimeInput,
  pauseRuntime,
} from '../api';
import { ConfigDraftProvider } from '../config';
import { makeIssue, makeProject, makeRun, makeJob, jobRuns, options } from '../test/fixtures';
import type { ConversationView, RunView, JobView, OptionsResponse } from '../types';
import { ConversationPanel } from './ConversationPanel';
import { ProjectReviewPanel } from './ProjectReviewPanel';

vi.mock(
  '../api',
  /* 只模拟HTTP边界，组件、缓存、输入和幂等状态使用真实实现。 */ () => ({
    getConversation: vi.fn(),
    getRuntime: vi.fn(),
    getPermissions: vi.fn(),
    sendRuntimeInput: vi.fn(),
    pauseRuntime: vi.fn(),
    createFollowup: vi.fn(),
    getRun: vi.fn(),
    getTasks: vi.fn(),
    getEvents: vi.fn(),
    getDiff: vi.fn(),
    getProjectReview: vi.fn(),
    reviewRun: vi.fn(),
    patchUrl: /* 固定附件地址，不触发下载。 */ (id: string) => `/api/runs/${id}/patch`,
    planMarkdownUrl: /* 本例仅测试审批发送，不触发附件读取。 */ (id: string, version: number) =>
      `/api/runs/${id}/artifacts?location=run&path=plans%2Fv${version}.md`,
    errorMessage: /* 不回显不可信对象。 */ (error: unknown) =>
      error instanceof Error ? error.message : '请求失败',
  }),
);

/** 构造会话响应；覆盖项按字段替换，默认只有一个可继续的可信终态。 */
function conversation(overrides: Partial<ConversationView> = {}): ConversationView {
  return {
    title: '统计日志',
    management: makeConversationManagement(),
    session_id: 'run-a',
    latest_run_id: 'run-a',
    can_continue: true,
    blocked_code: null,
    blocked_reason: null,
    active_run_ids: [],
    turns: [
      {
        run_id: 'run-a',
        parent_run_id: null,
        turn_index: 1,
        prompt: '第一次修复',
        final_answer: '修复已完成。',
        delivery: null,
        execution_status: 'completed',
        validation_status: 'passed',
        created_at: null,
      },
    ],
    ...overrides,
  };
}

/** 在真实查询、配置与路由环境挂载 run；review 开启审阅联动，modelProviders 可注入此次续轮的可选服务目录。 */
function show(run = makeRun(), review = false, modelProviders: OptionsResponse['model_providers'] = {}) {
  const cache = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onConfirmed = vi.fn();
  const onInspect = vi.fn();
  cache.setQueryData(['run', run.run_id], run);
  /** 订阅实际会话与运行缓存；审阅成功后由现有失效机制重新查询可继续条件。 */
  function Host() {
    const view = useQuery({
      queryKey: ['conversation', 'run-a'],
      queryFn: /* 只读会话，不自动发送。 */ () => getConversation('run-a'),
    }).data;
    const current = useQuery<RunView>({
      queryKey: ['run', run.run_id],
      enabled: false,
      queryFn: /* 查询禁用，只订阅审阅更新。 */ async () => run,
    }).data!;
    if (!view) return null;
    return (
      <>
        <ConversationPanel
          run={current}
          conversation={view}
          events={[]}
          modelProviders={modelProviders}
          onInspect={onInspect}
          onConfirmed={onConfirmed}
          decisionOpen={Boolean(current.result.planning.pending)}
        />
        {review && (
          <ProjectReviewPanel project={current.project!} active={current.active} canManage />
        )}
      </>
    );
  }
  const rendered = render(
    <QueryClientProvider client={cache}>
      <ConfigDraftProvider>
        <MemoryRouter>
          <Host />
        </MemoryRouter>
      </ConfigDraftProvider>
    </QueryClientProvider>,
  );
  return { ...rendered, onConfirmed, onInspect, cache };
}

beforeEach(
  /* 每个场景独立草稿与HTTP响应，禁止测试间复用未确认编号。 */ () => {
    vi.resetAllMocks();
    vi.mocked(getRun).mockImplementation(async (id) => jobRuns.get(id) || makeRun({ run_id: id }));
    vi.mocked(getTasks).mockResolvedValue({ revision: 0, items: [] });
    vi.mocked(getRuntime).mockResolvedValue({
      state: {
        run_id: 'run-a',
        session_id: 'run-a',
        status: 'running',
        messages: [],
        checkpoint: null,
        finished_at: null,
      },
      commands: [],
      active: true,
    });
    sessionStorage.clear();
    vi.mocked(getConversation).mockResolvedValue(conversation());
    vi.mocked(getDiff).mockResolvedValue({ content: '+fixed', truncated: false, size_bytes: 6 });
  },
);

it('续轮切换其他服务商随普通消息提交，重试沿用已冻结的模型与角色连接', async () => {
  // 首次响应丢失后确认同一请求，确保已选模型、角色版本与请求编号不变化。
  const run = makeRun({ config: { ...makeRun().config, role_models: { review: { provider: 'custom-secondary', requested_model: 'fixture-review' } } } });
  vi.mocked(createFollowup).mockRejectedValueOnce(new Error('网络断开')).mockResolvedValueOnce(makeJob(makeRun({ run_id: 'run-b' })));
  show(run, false, { ...options.model_providers, 'custom-another': {
    ...options.model_providers['custom-fixture'], name: '其他服务商', default_model: 'separate-model', models: [], version: 'c'.repeat(64),
  } });
  fireEvent.mouseDown(await screen.findByRole('combobox', { name: '下一轮模型' }));
  fireEvent.click(await screen.findByRole('option', { name: '其他服务商 · separate-model' }));
  fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '继续检查' } });
  fireEvent.click(screen.getByRole('button', { name: '发送消息' }));
  await waitFor(/* 等待首个请求已调用。 */ () => expect(createFollowup).toHaveBeenCalledTimes(1));
  const original = vi.mocked(createFollowup).mock.calls[0];
  expect(original[1]).toMatchObject({ config: { provider: 'custom-another', requested_model: 'separate-model' },
    model_versions: { 'custom-another': 'c'.repeat(64), 'custom-secondary': 'b'.repeat(64) } });
  const retry = await screen.findByRole('button', { name: '重试确认' });
  fireEvent.click(retry);
  await waitFor(/* 只重投已冻结的请求。 */ () => expect(vi.mocked(createFollowup).mock.calls[1]).toEqual(original));
});

it('原目录项目的会话交付摘要使用项目测试结果', async () => {
  // 原目录执行没有独立工作树快照，仍应根据创建时的项目来源显示测试状态。
  show(makeRun({ source_kind: 'project' }));
  const delivery = await screen.findByRole('group', { name: '本轮交付' });
  expect(delivery).toHaveTextContent('完成 · 未测试');
});

it('工单收尾指明项目回归，修订后下一轮保留受影响版本和条件编号', async () => {
  // 修订仅更新下一条消息，原始运行的版本、约束和证据仍可回看。
  const issue = makeIssue();
  const run = makeRun({ project: makeProject(), issue });
  run.result.validation_status = 'passed';
  vi.mocked(createFollowup).mockResolvedValue(makeJob(makeRun({ run_id: 'run-b' })));
  show(run);
  expect(await screen.findByRole('group', { name: '本轮交付' })).toHaveTextContent('项目回归通过');
  fireEvent.click(screen.getByText('修订工单'));
  expect(await screen.findByLabelText('受影响版本')).toHaveValue('v2.7');
  expect(screen.getByLabelText('已知约束')).toHaveValue('不修改接口');
  fireEvent.change(screen.getByLabelText('已知约束'), { target: { value: '  仅改前端  ' } });
  fireEvent.click(screen.getByText('附到下一条消息'));
  expect(createFollowup).not.toHaveBeenCalled();
  fireEvent.click(await screen.findByRole('button', { name: '发送消息' }));
  await waitFor(/* 只发经人工确认的可编辑内容，不夹带运行元数据。 */ () =>
    expect(createFollowup).toHaveBeenCalledWith('run-a', expect.objectContaining({
      issue: { verification_mode: 'strict', actual: issue.actual, expected: issue.expected, steps: '', affected_version: 'v2.7',
        constraints: '仅改前端', criteria: issue.criteria },
    })));
  expect(issue.constraints).toBe('不修改接口');
});

it('批准操作经真实发送Hook绑定当前请求和版本，重复点击不重复提交', async () => {
  const user = userEvent.setup();
  const run = makeRun();
  run.result.execution_status = 'waiting_input';
  run.result.planning = {
    phase: 'planning',
    reason: '先研究',
    // 批准入口必须同时展示与请求匹配的真实方案，不能仅靠一个待批准编号授权。
    plans: [
      {
        version: 3,
        title: '实现登录与退出',
        summary: '前后端联调并核对会话状态。',
        scope: ['登录接口与页面'],
        steps: [{ id: 'step-1', text: '实现并联调', status: 'pending' }],
        verification: ['登录后退出并检查会话'],
        workspace: 'D:/project',
        workspace_identity: [1, 2],
        status: 'pending',
      },
    ],
    decisions: [],
    pending: {
      id: 'current-request',
      kind: 'plan_approval',
      question: '请审阅',
      options: [],
      plan_version: 3,
    },
  };
  let accept!: (view: JobView) => void;
  vi.mocked(createFollowup).mockReturnValue(
    new Promise(
      /* 延迟HTTP确认以验证双击不会重新分配批准请求。 */ (resolve) => {
        accept = resolve;
      },
    ),
  );
  show(run);
  const approve = await screen.findByRole('button', { name: '批准并执行' });
  await user.dblClick(approve);
  expect(createFollowup).toHaveBeenCalledTimes(1);
  expect(vi.mocked(createFollowup).mock.calls[0]).toEqual([
    'run-a',
    expect.objectContaining({
      prompt: '批准执行计划 v3',
      decision: { interaction_id: 'current-request', action: 'approve', plan_version: 3 },
    }),
  ]);
  accept(makeJob(makeRun({ run_id: 'run-b' })));
  await waitFor(
    /* 确认后旧请求不再保留于草稿。 */ () =>
      expect(screen.queryByText('发送中')).not.toBeInTheDocument(),
  );
});

it('执行中可以补充约束并安全暂停，重复确认保持原正文与请求编号', async () => {
  const user = userEvent.setup();
  const run = makeRun({ active: true });
  run.result.execution_status = 'running';
  vi.mocked(getConversation).mockResolvedValue(
    conversation({ can_continue: false, blocked_code: 'run_busy', blocked_reason: '任务运行中' }),
  );
  vi.mocked(sendRuntimeInput).mockRejectedValueOnce(new Error('响应丢失')).mockResolvedValue({
    id: 'receipt',
    prompt: '不要修改配置',
    delivery: 'steer',
    status: 'received',
    created_at: '',
    consumers: {},
    job_id: null,
    error: null,
  });
  vi.mocked(pauseRuntime).mockResolvedValue({
    run_id: 'run-a',
    session_id: 'run-a',
    status: 'pausing',
    messages: [],
    checkpoint: null,
    finished_at: null,
  });
  show(run);
  await user.type(await screen.findByRole('textbox', { name: '输入消息' }), '不要修改配置');
  await user.click(await screen.findByRole('button', { name: '发送消息' }));
  expect(await screen.findByText('响应丢失')).toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '重试确认' }));
  await waitFor(
    /* 宿主接纳确认后清除对应草稿，操作不创建独立续轮。 */ () =>
      expect(screen.getByRole('textbox', { name: '输入消息' })).toHaveValue(''),
  );
  expect(sendRuntimeInput).toHaveBeenCalledTimes(2);
  expect(vi.mocked(sendRuntimeInput).mock.calls[0]).toEqual(
    vi.mocked(sendRuntimeInput).mock.calls[1],
  );
  expect(vi.mocked(sendRuntimeInput).mock.calls[0][1]).toMatchObject({
    prompt: '不要修改配置',
    delivery: 'steer',
  });
  expect(createFollowup).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '暂停' }));
  expect(pauseRuntime).toHaveBeenCalledWith('run-a', expect.any(String));
});

it('安全暂停只从恢复入口接续，发送载荷不覆盖原预算或权限', async () => {
  const user = userEvent.setup();
  const run = makeRun();
  run.result.execution_status = 'waiting_input';
  run.result.stop_reason = 'user_paused';
  vi.mocked(createFollowup).mockResolvedValue(makeJob(makeRun({ run_id: 'run-b' })));
  vi.mocked(getRun).mockResolvedValue(makeRun({ run_id: 'run-b' }));
  show(run);
  await user.click(await screen.findByRole('button', { name: '恢复执行' }));
  await waitFor(
    /* 只沿用宿主检查点，页面不构造累计预算。 */ () =>
      expect(createFollowup).toHaveBeenCalledOnce(),
  );
  const body = vi.mocked(createFollowup).mock.calls[0][1];
  expect(body.resume).toBe(true);
  expect(body.config).toBeUndefined();
  expect(body.action_decision).toBeUndefined();
});

it('发送实际载荷，服务确认前显示发送中，确认后交付真实新轮', async () => {
  // pending用户消息不会被伪装成真实Agent回答。
  const user = userEvent.setup();
  let accept!: (run: JobView) => void;
  vi.mocked(createFollowup).mockReturnValue(
    new Promise(
      /* 测试控制HTTP确认时机。 */ (resolve) => {
        accept = resolve;
      },
    ),
  );
  const host = show();
  await screen.findByText('修复已完成。');
  await user.type(screen.getByLabelText('输入消息'), '补充类型提示');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  expect(await screen.findByText('你 · 发送中')).toBeInTheDocument();
  expect(host.onConfirmed).not.toHaveBeenCalled();
  expect(createFollowup).toHaveBeenCalledWith('run-a', {
    request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
    prompt: '补充类型提示',
    config: {
      permission_mode: 'workspace_edit',
      auto_repair: false,
      memory: { use: true, capture: true },
    },
  });
  accept(makeJob(makeRun({ run_id: 'run-b' })));
  await waitFor(
    /* 只有服务确认后才交付新运行。 */ () =>
      expect(host.onConfirmed).toHaveBeenCalledWith(expect.objectContaining({ run_id: 'run-b' })),
  );
  expect(screen.getByLabelText('输入消息')).toHaveValue('');
});

it('下一轮公开测试设置可关闭继承的自动修复，发送时使用当前选择', async () => {
  // 查看旧轮不改变最新父轮，开关只控制下一条明确要求。
  vi.mocked(createFollowup).mockRejectedValue(
    Object.assign(new Error('明确拒绝'), { status: 400 }),
  );
  show(
    makeRun({
      verification_kind: 'project_tests',
      config: { ...makeRun().config, auto_repair: true },
    }),
  );
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: '下一轮设置' }));
  const checkbox = screen.getByRole('checkbox', { name: '测试失败自动修复（最多2次）' });
  expect(checkbox).toBeChecked();
  await user.click(checkbox);
  await user.type(screen.getByLabelText('输入消息'), '只执行一次');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  await waitFor(
    /* 请求载荷必须冻结明确关闭的值。 */ () => expect(createFollowup).toHaveBeenCalledOnce(),
  );
  expect(vi.mocked(createFollowup).mock.calls[0][1].config?.auto_repair).toBe(false);
});

it('网络失败重试固定父轮、编号与原载荷，发送期间新写的草稿保留', async () => {
  // 即使用户改写了输入，重试确认也只能确认原请求。
  const user = userEvent.setup();
  vi.mocked(createFollowup)
    .mockRejectedValueOnce(new Error('网络断开'))
    .mockResolvedValueOnce(makeJob(makeRun({ run_id: 'run-b' })));
  const host = show();
  await screen.findByText('修复已完成。');
  await user.type(screen.getByLabelText('输入消息'), '原始要求');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  expect(await screen.findByText('网络断开')).toBeInTheDocument();
  const first = vi.mocked(createFollowup).mock.calls[0];
  await user.clear(screen.getByLabelText('输入消息'));
  await user.type(screen.getByLabelText('输入消息'), '下一条草稿');
  await user.click(screen.getByRole('button', { name: '重试确认' }));
  await waitFor(
    /* 重试成功后交付一次确认结果。 */ () => expect(host.onConfirmed).toHaveBeenCalledTimes(1),
  );
  expect(vi.mocked(createFollowup).mock.calls[1]).toEqual(first);
  expect(screen.getByLabelText('输入消息')).toHaveValue('下一条草稿');
});

it('普通未发送草稿在刷新后恢复，读取不会发请求', async () => {
  // 会话草稿由session保存，回看运行或重新打开均可继续编辑。
  const user = userEvent.setup();
  const first = show();
  await user.type(await screen.findByLabelText('输入消息'), '尚未提交的草稿');
  first.unmount();
  show();
  expect(await screen.findByLabelText('输入消息')).toHaveValue('尚未提交的草稿');
  expect(createFollowup).not.toHaveBeenCalled();
});

it('Enter发送、Shift+Enter换行，输入法选字不触发提交且连续Enter防重', async () => {
  // 以DOM组合事件覆盖中文输入法，并让HTTP保持未决检查快速重复按键。
  const user = userEvent.setup();
  vi.mocked(createFollowup).mockReturnValue(
    new Promise(/* 本例仅验证发送前边界，不确认响应。 */ () => undefined),
  );
  show();
  const input = await screen.findByLabelText('输入消息');
  await user.type(input, '第一行');
  await user.keyboard('{Shift>}{Enter}{/Shift}');
  await user.type(input, '第二行');
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: 'Enter', keyCode: 229, isComposing: true });
  expect(createFollowup).not.toHaveBeenCalled();
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, { key: 'Enter', keyCode: 13 });
  fireEvent.keyDown(input, { key: 'Enter', keyCode: 13 });
  await waitFor(
    /* Enter连按只能发出一个完整多行要求。 */ () => expect(createFollowup).toHaveBeenCalledTimes(1),
  );
  expect(vi.mocked(createFollowup).mock.calls[0][1].prompt).toBe('第一行\n第二行');
});

it('运行中输入经独立收件箱接纳，不并发创建新的会话运行', async () => {
  // 活动任务继续执行，新输入在安全边界交付。
  const user = userEvent.setup();
  vi.mocked(getConversation).mockResolvedValue(
    conversation({ can_continue: false, blocked_code: 'run_busy', blocked_reason: '等待执行结束' }),
  );
  show(makeRun({ active: true, phase: 'model' }));
  vi.mocked(sendRuntimeInput).mockResolvedValue({
    id: 'message-next',
    prompt: '下一条要求',
    delivery: 'steer',
    status: 'received',
    created_at: '',
    consumers: {},
    job_id: null,
    error: null,
  });
  await user.type(await screen.findByLabelText('输入消息'), '下一条要求');
  await user.keyboard('{Enter}');
  expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
  await waitFor(
    /* 清空已经确认的正文，不发起新的 Runner。 */ () =>
      expect(screen.getByLabelText('输入消息')).toHaveValue(''),
  );
  expect(sendRuntimeInput).toHaveBeenCalledWith(
    'run-a',
    expect.objectContaining({ prompt: '下一条要求', delivery: 'steer' }),
  );
  expect(createFollowup).not.toHaveBeenCalled();
});

it('回看旧轮只选择详情，消息纯文本输入保持原样', async () => {
  // 用户正文不解析HTML，运行选择通过回调而非整页导航完成。
  const user = userEvent.setup();
  vi.mocked(getConversation).mockResolvedValue(
    conversation({ turns: [{ ...conversation().turns[0], prompt: '<script>hack()</script>' }] }),
  );
  const host = show();
  expect(await screen.findByText('<script>hack()</script>')).toBeInTheDocument();
  expect(document.querySelector('script')).toBeNull();
  await user.click(screen.getByRole('button', { name: '查看第 1 轮详情' }));
  expect(host.onInspect).toHaveBeenCalledWith('run-a', 'result');
  expect(createFollowup).not.toHaveBeenCalled();
});

it('明确拒绝保留输入，核对后重试使用新编号', async () => {
  // 已拒绝请求不会被当成未知执行；修正条件后允许用户主动重新提交。
  const user = userEvent.setup();
  vi.mocked(createFollowup)
    .mockRejectedValueOnce(
      Object.assign(new Error('工作区已变化'), { status: 409, code: 'workspace_snapshot_stale' }),
    )
    .mockResolvedValueOnce(makeJob(makeRun({ run_id: 'run-b' })));
  show();
  await user.type(await screen.findByLabelText('输入消息'), '继续调整');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  expect(await screen.findByText('工作区已变化')).toBeInTheDocument();
  const id = vi.mocked(createFollowup).mock.calls[0][1].request_id;
  expect(screen.getByLabelText('输入消息')).toHaveValue('继续调整');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  await waitFor(
    /* 明确的新提交只在用户第二次点击后发生。 */ () =>
      expect(createFollowup).toHaveBeenCalledTimes(2),
  );
  expect(vi.mocked(createFollowup).mock.calls[1][1].request_id).not.toBe(id);
});

it('丢弃最新工作树后及时禁止发送，保留已编辑草稿', async () => {
  // 两个真实组件共享会话缓存，防止审阅后输入栏继续显示可提交。
  const user = userEvent.setup();
  const reason = '最新一轮工作树已经丢弃，不能继续修改。';
  vi.mocked(getConversation)
    .mockResolvedValueOnce(conversation())
    .mockResolvedValue(
      conversation({
        can_continue: false,
        blocked_code: 'project_already_decided',
        blocked_reason: reason,
      }),
    );
  vi.mocked(reviewRun).mockResolvedValue(makeProject({ status: 'discarded' }));
  show(makeRun({ project: makeProject() }), true);
  await user.type(await screen.findByLabelText('输入消息'), '保留草稿');
  await user.click(screen.getByRole('button', { name: '丢弃工作树' }));
  await user.click(await screen.findByRole('button', { name: '确认丢弃' }));
  expect(await screen.findByText(reason)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
  expect(screen.getByLabelText('输入消息')).toHaveValue('保留草稿');
  expect(createFollowup).not.toHaveBeenCalled();
});

it('证书校验失败在当前会话直接说明原因，历史记录保持真实终态', async () => {
  // 使用服务端原有stop_reason字段，避免只在诊断面板显示技术码。
  const run = makeRun();
  run.result.execution_status = 'failed';
  run.result.stop_reason = 'model_tls_verification';
  const view = conversation();
  Object.assign(view.turns[0], {
    final_answer: null,
    execution_status: 'failed',
    validation_status: 'unverified',
    stop_reason: 'model_tls_verification',
  });
  vi.mocked(getConversation).mockResolvedValue(view);
  show(run);
  expect(
    await screen.findByText('模型服务证书校验失败，本次执行没有最终回答。'),
  ).toBeInTheDocument();
  expect(screen.getByText('模型服务证书校验失败')).toBeInTheDocument();
  expect(createFollowup).not.toHaveBeenCalled();
});

it('尚无子执行时已能打开团队，工作栏统计稳定成员数', async () => {
  const user = userEvent.setup();
  const run = makeRun({ run_id: 'run-a' });
  run.result.subagents = [];
  run.result.team = {
    id: 'team-1',
    title: '前后端',
    revision: 1,
    status: 'active',
    generation: 0,
    stage_run_id: 'stage-1',
    stage_ready: false,
    tasks: [],
    messages: [],
    error: null,
    cleanup_status: 'not_needed',
    members: ['后端', '前端'].map(
      /* 只构造稳定身份，未请求任何成员模型。 */ (name) => ({
        id: name,
        name,
        write_scope: ['.'],
        status: 'idle',
        active_run_id: null,
        task_id: null,
        runs: [],
        summary: '',
        model_turns: 0,
        tool_calls: 0,
        total_tokens: 0,
        usage_complete: true,
      }),
    ),
  };
  const { onInspect } = show(run);
  await user.click(await screen.findByRole('button', { name: /团队.*2/ }));
  expect(onInspect).toHaveBeenCalledWith('run-a', 'agents');
  expect(createFollowup).not.toHaveBeenCalled();
});

it('运行控制在表单外，排队选择改变按钮文案和真实投递意图', async () => {
  // 两种去向同时可见，切换只编辑投递意图。
  const user = userEvent.setup();
  const run = makeRun({ active: true, phase: 'model' });
  vi.mocked(sendRuntimeInput).mockResolvedValue({
    id: 'queued-one',
    prompt: '完成后再补测试',
    delivery: 'next',
    status: 'queued',
    created_at: '',
    consumers: {},
    job_id: null,
    error: null,
  });
  show(run);
  const input = await screen.findByLabelText('输入消息');
  const form = input.closest('form')!;
  expect(within(form).queryByRole('button', { name: '暂停' })).toBeNull();
  expect(screen.getByRole('button', { name: '暂停' })).toBeVisible();
  expect(screen.queryByText('下一轮设置 · 未选择')).toBeNull();
  expect(screen.getByRole('radio', { name: '插入当前任务' })).toBeChecked();
  await user.click(screen.getByRole('radio', { name: '下一轮发送' }));
  expect(sendRuntimeInput).not.toHaveBeenCalled();
  expect(input).toHaveAttribute('placeholder', '当前任务结束后要做什么？');
  expect(screen.getByRole('button', { name: '发送消息' })).toHaveTextContent('排队');
  await user.type(input, '完成后再补测试');
  await user.click(screen.getByRole('button', { name: '发送消息' }));
  await waitFor(
    /* 只检查宿主实际收到的固定载荷。 */ () =>
      expect(sendRuntimeInput).toHaveBeenCalledWith(
        'run-a',
        expect.objectContaining({ prompt: '完成后再补测试', delivery: 'next' }),
      ),
  );
  expect(createFollowup).not.toHaveBeenCalled();
});

it('对话直接展示审批快照，预写文字和回车都不授权，决定仅提交原动作指纹', /* 通过真实发送器核对请求边界。 */ async () => {
  const run = makeRun();
  run.result.execution_status = 'waiting_input';
  run.result.permissions.pending = {
    id: 'pending-edit', source_run_id: run.run_id, fingerprint: 'a'.repeat(64), name: 'edit_file',
    arguments: { old_text: 'return left - right', new_text: 'return left + right' },
    inputs: { target: 'D:/work/math.py' }, workspace: 'D:/work',
    created_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 600, status: 'pending',
    execution_run_id: null,
  };
  vi.mocked(getPermissions).mockResolvedValue({
    state: run.result.permissions, policy: run.config.permission_policy,
    items: [run.result.permissions.pending], total: 1,
  });
  vi.mocked(createFollowup).mockResolvedValue(makeJob(makeRun({ run_id: 'run-b' })));
  const { onConfirmed } = show(run);
  expect(await screen.findByText('return left - right')).toBeVisible();
  expect(screen.getByText('return left + right')).toBeVisible();
  const input = screen.getByLabelText('输入消息');
  fireEvent.change(input, { target: { value: '批准本次动作' } });
  fireEvent.keyDown(input, { key: 'Enter' });
  expect(createFollowup).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '批准本次' }));
  await waitFor(/* 实际确认后仍保留与决定恰好同文的草稿。 */ () => expect(onConfirmed).toHaveBeenCalledOnce());
  expect(input).toHaveValue('批准本次动作');
  expect(createFollowup).toHaveBeenCalledExactlyOnceWith(run.run_id, {
    request_id: expect.any(String), prompt: '批准本次动作',
    action_decision: { action_id: 'pending-edit', fingerprint: 'a'.repeat(64), action: 'approve' },
  });
});

it('下一轮输入重试恢复原去向和载荷，界面后来写入的内容不丢失', /* 刷新后缓存覆盖默认选项。 */ async () => {
  const body = { request_id: 'fixed-message', prompt: '输出结果', delivery: 'next' };
  sessionStorage.setItem('harness-runtime:run-a', JSON.stringify(body));
  show(makeRun({ active: true }));
  const input = await screen.findByLabelText('输入消息');
  expect(screen.getByRole('radio', { name: '下一轮发送' })).toBeChecked();
  expect(screen.getByRole('radio', { name: '插入当前任务' })).toBeDisabled();
  fireEvent.change(input, { target: { value: '新的草稿' } });
  fireEvent.click(screen.getByRole('button', { name: '重试确认' }));
  await waitFor(/* 宿主确认后恢复普通输入模式。 */ () => expect(screen.getByRole('button', { name: '发送消息' })).toBeEnabled());
  expect(sendRuntimeInput).toHaveBeenCalledExactlyOnceWith('run-a', body);
  expect(input).toHaveValue('新的草稿');
});

it('安全暂停过程中禁用再次暂停和发送，仍保留用户草稿', async () => {
  // 宿主收尾期间不能将状态行误当作已暂停或继续接纳输入。
  vi.mocked(getRuntime).mockResolvedValue({
    active: true,
    commands: [],
    state: {
      run_id: 'run-a',
      session_id: 'run-a',
      status: 'pausing',
      messages: [],
      checkpoint: null,
      finished_at: null,
    },
  });
  const user = userEvent.setup();
  show(makeRun({ active: true }));
  expect(await screen.findByText('正在安全暂停…')).toBeVisible();
  await user.type(screen.getByLabelText('输入消息'), '保留这份草稿');
  await user.keyboard('{Enter}'); // 回车与禁用按钮遵循相同的暂停限制。
  expect(screen.getByRole('button', { name: '暂停' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled();
  expect(screen.queryByRole('button', { name: '恢复执行' })).toBeNull();
  expect(sendRuntimeInput).not.toHaveBeenCalled();
});
