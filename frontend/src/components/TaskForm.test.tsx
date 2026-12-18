import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent, { PointerEventsCheckLevel } from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { beforeEach, expect, it, vi } from 'vitest';
import { ConfigDraftProvider } from '../config';
import { createProject, createRun, openProject, pickProject, understandIssue } from '../api';
import { makeRun, options, projectOption } from '../test/fixtures';
import { makeJob } from '../test/fixtures';
import { TaskForm } from './TaskForm';
import type { LocalProjectOption, OptionsResponse } from '../types';

vi.mock(
  '../api',
  /* 所有目录选择和任务请求只模拟HTTP边界。 */ () => ({
    createRun: vi.fn(),
    understandIssue: vi.fn(),
    createProject: vi.fn(),
    openProject: vi.fn(),
    pickProject: vi.fn(),
    errorMessage: (error: unknown) => (error instanceof Error ? error.message : '操作失败'),
  }),
);
const folder: LocalProjectOption = {
  id: 'mine',
  label: '我的项目',
  path: 'D:/code/我的项目',
  kind: 'workspace',
  available: true,
}; // 个人目录测试来源。
const gitProject: LocalProjectOption = {
  ...projectOption,
  kind: 'project',
  test_argv: [],
  test_command: '',
  branch: 'main',
}; // 可不配置测试的Git项目。

it('新会话可选择同一服务商登记的第二个模型', async () => {
  // 界面选择与请求保持一致，凭据仅用于决定是否可发送。
  const gateway = options.model_providers['custom-fixture'];
  setup({ model_providers: { 'custom-fixture': { ...gateway, models: [...gateway.models, 'vectors', 'new-id'],
    model_kinds: { vectors: 'embedding', 'new-id': 'unknown' } } } });
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '会话模型' }));
  expect(screen.queryByRole('option', { name: /vectors|new-id/ })).not.toBeInTheDocument();
  fireEvent.click(await screen.findByRole('option', { name: '测试网关 · offline-custom' }));
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: '使用第二个模型检查测试项目' } });
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(() => expect(createRun).toHaveBeenCalledWith(expect.objectContaining({
    config: expect.objectContaining({ provider: 'custom-fixture', requested_model: 'offline-custom' }),
  }), expect.anything()));
});

it('空模型目录指向设置页并禁用发送', () => {
  setup({ model_providers: {}, config: { ...options.config, provider: null, requested_model: null } });
  expect(screen.getByRole('link', { name: '前往模型服务' })).toHaveAttribute('href', '/settings#model-services');
  expect(screen.getByRole('button', { name: '开始执行' })).toBeDisabled();
});

it('本机免密服务商可以提交并携带当前端点版本', async () => {
  // 免密连接的凭据状态为 false，仍允许发送，端点版本随请求冻结。
  const version = 'a'.repeat(64);
  setup({ model_providers: { ...options.model_providers, 'custom-local': {
    name: '本机兼容服务', default_model: 'local-model', models: [], base_url: 'http://127.0.0.1:11434/v1',
    version, api_key_env: null, auth: 'none', enabled: true, key_configured: false,
  } } });
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '会话模型' }));
  fireEvent.click(await screen.findByRole('option', { name: '本机兼容服务 · local-model' }));
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: '使用本机模型' } });
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(() => expect(createRun).toHaveBeenCalledWith(expect.objectContaining({
    config: expect.objectContaining({ provider: 'custom-local', requested_model: 'local-model' }),
    model_versions: { 'custom-local': version },
  }), expect.anything()));
});

/** 在真实查询、路由和配置上下文中挂载表单；remember决定是否恢复该项目编号。 */
function setup(extra: Partial<OptionsResponse> = {}, remember = true, busy: string | null = null) {
  const configured: OptionsResponse = { ...options, recent_projects: [folder], ...extra };
  if (remember && configured.recent_projects?.[0])
    localStorage.setItem('harness-selected-project', configured.recent_projects[0].id);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(['options'], configured);
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConfigDraftProvider>
          <TaskForm options={configured} activeRunIds={busy ? [busy] : []} />
        </ConfigDraftProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  // 每个控件仍核对可点击性，减少同一复杂AntD表单的重复样式计算；不放宽断言或超时。
  return Object.assign(
    userEvent.setup({ pointerEventsCheck: PointerEventsCheckLevel.EachTarget }),
    { unmount: view.unmount },
  );
}

