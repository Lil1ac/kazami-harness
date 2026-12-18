import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { beforeEach, expect, it, vi } from 'vitest';
import { getRuntime, jobAction, retractRuntimeInput } from '../api';
import type { CommandExecution, RuntimeView } from '../runtimeTypes';
import { RuntimePanel } from './RuntimePanel';

vi.mock(
  '../api',
  /* 仅替换 HTTP，分页、状态和操作仍运行真实组件。 */ () => ({
    getRuntime: vi.fn(),
    jobAction: vi.fn(),
    retractRuntimeInput: vi.fn(),
    dispatchNextInput: vi.fn(),
    errorMessage: /* 错误正文由固定测试异常提供。 */ (error: Error) => error.message,
  }),
);

const command: CommandExecution = {
  id: 'command-a',
  run_id: 'member-run',
  parent_run_id: 'run-a',
  member_id: 'member-a',
  call_id: 'call-a',
  model_turn: 1,
  workspace: 'D:/sample',
  argv: ['python', 'long_test.py'],
  cwd: '.',
  background: true,
  status: 'failed',
  pid: null,
  created_at: '',
  finished_at: null,
  cleanup_status: 'not_needed',
  result: {
    exit_code: 3,
    error_code: 'command_nonzero_exit',
    captured_bytes: 12,
    truncated: false,
  },
}; // 父会话摘要必须定位此失败命令的实际编号。

/** 按只读标记、运行状态与是否正常完成挂载摘要，返回打开输出的记录函数。 */
function show(readOnly = false, active = true, completed = false) {
  const openOutput = vi.fn();
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter>
        <RuntimePanel runId="run-a" active={active} completed={completed} readOnly={readOnly} onOpenOutput={openOutput} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return openOutput;
}

beforeEach(
  /* 每例固定已接收输入和失败命令，不依赖测试运行顺序。 */ () => {
    vi.resetAllMocks();
    const view: RuntimeView = {
      active: true,
      commands: [command],
      state: {
        run_id: 'run-a',
        session_id: 'run-a',
        status: 'running',
        checkpoint: null,
        finished_at: null,
        messages: [
          {
            id: 'message-a',
            prompt: '先不要改数据库',
            delivery: 'steer',
            status: 'received',
            consumers: {},
            created_at: '',
            job_id: null,
            error: null,
          },
        ],
      },
    };
    vi.mocked(getRuntime).mockResolvedValue(view);
    vi.mocked(retractRuntimeInput).mockResolvedValue({
      ...view.state!.messages[0],
      status: 'retracted',
    });
  },
);

it('会话摘要直达失败命令，并保留补充要求的撤回操作', /* 验证同一轮的输出和消息操作。 */ async () => {
  const user = userEvent.setup();
  const openOutput = show();
  await user.click(await screen.findByRole('button', { name: '查看命令错误' }));
  expect(openOutput).toHaveBeenCalledWith('command:command-a');
  expect(screen.getByText('本轮插入')).toBeVisible();
  expect(screen.getByText('已接收，待处理')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '撤回' }));
  expect(retractRuntimeInput).toHaveBeenCalledWith('run-a', 'message-a');
});

it('复核只针对绑定作业，直接展示命令异常', /* 不重新提交旧命令。 */ async () => {
  const user = userEvent.setup();
  const view = await getRuntime('run-a');
  vi.mocked(getRuntime).mockResolvedValue({
    ...view, active: false, cleanup_job_id: 'job-a',
    state: { ...view.state!, status: 'needs_review' },
    commands: [{ ...command, result: { ...command.result!, stderr: 'trace\nModuleNotFoundError: flask_sqlalchemy' } }],
  });
  show(false, false);
  expect(await screen.findByText(/ModuleNotFoundError/)).toBeVisible();
  await user.click(screen.getByRole('button', { name: '重新检查清理状态' }));
  expect(jobAction).toHaveBeenCalledWith('job-a', 'resolve');
});

it('历史和归档保留输出入口与输入回执，隐藏撤回操作', /* 旧消息只读。 */ async () => {
  show(true);
  expect(await screen.findByRole('button', { name: '查看命令错误' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '撤回' })).not.toBeInTheDocument();
  expect(retractRuntimeInput).not.toHaveBeenCalled();
});

it('暂停时不提供派发操作，已冻结作业编号的要求也不可撤回', /* 宿主接纳可能尚未更新到已排队。 */ async () => {
  const view = await getRuntime('run-a');
  const state = view.state!;
  state.status = 'paused';
  state.messages[0].delivery = 'next';
  state.messages[0].job_id = 'reserved';
  show(false, false);
  expect(await screen.findByText('下一轮')).toBeVisible();
  expect(screen.queryByRole('button', { name: '发送下一轮' })).toBeNull();
  expect(screen.queryByRole('button', { name: '撤回' })).toBeNull();
  expect(screen.queryByRole('link', { name: '查看作业' })).toBeNull();
});

it('多条待发送要求共享顺序派发入口，转交历史可展开只读', /* 避免暗示能点击后面的要求插队。 */ async () => {
  const view = await getRuntime('run-a');
  const state = view.state!;
  state.status = 'finished';
  const first = state.messages[0];
  first.delivery = 'next';
  state.messages.push({ ...first, id: 'second', prompt: '下一项' },
    { ...first, id: 'old', prompt: '已携带', status: 'forwarded' });
  show(false, false, true);
  expect(await screen.findByRole('button', { name: '发送下一轮' })).toBeVisible();
  expect(screen.getAllByRole('button', { name: '撤回' })).toHaveLength(2);
  expect(screen.getByText('已携带')).not.toBeVisible();
  await userEvent.setup().click(screen.getByText('1 条要求已转入后续执行'));
  expect(screen.getByText('已携带')).toBeVisible();
});
