import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router';
import { beforeEach, expect, it, vi } from 'vitest';
import { getJob, getJobs, jobAction, recoverJob, resumeQueue, configureQueue } from '../api';
import { makeJob } from '../test/fixtures';
import { JobsPage } from './JobsPage';

vi.mock(
  '../api',
  /* HTTP 替身只提供持久作业快照，页面不调用模型。 */ () => ({
    getJobs: vi.fn(),
    configureQueue: vi.fn(),
    getJob: vi.fn(),
    jobAction: vi.fn(),
    recoverJob: vi.fn(),
    resumeQueue: vi.fn(),
    errorMessage: (error: Error) => error.message,
  }),
);

/** 挂载 path 对应的队列或详情，默认打开队列；返回可查询的 React 界面。 */
function show(path = '/jobs') {
  return render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/jobs/:jobId?" element={<JobsPage />} />
          <Route path="/runs/:runId" element={<h1>会话详情</h1>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(
  /* 每个用例使用独立队列快照。 */ () => {
    vi.resetAllMocks();
    vi.mocked(getJobs).mockResolvedValue({
      paused: true,
      scheduler: {
        max_concurrent_runs: 2,
        active_jobs: [],
        resume_on_start: false,
        paused: true,
        model_limit: 2,
        process_limit: 4,
      },
      items: [
        {
          ...makeJob(),
          id: 'job-a',
          title: '实现 CSV 导入',
          status: 'queued',
          execution_status: null,
        },
      ],
    });
  },
);

it('排队项保持可停止，不提供不存在的 Run 链接', async () => {
  const user = userEvent.setup();
  show();
  expect(await screen.findByText('排队中')).toBeInTheDocument();
  expect(screen.getByText(makeJob().project_label)).toBeInTheDocument();
  expect(screen.queryByRole('link', { name: '查看会话与结果' })).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '停止' }));
  await waitFor(
    /* 取消仅指向已接纳编号。 */ () => expect(jobAction).toHaveBeenCalledWith('job-a', 'cancel'),
  );
});

it('暂停队列只在用户明确点击时恢复', async () => {
  const user = userEvent.setup();
  show();
  await screen.findByText('队列已暂停');
  expect(resumeQueue).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '恢复队列' }));
  await waitFor(/* 不因刷新重复恢复。 */ () => expect(resumeQueue).toHaveBeenCalledOnce());
});

/** 队列入口只查询作业；读回宿主提交时间和作业编号，浏览不改变调度状态。 */
it('从队列标题打开尚未执行的作业并返回列表', async () => {
  const user = userEvent.setup();
  const snapshot = await getJobs();
  const job = { ...snapshot.items[0], created_at: '2026-11-06T09:00:00+08:00' };
  vi.mocked(getJobs).mockResolvedValue({ ...snapshot, items: [job] });
  vi.mocked(getJob).mockResolvedValue(job);
  show();
  await user.click(await screen.findByRole('link', { name: job.title }));
  expect(await screen.findByRole('heading', { name: '作业详情' })).toBeVisible();
  expect(await screen.findByTitle('作业编号')).toHaveTextContent(job.id);
  expect(screen.getByTitle(/^提交于/)).toHaveAttribute('datetime', job.created_at);
  await user.click(screen.getByRole('link', { name: '返回运行队列' }));
  expect(await screen.findByRole('heading', { name: '运行队列' })).toBeVisible();
  expect(jobAction).not.toHaveBeenCalled();
});