beforeEach(
  /* 每例只使用本次公开目录状态，避免前例选择泄漏。 */ () => {
    localStorage.clear();
    sessionStorage.clear();
    vi.resetAllMocks();
    vi.mocked(createRun).mockRejectedValue(
      Object.assign(new Error('离线阻止模型运行'), { status: 400 }),
    );
  },
);

it('普通工单一键提交，澄清完成前不建单，无配置也启用自动返修', async () => {
  // 模拟两次提取，检查用户补充、项目与选择的模型一起送入理解环节。
  setup({ recent_projects: [gitProject] });
  vi.mocked(understandIssue).mockResolvedValueOnce({ draft: null, questions: ['哪个动作后库存有误？'] })
    .mockResolvedValueOnce({ draft: { verification_mode: 'standard', actual: '取消后库存未恢复',
      expected: '恢复库存', steps: '', criteria: [{ id: 'case-1', text: '恢复库存', checks: [] }] }, questions: [] });
  fireEvent.click(screen.getByText('修复工单'));
  fireEvent.click(screen.getByText(/高级设置/));
  expect(screen.getByRole('checkbox', { name: '构建或测试失败自动返修（最多 2 次）' })).toBeChecked();
  const input = screen.getByLabelText('工单原文');
  fireEvent.change(input, { target: { value: '库存有误' } });
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  expect(await screen.findByText('哪个动作后库存有误？')).toBeInTheDocument();
  expect(createRun).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('绑定检查 1')).not.toBeInTheDocument();
  fireEvent.change(input, { target: { value: '库存有误，取消订单后没有恢复' } });
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 仅在模型理解明确后投递一次。 */ () => expect(createRun).toHaveBeenCalledOnce());
  expect(vi.mocked(understandIssue).mock.calls[1][0]).toMatchObject({
    description: '库存有误，取消订单后没有恢复', project_id: gitProject.id,
    verification_mode: 'standard', model: { provider: expect.any(String) },
  });
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({
    execution_mode: 'isolated', config: { auto_repair: true },
    issue: { verification_mode: 'standard', expected: '恢复库存', criteria: [{ checks: [] }] },
  });
});

it('重新提取后出现追问时不会投递旧草稿', async () => {
  // 重新理解发现关键信息不足，旧条件不应绕过追问。
  setup({ recent_projects: [gitProject] });
  vi.mocked(understandIssue)
    .mockResolvedValueOnce({ questions: [], draft: { verification_mode: 'standard', actual: '库存未更新',
      expected: '增加库存', steps: '', criteria: [{ id: 'add', text: '增加库存', checks: [] }] } })
    .mockResolvedValue({ questions: ['是扣减还是返还？'], draft: null });
  fireEvent.click(screen.getByText('修复工单'));
  fireEvent.change(screen.getByLabelText('工单原文'), { target: { value: '库存未更新' } });
  expect(screen.getByRole('button', { name: '智能提取' })).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: '智能提取' }));
  expect(understandIssue).toHaveBeenCalledOnce();
  fireEvent.click(await screen.findByRole('button', { name: '重新提取' }, { timeout: 5000 }));
  expect(await screen.findByText('是扣减还是返还？')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 沿用本次原文重新提取。 */ () => expect(understandIssue).toHaveBeenCalledTimes(3));
  expect(createRun).not.toHaveBeenCalled();
});

