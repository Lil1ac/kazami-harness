import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { expect, it, vi } from 'vitest';
import { request, understandIssue } from '../api';
import { ForgeIntake } from './ForgeIntake';
import { RepositorySettings } from './ForgeSettings';

vi.mock(
  '../api',
  /* 仅替换本地应用的网络边界。 */ async (original) => ({
    ...(await original<typeof import('../api')>()),
    request: vi.fn(),
    understandIssue: vi.fn(),
  }),
);

/** 在无 GitHub 连接的宿主中渲染设置与导入，desktop 默认关闭桌面凭据输入，返回预览回调。 */
function show(desktop = false) {
  const onReport = vi.fn(); // 不触发保存和模型请求。
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(request)
    .mockReset()
    .mockImplementation(
      /* 接受只读列表、绑定与预览。 */ async (url) => {
        if (url === '/api/forge')
          return {
            enabled: false,
            desktop,
            tapd_enabled: true,
            bindings: [],
            accounts: [],
            notices: [],
            pending: [],
            tapd: [
              {
                project: 'form',
                name: '订单',
                workspace_id: '10104801',
                alias: 'team',
                version: 'v1',
              },
            ],
          };
        if (url.endsWith('/tapd')) return {};
        if (url.endsWith('/import'))
          return { source: 'tapd', item_type: 'bug', title: '退款', version: 'v2' };
        throw Error(url);
      },
    );
  render(
    <QueryClientProvider client={cache}>
      <MemoryRouter>
        <RepositorySettings project="form" />
        <ForgeIntake project="form" onReport={onReport} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return onReport;
}

it('独立选择 TAPD 来源，长编号保持完整且预览不运行模型', /* 读取编号时不能丢失精度。 */ async () => {
  const report = show();
  fireEvent.click(await screen.findByRole('button', { name: '导入 TAPD' }));
  const id = '1010104801074085199';
  fireEvent.change(screen.getByLabelText('TAPD 工单链接或编号'), { target: { value: id } });
  fireEvent.click(screen.getByRole('button', { name: '读取工单' }));
  await waitFor(
    /* 预览只交给编辑器。 */ () =>
      expect(report).toHaveBeenCalledWith(
        expect.objectContaining({
          source: 'tapd',
          project: 'form',
          url: id,
          version: 'v2',
        }),
      ),
  );
  const call = vi
    .mocked(request)
    .mock.calls.find(/* 检查来源参数。 */ ([path]) => path.endsWith('/import'));
  expect(JSON.parse(String(call?.[1]?.body))).toEqual({
    source: 'tapd',
    item_type: 'bug',
    url: id,
  });
  expect(understandIssue).not.toHaveBeenCalled();
});

it('桌面设置只提交本次 TAPD 凭据，发出后立即清空', /* 绑定后不从项目查询回填账号密码。 */ async () => {
  show(true);
  fireEvent.click(screen.getByText('TAPD 工单'));
  const user = await screen.findByLabelText('TAPD API 用户');
  const password = screen.getByLabelText('TAPD API 密码');
  fireEvent.change(user, { target: { value: 'fixture' } });
  fireEvent.change(password, { target: { value: 'temporary-password' } });
  fireEvent.click(screen.getByRole('button', { name: '验证并绑定 TAPD' }));
  expect(user).toHaveValue('');
  expect(password).toHaveValue('');
  await waitFor(
    /* 桌面不应将密码和令牌混用。 */ () =>
      expect(request).toHaveBeenCalledWith(
        '/api/forge/projects/form/tapd',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify({
            workspace_id: '10104801',
            alias: 'team',
            username: 'fixture',
            password: 'temporary-password',
          }),
        }),
      ),
  );
});

it('Web 项目设置绑定 TAPD 只发送空间与别名', /* 不向 Web 表单引入密码字段。 */ async () => {
  show();
  fireEvent.click(screen.getByText('TAPD 工单'));
  expect(await screen.findByText(/KAZAMI_TAPD_TEAM_USER/)).toBeInTheDocument();
  expect(screen.queryByLabelText('TAPD API 密码')).toBeNull();
  fireEvent.change(screen.getByLabelText('TAPD 空间编号'), { target: { value: '200001' } });
  fireEvent.click(screen.getByRole('button', { name: '验证并绑定 TAPD' }));
  await waitFor(
    /* 已有绑定更新同一个项目。 */ () =>
      expect(request).toHaveBeenCalledWith(
        '/api/forge/projects/form/tapd',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify({ workspace_id: '200001', alias: 'team' }),
        }),
      ),
  );
});
