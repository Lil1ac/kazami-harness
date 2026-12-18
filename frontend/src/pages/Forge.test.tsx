import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { expect, it, vi } from 'vitest';
import { request } from '../api';
import { ForgeDelivery } from './ForgeDelivery';
import type { Book, Candidate } from './issueBook';
import type { Delivery } from './forge';

vi.mock(
  '../api',
  /* 保留实际表单和路由，仅替换网络。 */ async (original) => ({
    ...(await original<typeof import('../api')>()),
    request: vi.fn(),
  }),
);

/** 渲染给定远端状态 extra，run 为空表示工单详情，否则查看相应的已批准候选。 */
function show(extra: Partial<Delivery>, run?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const book = {
    id: 'i',
    project_id: 'form',
    state: 'active',
    summary: { latest: { run_id: 'r' } },
  } as Book;
  const candidate = { run_id: run, review: { decision: 'approve' } } as Candidate;
  vi.mocked(request)
    .mockReset()
    .mockImplementation(
      /* 只响应约定的读操作、预览和显式评论，出现意外发布时令测试失败。 */ async (path) => {
        if (path === '/api/forge')
          return {
            bindings: [{ enabled: true, project: 'form', repo: 'demo/project', version: 'v' }],
          };
        if (path === '/api/forge/issues/i')
          return {
            checks: [],
            history: [],
            revisions: [],
            transfers: [],
            steps: [],
            publications: [],
            spent: 0,
            ...extra,
          };
        if (path.endsWith('/preview'))
          return {
            id: 'p',
            run: 'r',
            repo: 'demo/project',
            base: 'main',
            base_sha: '12345678',
            branch: 'kazami/i',
            message: '修复',
            title: '修复只读模式',
            body: '核对只读状态',
            fingerprint: 'p1',
          };
        if (path.endsWith('/comment')) return { remote: '20' };
        throw new Error(path);
      },
    );
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ForgeDelivery book={book} run={run ? candidate : undefined} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** 只统计末段为 action 的真实业务请求，忽略查询刷新。 */
function calls(action: string) {
  return vi
    .mocked(request)
    .mock.calls.filter(/* 以动作路径精确匹配。 */ ([url]) => url.endsWith('/' + action));
}

it('编辑草稿使确认失效，必须重新预览', /* 检查按钮和真实请求。 */ async () => {
  show({}, 'r');
  fireEvent.click(await screen.findByRole('button', { name: '预览草稿 PR' }));
  await screen.findByRole('button', { name: '确认推送并创建草稿 PR' });
  fireEvent.change(screen.getByLabelText('PR 标题'), { target: { value: '新的标题' } });
  fireEvent.click(screen.getByRole('button', { name: '重新核对预览' }));
  await waitFor(/* 重新核对尚未授权发布。 */ () => expect(calls('preview')).toHaveLength(2));
  expect(JSON.parse(String(calls('preview')[1][1]?.body))).toMatchObject({
    title: '新的标题',
    run: 'r',
  });
  expect(calls('publish')).toHaveLength(0);
});

it('旧候选只能跳转到对应的 CI 版本，不能启动返修或发布', /* 保留真实来源跳转。 */ async () => {
  show(
    {
      pr: {
        number: 4,
        run: 'r',
        head: 'abcdef',
        ci: '失败',
        state: 'open',
        changed: false,
        eligible: true,
        evidence: 'x',
        gaps: [],
      },
    },
    'old',
  );
  expect(await screen.findByRole('link', { name: '查看对应候选' })).toHaveAttribute(
    'href',
    '/issues/i/review?run=r',
  );
  expect(screen.queryByRole('button', { name: /根据 CI 返修|预览草稿 PR/ })).toBeNull();
});

it('回复 Issue 要单独确认仓库和编号，只发送本次正文', /* 不继承候选发布的批准。 */ async () => {
  show({ source: { number: 128, state: 'open', title: '只读', labels: [] } });
  fireEvent.click(await screen.findByText('回复 Issue'));
  fireEvent.change(screen.getByPlaceholderText('公开评论'), { target: { value: '已复现' } });
  fireEvent.click(screen.getByRole('button', { name: '发送评论' }));
  await screen.findByText('发送至 demo/project #128？');
  expect(calls('comment')).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '确认发送' }));
  await screen.findByText('已发送');
  expect(calls('comment')).toHaveLength(1);
  expect(JSON.parse(String(calls('comment')[0][1]?.body))).toEqual({
    request: expect.any(String),
    version: 'v',
    number: 128,
    text: '已复现',
  });
});

it('中断后再次核对原稿，打开确认框不会推送', /* 对账成功只给出下一步，不隐含确认。 */ async () => {
  const previous = {
    id: 'p',
    run: 'r',
    repo: 'demo/project',
    base: 'main',
    base_sha: '1234',
    branch: 'kazami/i',
    message: '修复',
    title: '修复只读',
    body: '原始验收结果',
    fingerprint: 'key',
    state: 'retry',
    pushed: true,
  };
  show({ publications: [previous] }, 'r');
  fireEvent.click(await screen.findByRole('button', { name: '查看原稿并继续' }));
  await waitFor(
    /* 弹层首次挂载时仍隐藏，等待定位动画结束再检查正文。 */ () =>
      expect(screen.getByText('原始验收结果')).toBeVisible(),
  );
  expect(screen.getByText(/已核对推送结果/)).toBeVisible();
  expect(calls('publish')).toHaveLength(0);
});