it('粘贴工单后逐项绑定登记命令，移除冗余条件后仅提交隔离工作树和检查名', async () => {
  // 只触发 UI 交互，后端提交替身会拒绝实际运行。
  const project = { ...gitProject, issue_commands: { 只读检查: 'python -m pytest tests/test_readonly.py', 编码检查: 'python check_utf8.py' } };
  setup({ recent_projects: [project] });
  const prompt = '实际表现：中文转义\n预期表现：显示中文\n复现步骤：打开后台\n受影响版本：v2.7\n已知约束：保留旧接口\n验收条件：\n1. 可编辑\n2. 只读';
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: prompt } });
  fireEvent.click(screen.getByText('修复工单'));
  vi.mocked(understandIssue).mockResolvedValueOnce({ questions: [], draft: {
    verification_mode: 'strict', actual: '中文转义', expected: '显示中文', steps: '打开后台',
    affected_version: 'v2.7', constraints: '保留旧接口',
    criteria: [{ id: 'case-1', text: '可编辑', checks: [] }, { id: 'case-2', text: '只读', checks: [] }],
  } });
  fireEvent.click(screen.getByText('严格验收'));
  fireEvent.click(screen.getByRole('button', { name: '智能提取' }));
  expect(await screen.findByLabelText('复现步骤')).toHaveValue('打开后台');
  expect(screen.getByLabelText('受影响版本')).toHaveValue('v2.7');
  expect(screen.getByLabelText('已知约束')).toHaveValue('保留旧接口');
  expect(screen.getByText(/不改变提交基线/)).toBeInTheDocument();
  expect(screen.getByLabelText('验收条件 1')).toHaveValue('可编辑');
  expect(screen.getByLabelText('验收条件 2')).toHaveValue('只读');
  expect(screen.getByText('独立工作树')).toBeInTheDocument();
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '绑定检查 2' }));
  fireEvent.click(await screen.findByRole('option', { name: '只读检查' }));
  fireEvent.click(screen.getByRole('option', { name: '编码检查' }));
  fireEvent.click(screen.getByRole('button', { name: '移除条件 1' }));
  fireEvent.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 检查行携带稳定编号，argv 仅由服务端解析。 */ () =>
    expect(createRun).toHaveBeenCalledWith(expect.objectContaining({
      prompt, execution_mode: 'isolated', project_id: project.id,
      issue: { verification_mode: 'strict', actual: '中文转义', expected: '显示中文', steps: '打开后台',
        affected_version: 'v2.7', constraints: '保留旧接口',
        criteria: [{ id: expect.any(String), text: '只读', checks: ['只读检查', '编码检查'] }] },
    }), expect.any(String)));
});

it('未填预期时保持待澄清，打开项目设置后重新挂载可恢复草稿', () => {
  // 不凭空推定预期状态，也不触发未获确认的检查。
  const first = setup({ recent_projects: [gitProject] });
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: '偶尔连接失败' } });
  fireEvent.click(screen.getByText('修复工单'));
  fireEvent.click(screen.getByRole('button', { name: '手动编辑' }));
  expect(screen.getByText('请补充预期表现')).toBeInTheDocument();
  expect(screen.getByLabelText('受影响版本')).toHaveValue('');
  expect(screen.getByLabelText('已知约束')).toHaveValue('');
  expect(screen.getByRole('button', { name: '开始执行' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText('验收条件 1'), { target: { value: '连接成功' } });
  first.unmount();
  setup({ recent_projects: [gitProject] });
  expect(screen.getByLabelText('验收条件 1')).toHaveValue('连接成功');
  expect(createRun).not.toHaveBeenCalled();
});

it('新建项目确认绑定后才能发送，任务只引用登记编号', async () => {
  // 实际打开接口返回后采用真实目录，打开本身不提交任务。
  vi.mocked(pickProject).mockResolvedValue({
    cancelled: false,
    selection: {
      selection_id: 'a'.repeat(32),
      path: folder.path,
      label: folder.label,
      existing_project_id: null,
    },
  });
  vi.mocked(createProject).mockResolvedValue(folder);
  const user = setup({ recent_projects: [] }, false);
  expect(screen.getByRole('button', { name: '开始执行' })).toBeDisabled();
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('分析我的文件');
  await user.click(screen.getByRole('button', { name: '新建项目' }));
  await user.click(screen.getByRole('button', { name: '选择文件夹' }));
  expect(await screen.findByLabelText('项目名称')).toHaveValue(folder.label);
  expect(createProject).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '创建项目' }));
  await waitFor(
    /* 确认创建后才写入绑定。 */ () =>
      expect(createProject).toHaveBeenCalledWith('a'.repeat(32), folder.label),
  );
  await waitFor(
    /* 创建完成且弹窗关闭后允许向新项目发送。 */ () =>
      expect(screen.getByRole('button', { name: '开始执行' })).toBeEnabled(),
  );
  expect(createRun).not.toHaveBeenCalled();
  expect(screen.getByLabelText('任务描述')).toHaveValue('分析我的文件');
  expect(localStorage.getItem('harness-selected-project')).toBe('mine');
  expect(screen.queryByLabelText('执行目录')).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(
    /* 校验实际任务请求只引用登记ID。 */ () => expect(createRun).toHaveBeenCalledOnce(),
  );
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({
    workspace_id: 'mine',
    execution_mode: 'local',
    prompt: '分析我的文件',
    config: {},
  });
  expect(vi.mocked(createRun).mock.calls[0][0]).not.toHaveProperty('path');
});