it('中断接续在明确点击时提交，断线重试沿用同一编号', async () => {
  const user = userEvent.setup();
  const queue = await getJobs();
  vi.mocked(getJobs).mockResolvedValue({
    ...queue,
    items: [{ ...makeJob(), id: 'source', status: 'needs_review',
      recovery: { state: 'ready', reason: '文件已核对', revision: 'a'.repeat(64),
        recovered_writes: 1, remaining_model_turns: 2, remaining_tool_calls: 3, remaining_seconds: 40 } }],
  });
  vi.mocked(recoverJob).mockRejectedValueOnce(new Error('连接中断')).mockResolvedValue({
    ...makeJob(), id: 'successor', status: 'queued', execution_status: null,
  });
  vi.mocked(getJob).mockResolvedValue({ ...makeJob(), id: 'successor', status: 'queued', execution_status: null });
  show();
  const action = await screen.findByRole('button', { name: '继续中断的运行' });
  expect(recoverJob).not.toHaveBeenCalled();
  await user.click(action);
  await screen.findByText('连接中断');
  await user.click(await screen.findByRole('button', { name: '继续中断的运行' }));
  await screen.findByRole('heading', { name: '作业详情' });
  expect(vi.mocked(recoverJob).mock.calls[0]).toEqual(vi.mocked(recoverJob).mock.calls[1]);
  expect(resumeQueue).not.toHaveBeenCalled();
});

it('失联的集成检查提供进程核对，失联写回只能进入逐文件核对', async () => {
  const user = userEvent.setup();
  vi.mocked(getJobs).mockResolvedValue({
    paused: true,
    scheduler: {
      max_concurrent_runs: 2,
      active_jobs: [],
      resume_on_start: false,
      paused: true,
      model_limit: 2,
      process_limit: 4,
    },
    items: [
      {
        ...makeJob(),
        id: 'check-job',
        kind: 'integration',
        integration_id: 'one',
        status: 'needs_review',
        recovery_kind: 'process',
      },
      {
        ...makeJob(),
        id: 'write-job',
        kind: 'integration',
        integration_id: 'two',
        status: 'needs_review',
        recovery_kind: 'files',
      },
    ],
  });
  show();
  const confirm = await screen.findByRole('button', { name: '确认进程已停止且工作区已核对' });
  expect(screen.getByRole('link', { name: '核对逐文件写回结果' })).toHaveAttribute(
    'href',
    expect.stringContaining('integration=two'),
  );
  await user.click(confirm);
  await waitFor(
    /* 仅解除检查进程阻塞，不跳过写回日志。 */ () =>
      expect(jobAction).toHaveBeenCalledWith('check-job', 'resolve'),
  );
});

it('同时展示独立运行、资源阻塞与启动恢复设置', async () => {
  const user = userEvent.setup();
  vi.mocked(getJobs).mockResolvedValue({
    paused: false,
    scheduler: {
      max_concurrent_runs: 2,
      active_jobs: ['first', 'second'],
      resume_on_start: false,
      paused: false,
      model_limit: 2,
      process_limit: 4,
    },
    items: [
      { ...makeJob(), id: 'first', title: '项目一', status: 'running' },
      { ...makeJob(), id: 'second', title: '项目二', status: 'running' },
      {
        ...makeJob(),
        id: 'third',
        title: '项目一后续',
        status: 'queued',
        blocked_reason: '等待相关项目或共享资源',
        blocked_by: 'first',
      },
    ],
  });
  show();
  expect(await screen.findByRole('heading', { name: /^运行中/ })).toBeInTheDocument();
  expect(screen.getByRole('heading', { name: /^排队/ })).toBeInTheDocument();
  expect(screen.getByRole('link', { name: '查看占用工作' })).toHaveAttribute('href', '/jobs/first');
  await user.click(screen.getByText('队列设置'));
  expect(screen.getByText('运行 2 / 2')).toBeVisible();
  await user.click(screen.getByRole('switch', { name: '启动后继续未开始的队列' }));
  await waitFor(
    /* 切换只保存用户明确偏好，不恢复旧运行。 */ () =>
      expect(configureQueue).toHaveBeenCalledWith(true, expect.anything()),
  );
  expect(resumeQueue).not.toHaveBeenCalled();
});

