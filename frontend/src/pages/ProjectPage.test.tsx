import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent, { PointerEventsCheckLevel } from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { beforeEach, expect, it, vi } from 'vitest';
import { getOptions, renameProject, saveProjectSettings, createRun } from '../api';
import { ConfigDraftProvider } from '../config';
import { options, projectOption } from '../test/fixtures';
import type { LocalProjectOption } from '../types';
import { ProjectPage } from './ProjectPage';
import { RunsPage } from './RunsPage';

vi.mock('../api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api')>()),
  getOptions: vi.fn(),
  getHooks: vi.fn(/* 项目设置的默认扩展列表为空，不访问真实服务。 */ async () => ({ items: [], config_path: '/workspace/.agents/hooks.toml' })),
  saveProjectSettings: vi.fn(),
  renameProject: vi.fn(),
  createRun: vi.fn(),
  getConversations: vi.fn(
    /* 导航与配置均不创建执行记录。 */ async () => ({ items: [], total: 0, active_run_ids: [] }),
  ),
}));

/** 挂载真实的新建、项目页和共享缓存；project 为本次来源，path 默认直接打开项目设置，返回交互驱动器。 */
function setup(
  project: LocalProjectOption = projectOption,
  path = '/projects/' + project.id + '?settings=1',
) {
  const configured = { ...options, recent_projects: [project] };
  vi.mocked(getOptions).mockResolvedValue(configured);
  localStorage.setItem('harness-selected-project', project.id);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(['options'], configured);
  render(
    <QueryClientProvider client={client}>
      <ConfigDraftProvider>
        <MemoryRouter initialEntries={[path]}>
          <Link to="/runs">返回新建</Link>
          <Routes>
            <Route path="/projects/:projectId" element={<ProjectPage />} />
            <Route path="/runs" element={<RunsPage />} />
          </Routes>
        </MemoryRouter>
      </ConfigDraftProvider>
    </QueryClientProvider>,
  );
  return userEvent.setup({ pointerEventsCheck: PointerEventsCheckLevel.EachTarget });
}

beforeEach(
  /* 各用例独立保存草稿和模型调用计数。 */ () => {
    vi.resetAllMocks();
    sessionStorage.clear();
    localStorage.clear();
  },
);

it('从输入区进入项目设置再返回，保留任务草稿且不创建任务', async () => {
  // 路由往返覆盖新入口，配置保存的字段验证由下一例负责。
  setup(projectOption, '/runs');
  fireEvent.change(await screen.findByLabelText('任务描述'), { target: { value: '保留这条任务草稿' } });
  // 同步发出点击，只等待路由目标挂载。避免延后执行的指针事件点击下一条用例中的同名导航。
  fireEvent.click(screen.getByRole('button', { name: projectOption.label }));
  const settings = await screen.findByText('项目设置', { selector: 'a' });
  expect(settings).toBeVisible();
  fireEvent.click(settings);
  expect(await screen.findByLabelText('Python 解释器')).toBeInTheDocument();
  fireEvent.click(screen.getByLabelText('Close', { selector: 'button' }));
  fireEvent.click(screen.getByText('返回新建', { selector: 'a' }));
  expect(await screen.findByLabelText('任务描述')).toHaveValue('保留这条任务草稿');
  expect(saveProjectSettings).not.toHaveBeenCalled();
  expect(createRun).not.toHaveBeenCalled();
}, 30000); // 完整挂载两次输入区和一次抽屉，给 Windows 上的串行 DOM 渲染留出时间。

it('保存 Git 项目测试、解释器、工单检查与检索方式，只更新后续运行配置', async () => {
  // 直接挂载项目设置，避免把路由往返和字段保存串在同一超时窗口。
  vi.mocked(saveProjectSettings).mockResolvedValue({
    ...projectOption,
    python_executable: 'D:/env/python.exe',
    test_command: 'python -m pytest -q',
  });
  setup();
  fireEvent.change(await screen.findByLabelText('Python 解释器'), { target: { value: 'D:/env/python.exe' } });
  fireEvent.change(screen.getByLabelText('项目测试命令'), { target: { value: 'python -m pytest -q' } });
  fireEvent.click(screen.getByText('添加检查'));
  fireEvent.change(screen.getByLabelText('检查名称 1'), { target: { value: ' 首页 ' } });
  fireEvent.change(screen.getByLabelText('检查命令 1'), { target: { value: 'python test_home.py' } });
  fireEvent.mouseDown(screen.getByLabelText('代码检索'));
  fireEvent.click(await screen.findByText('Python 符号与文本检索'));
  fireEvent.click(screen.getByText('保存项目设置'));
  expect(await screen.findByText('项目设置已保存')).toHaveAttribute('role', 'status');
  expect(saveProjectSettings).toHaveBeenCalledWith(
    projectOption.id,
    'python -m pytest -q',
    60,
    'D:/env/python.exe',
    { issue_commands: { 首页: 'python test_home.py' }, search_provider: 'python', issue_auto_repair: false, issue_repeat_limit: 2 },
  );
  expect(createRun).not.toHaveBeenCalled();
});

it('普通目录只保存解释器，保存失败保留输入且允许重试', async () => {
  // 普通目录不能借表单提交 Git 测试命令；后端失败不能伪造保存成功。
  const folder: LocalProjectOption = {
    id: 'plain',
    kind: 'workspace',
    label: '普通目录',
    path: 'D:/plain',
  };
  vi.mocked(saveProjectSettings)
    .mockRejectedValueOnce(new Error('目录暂不可访问'))
    .mockResolvedValueOnce({ ...folder, python_executable: 'D:/env/python.exe' });
  const user = setup(folder);
  expect(screen.queryByLabelText('项目测试命令')).not.toBeInTheDocument();
  await user.click(await screen.findByLabelText('Python 解释器'));
  await user.paste('D:/env/python.exe');
  await user.click(screen.getByRole('button', { name: '保存项目设置' }));
  expect(await screen.findByText('目录暂不可访问')).toBeInTheDocument();
  expect(screen.getByLabelText('Python 解释器')).toHaveValue('D:/env/python.exe');
  await user.click(screen.getByRole('button', { name: '保存项目设置' }));
  await waitFor(
    /* 重试完成后展示真实保存确认。 */ () =>
      expect(screen.getByRole('status')).toHaveTextContent('项目设置已保存'),
  );
  expect(saveProjectSettings).toHaveBeenLastCalledWith('plain', '', 30, 'D:/env/python.exe');
  expect(createRun).not.toHaveBeenCalled();
});

it('项目名称独立保存，项目标题同步更新且绑定文件夹只读', async () => {
  // 名称保存不依赖运行环境表单，也不能借改名改变会话目录。
  const user = setup();
  vi.mocked(renameProject).mockImplementation(
    /* 保存后查询读取同一真实名称，模拟服务端持久化。 */ async () => {
      const updated = { ...projectOption, label: '订单服务' };
      vi.mocked(getOptions).mockResolvedValue({ ...options, recent_projects: [updated] });
      return updated;
    },
  );
  const name = await screen.findByLabelText('项目名称');
  await user.clear(name);
  await user.paste('订单服务');
  expect(screen.getByLabelText('绑定文件夹')).toHaveAttribute('readonly');
  await user.click(screen.getByRole('button', { name: '保存项目名称' }));
  expect(await screen.findByRole('heading', { name: '订单服务' })).toBeInTheDocument();
  expect(renameProject).toHaveBeenCalledWith(projectOption.id, '订单服务');
  expect(saveProjectSettings).not.toHaveBeenCalled();
  expect(createRun).not.toHaveBeenCalled();
});