it('取消原生窗口保留当前项目和任务草稿', async () => {
  // 不把取消误判成清空目录或开始执行。
  vi.mocked(pickProject).mockResolvedValue({ cancelled: true, selection: null });
  const user = setup();
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('保留草稿');
  await user.click(screen.getByRole('button', { name: '新建项目' }));
  await user.click(screen.getByRole('button', { name: '选择文件夹' }));
  await waitFor(/* 等待取消响应完成。 */ () => expect(pickProject).toHaveBeenCalledOnce());
  expect(createProject).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '取消新建项目' }));
  expect(localStorage.getItem('harness-selected-project')).toBe('mine');
  expect(screen.getByLabelText('任务描述')).toHaveValue('保留草稿');
  expect(createRun).not.toHaveBeenCalled();
});

it('首次打开项目失败后显示选择占位并保留任务草稿', async () => {
  // 模拟后端重新核验目录失败，确保下拉框没有把试选的目录当成有效目标。
  vi.mocked(openProject).mockRejectedValue(new Error('无法访问项目目录'));
  const user = setup({ recent_projects: [folder] }, false);
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: '稍后继续' } });
  await user.click(screen.getByRole('combobox', { name: '选择项目' }));
  await user.click(screen.getByText(folder.label, { selector: 'strong' }));
  await screen.findByText('无法访问项目目录');
  const control = screen.getByRole('combobox', { name: '选择项目' }).closest('.project-select');
  expect(control).toHaveTextContent('选择项目');
  expect(control).not.toHaveTextContent(folder.label);
  expect(screen.getByLabelText('任务描述')).toHaveValue('稍后继续');
  expect(screen.getByRole('button', { name: '开始执行' })).toBeDisabled();
  expect(localStorage.getItem('harness-selected-project')).toBeNull();
});

it('选择已有项目保留草稿并重置隔离执行与自动修复授权', async () => {
  // 切换只核验登记编号，发送使用新项目；旧目录的执行选择不能泄漏。
  const other = {
    ...gitProject,
    id: 'other',
    label: '另一个项目',
    path: 'D:/other',
    test_argv: ['python', '-m', 'pytest'],
  };
  vi.mocked(openProject).mockResolvedValue(other);
  const user = setup({
    recent_projects: [{ ...gitProject, test_argv: ['python', '-m', 'pytest'] }, other],
  });
  fireEvent.click(screen.getByText(/高级设置/));
  // 旧项目的执行方式只是前置状态；保留下面切换项目和提交的完整用户交互。
  fireEvent.mouseDown(screen.getByLabelText('执行目录'));
  fireEvent.click(await screen.findByRole('option', { name: '创建独立 Git 工作树' }));
  // 预置旧项目的授权与文字，核心切换和发送仍使用完整用户交互；避免把前置输入耗时混进本例。
  fireEvent.click(screen.getByRole('checkbox', { name: '测试失败自动修复（最多2次）' }));
  fireEvent.change(screen.getByLabelText('任务描述'), { target: { value: '保留切换前的要求' } });
  await user.click(screen.getByRole('combobox', { name: '选择项目' }));
  await user.click(screen.getByText('另一个项目', { selector: 'strong' }));
  await waitFor(
    /* 服务端核验后持久化新项目ID。 */ () =>
      expect(localStorage.getItem('harness-selected-project')).toBe('other'),
  );
  expect(openProject).toHaveBeenCalledWith('other', expect.anything());
  expect(pickProject).not.toHaveBeenCalled();
  expect(screen.getByLabelText('任务描述')).toHaveValue('保留切换前的要求');
  expect(screen.queryByLabelText('提交基线')).not.toBeInTheDocument();
  expect(screen.getByRole('checkbox', { name: '测试失败自动修复（最多2次）' })).not.toBeChecked();
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(
    /* 任务明确提交新项目与原目录模式。 */ () => expect(createRun).toHaveBeenCalledOnce(),
  );
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({
    project_id: 'other',
    execution_mode: 'local',
    config: { provider: 'custom-fixture', requested_model: 'fixture-model', auto_repair: false },
  });
});