/** 队列保留没有会话的失败记录，已有会话的结果由原深链接承接。 */
it('启动失败留在折叠记录，已结束的会话退出队列列表', async () => {
  const user = userEvent.setup();
  const snapshot = await getJobs();
  vi.mocked(getJobs).mockResolvedValue({
    ...snapshot,
    items: [
      { ...makeJob(), id: 'failed', title: '初始化失败', status: 'failed', execution_status: null },
      { ...makeJob(), id: 'completed', title: '已经完成的会话', status: 'completed' },
    ],
  });
  show();
  const history = await screen.findByText('启动前记录');
  expect(history.closest('details')).not.toHaveAttribute('open');
  await user.click(history);
  expect(screen.getByText('初始化失败')).toBeVisible();
  expect(screen.queryByText('已经完成的会话')).not.toBeInTheDocument();
});

/** 从自动化或会话打开同一作业，运行建立时跳转，排队时提供停止入口。 */
it('作业深链接在运行建立后进入会话', async () => {
  vi.mocked(getJob).mockResolvedValue({
    ...makeJob(),
    id: 'launched',
    run_id: 'run-launched',
    status: 'running',
    execution_status: 'running',
  });
  show('/jobs/launched');
  expect(await screen.findByRole('heading', { name: '会话详情' })).toBeInTheDocument();
  expect(getJob).toHaveBeenCalledWith('launched');
});

it('停止一项等待清理时仍可停止另一项独立运行', async () => {
  const user = userEvent.setup();
  let finishFirst: (value: ReturnType<typeof makeJob>) => void = () => {}; // 第一项真实响应由测试最后释放。
  const pending = new Promise<ReturnType<typeof makeJob>>(
    /* 暂存首项清理回执，不阻塞另一项。 */ (resolve) => {
      finishFirst = resolve;
    },
  );
  vi.mocked(getJobs).mockResolvedValue({
    paused: false,
    scheduler: {
      max_concurrent_runs: 2,
      active_jobs: ['first', 'second'],
      resume_on_start: false,
      paused: false,
      model_limit: 2,
      process_limit: 4,
    },
    items: [
      { ...makeJob(), id: 'first', title: '任务一', status: 'running' },
      { ...makeJob(), id: 'second', title: '任务二', status: 'running' },
    ],
  });
  vi.mocked(jobAction).mockImplementation(
    /* 每个编号等待各自的后端响应。 */ (id) =>
      id === 'first' ? pending : Promise.resolve({ ...makeJob(), id, status: 'cancelled' }),
  );
  show();
  const first = (await screen.findByText('任务一')).closest('li')!;
  const second = screen.getByText('任务二').closest('li')!;
  await user.click(within(first).getByRole('button', { name: '停止' }));
  expect(within(second).getByRole('button', { name: '停止' })).toBeEnabled();
  await user.click(within(second).getByRole('button', { name: '停止' }));
  expect(jobAction).toHaveBeenCalledWith('first', 'cancel');
  expect(jobAction).toHaveBeenCalledWith('second', 'cancel');
  finishFirst({ ...makeJob(), id: 'first', status: 'cancelled' });
});

it('审阅进化作业返回对应的审阅实验', /* 两类任务共用作业类型，入口需保留策略对象。 */ async () => {
  const snapshot = await getJobs();
  vi.mocked(getJobs).mockResolvedValue({
    ...snapshot,
    // 沿用队列中尚未执行的任务。已完成的运行会自动归回实验页。
    items: [
      { ...snapshot.items[0], kind: 'evaluation', evolution_target: 'review', evolution_id: 'review-id' },
    ],
  });
  show();
  expect(await screen.findByRole('link', { name: '查看实验' })).toHaveAttribute(
    'href', '/evaluations?lab=evolution&kind=review&id=review-id',
  );
});

it('托管失败时停留在作业详情，从回执可以返回原工单', /* 错误信息不能被跳转吞掉。 */ async () => {
  vi.mocked(getJob).mockResolvedValue({
    ...makeJob(), kind: 'forge', id: 'publish', issue_id: 'issue-a', status: 'failed',
    error: '未取得 GitHub 回执', execution_status: 'failed',
  });
  show('/jobs/publish');
  expect(await screen.findByText('未取得 GitHub 回执')).toBeVisible();
  expect(screen.getByRole('link', { name: '查看工单' })).toHaveAttribute(
    'href', '/issues/issue-a#forge-delivery',
  );
});