it('绑定已有目录时使用已有项目，保存失败保留选择并允许重试', async () => {
  // 原生选择只是草稿；失败后继续用同一凭据重试，避免用户丢失任务要求。
  vi.mocked(pickProject).mockResolvedValue({
    cancelled: false,
    selection: {
      selection_id: 'b'.repeat(32),
      path: folder.path,
      label: folder.label,
      existing_project_id: folder.id,
    },
  });
  vi.mocked(createProject)
    .mockRejectedValueOnce(new Error('登记暂不可写'))
    .mockResolvedValueOnce(folder);
  const user = setup();
  await user.click(screen.getByRole('button', { name: '新建项目' }));
  await user.click(screen.getByRole('button', { name: '选择文件夹' }));
  expect(await screen.findByLabelText('项目名称')).toHaveValue(folder.label);
  await user.click(screen.getByRole('button', { name: '使用已有项目' }));
  expect(await screen.findByText('登记暂不可写')).toBeInTheDocument();
  expect(screen.getByLabelText('绑定文件夹')).toHaveValue(folder.path);
  await user.click(screen.getByRole('button', { name: '使用已有项目' }));
  await waitFor(
    /* 重试成功后解除发送阻塞。 */ () =>
      expect(screen.getByRole('button', { name: '开始执行' })).toBeEnabled(),
  );
  expect(createProject).toHaveBeenCalledTimes(2);
  expect(createRun).not.toHaveBeenCalled();
});

it('恢复文字草稿时不恢复隔离方式，指定项目仍在原目录执行', async () => {
  // 执行位置必须由本次明确动作决定，历史草稿只能恢复文字。
  sessionStorage.setItem(
    'harness-new-task-draft',
    JSON.stringify({
      prompt: '继续修改指定项目',
      execution_mode: 'isolated',
      base_ref: 'main',
    }),
  );
  const user = setup({ recent_projects: [gitProject] });
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(
    /* 以实际请求确认没有被草稿改到独立目录。 */ () => expect(createRun).toHaveBeenCalledOnce(),
  );
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({
    project_id: gitProject.id,
    execution_mode: 'local',
    base_ref: 'HEAD',
  });
});

it('空要求不提交；发送失败后仍保留任务要求', async () => {
  // 防止目录入口改造丢失既有提交校验与草稿。
  const user = setup();
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  expect(await screen.findByText('请描述要完成的任务')).toBeInTheDocument();
  expect(createRun).not.toHaveBeenCalled();
  await user.click(screen.getByText(/高级设置/));
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('清洗CSV');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  expect(await screen.findByText('离线阻止模型运行')).toBeInTheDocument();
  expect(screen.getByLabelText('任务描述')).toHaveValue('清洗CSV');
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({ prompt: '清洗CSV' });
  expect(screen.queryByLabelText('预期产物')).not.toBeInTheDocument();
});

it('隔离Git提交使用用户指定基线，执行方式与来源一并发送', async () => {
  // 基线提交与保存设置各有独立副作用，分别验证，避免一个用例串行过多操作而超时。
  const user = setup({ recent_projects: [gitProject] });
  expect(screen.getByLabelText('执行目录')).toBeVisible();
  await user.click(screen.getByLabelText('执行目录'));
  await user.click(screen.getByRole('option', { name: '创建独立 Git 工作树' }));
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('修复代码');
  await user.click(screen.getByText(gitProject.label, { selector: '.execution-location strong' }));
  await user.click(screen.getByLabelText('提交基线'));
  await user.keyboard('{Control>}a{/Control}');
  await user.paste('main');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 请求仍为受限任务协议。 */ () => expect(createRun).toHaveBeenCalledOnce());
  expect(vi.mocked(createRun).mock.calls[0][0]).toEqual({
    prompt: '修复代码',
    project_id: gitProject.id,
    execution_mode: 'isolated',
    base_ref: 'main',
    model_versions: { 'custom-fixture': 'a'.repeat(64) },
    config: { provider: 'custom-fixture', requested_model: 'fixture-model', auto_repair: false },
  });
});

it('只有已保存的公开项目测试才允许开启自动修复，并随本次请求冻结', async () => {
  // 开关不是全局预算设置，也不能把未保存的命令草稿当成有效测试。
  const user = setup({
    recent_projects: [{ ...gitProject, test_argv: ['python', '-m', 'pytest'] }],
  });
  await user.click(screen.getByText(/高级设置/));
  const checkbox = screen.getByRole('checkbox', { name: '测试失败自动修复（最多2次）' });
  expect(checkbox).not.toBeChecked();
  await user.click(checkbox);
  await user.type(screen.getByLabelText('任务描述'), '修复并重测');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 核对HTTP边界实际携带授权。 */ () => expect(createRun).toHaveBeenCalledOnce());
  expect(vi.mocked(createRun).mock.calls[0][0].config.auto_repair).toBe(true);
});

it('没有已保存测试时自动修复保持禁用', async () => {
  // 填写测试草稿本身不等于登记或执行该命令。
  const user = setup({ recent_projects: [gitProject] });
  await user.click(screen.getByText(/高级设置/));
  expect(screen.getByRole('checkbox', { name: '测试失败自动修复（最多2次）' })).toBeDisabled();
});

it('技能收在高级设置，明确选择与清空仍随实际任务请求提交', async () => {
  // 隐藏高级选项不改变技能预算和选择语义。
  const user = setup({
    skills: [
      {
        name: 'review',
        description: '审阅流程',
        source: '/skills/review/SKILL.md',
        available: true,
      },
    ],
  });
  expect(screen.getByText(/高级设置/).closest('details')).not.toHaveAttribute('open');
  await user.click(screen.getByText(/高级设置/));
  await user.click(screen.getByRole('checkbox', { name: 'review' }));
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('检查实现');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 首次选择进入请求。 */ () => expect(createRun).toHaveBeenCalledOnce());
  expect(vi.mocked(createRun).mock.calls[0][0].config.skills).toEqual(['review']);
  await screen.findByText('离线阻止模型运行');
  await user.click(screen.getByRole('checkbox', { name: 'review' }));
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(/* 清空提交明确的空数组。 */ () => expect(createRun).toHaveBeenCalledTimes(2));
  expect(vi.mocked(createRun).mock.calls[1][0].config.skills).toEqual([]);
});

it('项目不可用时即使有其他运行也禁止发送，仍可编辑要求', async () => {
  // 页面不把不可用的项目状态当成已经启动。
  const user = setup(
    { recent_projects: [{ ...gitProject, available: false, error: '仓库没有提交' }] },
    true,
    'busy',
  );
  expect(screen.getByRole('button', { name: '开始执行' })).toBeDisabled();
  expect(screen.getByText('仓库没有提交')).toBeInTheDocument();
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('稍后执行');
  expect(screen.getByLabelText('任务描述')).toHaveValue('稍后执行');
});

it('配置页往返或刷新重挂载后保留文字，成功接纳前不清空草稿', async () => {
  // 模拟真实路由卸载，确认草稿不随表单实例丢失。
  const user = setup();
  await user.click(screen.getByText(/高级设置/));
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('继续编辑');
  const stored = JSON.parse(sessionStorage.getItem('harness-new-task-draft') || '{}');
  expect(stored).toMatchObject({ prompt: '继续编辑' });
  user.unmount();
  setup();
  expect(screen.getByLabelText('任务描述')).toHaveValue('继续编辑');
});

it('真实接纳任务后清除新任务草稿，下一次打开不会重复填写已发送内容', async () => {
  // 只有服务端成功响应触发清理；失败保留语义由前例覆盖。
  vi.mocked(createRun).mockResolvedValue(makeJob(makeRun()));
  const user = setup();
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('发送后清理');
  expect(sessionStorage.getItem('harness-new-task-draft')).toContain('发送后清理');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(
    /* 接纳后草稿已清理。 */ () =>
      expect(sessionStorage.getItem('harness-new-task-draft')).toBeNull(),
  );
});

it('本机Git项目默认原目录执行，不允许隐藏的旧基线切换到其他代码', async () => {
  // 本机项目发送明确local，用户当前未提交文件应参与执行。
  const user = setup({ recent_projects: [gitProject] });
  expect(screen.getByText('在所选目录执行，文件直接保存到该目录。')).toBeInTheDocument();
  await user.click(screen.getByText(/高级设置/));
  expect(screen.queryByLabelText('提交基线')).not.toBeInTheDocument();
  await user.click(screen.getByLabelText('任务描述'));
  await user.paste('修改我选择的目录');
  await user.click(screen.getByRole('button', { name: '开始执行' }));
  await waitFor(
    /* 核对真实请求含明确的目录执行方式。 */ () => expect(createRun).toHaveBeenCalledOnce(),
  );
  expect(vi.mocked(createRun).mock.calls[0][0]).toMatchObject({
    project_id: gitProject.id,
    execution_mode: 'local',
    base_ref: 'HEAD',
  });
});
