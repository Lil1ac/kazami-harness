import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router';
import { expect, it, vi } from 'vitest';
import { getOptions, request, understandIssue } from '../api';
import { makeIssue, options, projectOption } from '../test/fixtures';
import { IssuesPage } from './IssuesPage';
import { CandidateReview, codeLines } from './CandidateReview';
import type { Block, Book } from './issueBook';

vi.mock(
  '../api',
  /* 仅替换同源传输，表单和路由保持真实。 */ async (original) => ({
    ...(await original<typeof import('../api')>()),
    getOptions: vi.fn(),
    request: vi.fn(),
    understandIssue: vi.fn(),
  }),
);

/** 用独立缓存渲染指定 path，不共享上个用例的候选或授权。 */
function show(path: string) {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(getOptions).mockResolvedValue({ ...options, recent_projects: [projectOption] });
  render(
    <QueryClientProvider client={cache}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/issues/:issueId?" element={<IssuesPage />} />
          <Route path="/issues/book-1" element={<span>已进入新工单详情</span>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it('删除行只绑定旧侧，新增行只绑定候选，标头不占行号', /* 对照统一格式补丁。 */ () => {
  const rows = codeLines({
    text: '@@ -4,2 +8,2 @@\n old\n-removed\n+added\n',
    old: 4,
    new: 8,
  } as Block);
  expect(rows.map(/* 比较坐标。 */ (row) => [row.left, row.right])).toEqual([
    [undefined, undefined],
    [4, 8],
    [5, undefined],
    [undefined, 9],
  ]);
});

it('候选页分开展示项目和历史审阅版本，保留原版行段', /* 显示版本时不得重发审阅，点击后仍需外发确认。 */ async () => {
  const book = {
    id: 'issue-a', project_id: 'form', version: 5, base_commit: 'abc1234', revisions: [makeIssue()],
    summary: { title: '显示异常', project_id: 'form', latest: { run_id: 'run' } },
    runs: [{ run_id: 'run', revision: 1, available: true, status: 'completed', review: { checks: [] } }],
    materials: [],
    threads: [{
      id: 'opinion', run_id: 'run', source: '模型', text: '检查遗漏', state: 'resolved',
      path: 'old.py', side: 'old', line: 7, end: 9, replies: [],
    }],
    reviews: [{
      run_id: 'run', at: '2026-12-15', model: 'fixture', elapsed_ms: 100, attempts: 1,
      strategy: { epoch: 1, evolution: 'old', digest: '11111111' }, findings: [{ source: '模型' }],
    }],
  } as unknown as Book;
  const requests: string[] = [];
  vi.mocked(request).mockReset().mockImplementation(/* 只返回指定候选的生效策略。 */ async (url) => {
    requests.push(url);
    if (url === '/api/forge') return { bindings: [], notices: [], pending: [], tapd: [] };
    if (url === '/api/issues/issue-a/candidates/run') return {
      blocks: [], digest: 'patch', strategy: { epoch: 2, evolution: 'current', digest: '22222222' },
    };
    return {};
  });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <CandidateReview book={book} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText('项目策略 V2 · 22222222')).toBeVisible();
  expect(screen.getByText(/项目策略 V1 · 11111111 · fixture/)).toBeVisible();
  expect(screen.getByText('old.py · 原版 7–9 行')).toBeVisible();
  expect(screen.getByText('审阅策略详情')).toHaveAttribute(
    'href', '/evaluations?lab=evolution&kind=review&id=current',
  );
  fireEvent.click(screen.getByText('模型审阅'));
  const endpoint = '/api/issues/issue-a/analysis';
  await waitFor(/* 组件挂载后等待弹窗动画结束。 */ () =>
    expect(screen.getByText('调用模型')).toBeVisible(),
  );
  expect(requests).not.toContain(endpoint);
  fireEvent.click(screen.getByText('调用模型'));
  await waitFor(/* 模型调用只提交候选和工单版本，服务端负责解析策略。 */ () =>
    expect(request).toHaveBeenCalledWith(endpoint, expect.objectContaining({
      method: 'POST', body: JSON.stringify({ run_id: 'run', use_model: true, version: 5 }),
    })),
  );
});

/** 返回普通工单的最小有效提取结果，每次生成全新对象以防前例编辑污染。 */
function understood() {
  return { questions: [], draft: {
    verification_mode: 'standard' as const, actual: '取消订单后库存未恢复', expected: '库存恢复', steps: '',
    criteria: [{ id: 'stock', text: '库存恢复', checks: [] }],
  } };
}

it('同名待办显示各自的项目、来源和链接，审阅分组不重复展示阶段', /* 通知可来自列表其他页。 */ async () => {
  vi.mocked(request).mockReset().mockImplementation(/* 单页只含一张单，待办含两张同名工单。 */ async (path) => {
    if (path === '/api/forge') return {
      bindings: [], pending: [], tapd: [],
      notices: ['128', '129'].map(/* 让同名提醒分别指向自己的候选。 */ number => ({
        id: 'n' + number, issue: 'i' + number, run: 'r' + number, project: 'form',
        title: '修复已结束，待核对', detail: '编辑乱码', source: 'GitHub #' + number,
      })),
    };
    return { items: [{
      id: 'i129', project_id: projectOption.id, title: '编辑乱码', source: 'GitHub #129',
      stage: '待审阅', group: '待我审阅', open: 0, updated_at: '2026-12-16T14:00:00Z',
    }], total: 1, counts: { 待我审阅: 1 } };
  });
  show('/issues?inbox=1');
  for (const number of ['128', '129']) {
    const notice = await screen.findByRole('link', { name: new RegExp('form · GitHub #' + number + '.*修复已结束') });
    expect(notice).toHaveAttribute('href', '/issues/i' + number + '/review?run=r' + number + '#forge-delivery');
  }
  const row = await screen.findByRole('link', { name: /编辑乱码.*GitHub #129/ });
  expect(row).toHaveTextContent('待审阅');
  expect(row).not.toHaveTextContent('待我审阅');
});

/** 打开普通修复弹窗，返回模拟的作业投递记录。首次投递模拟响应丢失，以检验重试的请求身份。 */
async function openQuickIssue() {
  const writes: string[] = []; // 原始请求正文，重复确认必须完全一致。
  vi.mocked(request).mockReset().mockImplementation(/* 只有提交时允许出现一次作业请求。 */ async (url, init) => {
    if (url === '/api/forge') return { bindings: [], notices: [], pending: [], tapd: [] };
    if (!init?.method) return { items: [], total: 0, counts: {} };
    if (url !== '/api/jobs') throw Error(url);
    writes.push(String(init.body));
    if (writes.length === 1) throw Error('未收到回包');
    return { id: 'job-1', issue_id: 'book-1' };
  });
  show('/issues');
  const open = screen.getByRole('button', { name: '新建工单' });
  await waitFor(/* 等待项目目录就绪。 */ () => expect(open).toBeEnabled());
  fireEvent.click(open);
  fireEvent.change(await screen.findByLabelText('工单原文'), { target: { value: '取消订单后库存未恢复' } });
  return writes;
}

it('工单中心用一句话直接投递，回包丢失只核对前次请求', /* 同一请求不再次调用模型。 */ async () => {
  vi.mocked(understandIssue).mockReset().mockResolvedValue(understood());
  const writes = await openQuickIssue();
  expect(screen.queryByLabelText('绑定检查 1')).toBeNull();
  fireEvent.change(screen.getByLabelText('允许交付的路径'), { target: { value: 'lib/\norders.py' } });
  fireEvent.click(screen.getByLabelText('允许在上述范围内提交测试文件'));
  fireEvent.click(screen.getByLabelText('关闭', { selector: 'input' }));
  fireEvent.click(screen.getByRole('button', { name: '开始修复' }));
  const retry = await screen.findByRole('button', { name: '核对上次提交' }, { timeout: 6000 });
  expect(writes).toHaveLength(1);
  expect(JSON.parse(writes[0])).toMatchObject({ request_id: expect.any(String), create: {
    prompt: '取消订单后库存未恢复', project_id: projectOption.id, execution_mode: 'isolated',
    issue: { verification_mode: 'standard', repair_limit: 0, delivery: { paths: ['lib/', 'orders.py'], tests: false }, criteria: [{ checks: [] }] },
  } });
  expect(screen.getByLabelText('工单原文')).toBeDisabled();
  fireEvent.click(retry);
  expect(await screen.findByText('已进入新工单详情')).toBeInTheDocument();
  expect(writes).toEqual([writes[0], writes[0]]);
  expect(understandIssue).toHaveBeenCalledOnce();
});

it('重新提取只替换报告，保留人工限定的路径和返修次数', /* 模型两次都返回默认上限。 */ async () => {
  vi.mocked(understandIssue).mockReset().mockResolvedValue(understood());
  const writes = await openQuickIssue();
  fireEvent.click(screen.getByRole('button', { name: '智能提取' }));
  await screen.findByRole('button', { name: '重新提取' });
  fireEvent.change(screen.getByLabelText('允许交付的路径'), { target: { value: 'orders.py' } });
  fireEvent.click(screen.getByLabelText('1 次', { selector: 'input' }));
  await act(/* 等待第二次只读提取和表单解锁，再触发投递。 */ async () => {
    fireEvent.click(screen.getByRole('button', { name: '重新提取' }));
  });
  expect(screen.getByRole('button', { name: '开始修复' })).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: '开始修复' }));
  await screen.findByRole('button', { name: '核对上次提交' }, { timeout: 6000 });
  expect(understandIssue).toHaveBeenCalledTimes(2);
  expect(JSON.parse(writes[0]).create.issue).toMatchObject({ repair_limit: 1, delivery: { paths: ['orders.py'] } });
});

it('关闭工单中心的提取弹窗后忽略迟到的结果', /* 即使模拟服务不响应取消也不投递。 */ async () => {
  let reply!: (v: ReturnType<typeof understood>) => void; // 模拟用户离开后才完成的模型调用。
  vi.mocked(understandIssue).mockReset().mockImplementation(
    /* 保留受控请求直到测试明确结束等待。 */ async () => new Promise(/* 注入模拟响应。 */ (resolve) => { reply = resolve; }),
  );
  const writes = await openQuickIssue();
  fireEvent.click(screen.getByRole('button', { name: '开始修复' }));
  const signal = vi.mocked(understandIssue).mock.calls[0][1];
  fireEvent.click(screen.getByRole('button', { name: /取\s*消/ }));
  expect(signal.aborted).toBe(true);
  await act(/* 让异步完成回调有机会提交，验证其已失效。 */ async () => { reply(understood()); });
  expect(writes).toHaveLength(0);
});

it('按来源筛选工单，创建前只读取列表', /* 搜索不会调用模型或写入。 */ async () => {
  vi.mocked(request)
    .mockReset()
    .mockImplementation(
      /* 验证筛选条件交给后端，不下载其他页面的完整数据。 */ async (path) => {
        if (path === '/api/forge') return { bindings: [], notices: [], pending: [] };
        const q = new URL(path, 'http://localhost').searchParams.get('q') || '';
        const items = ['版本一', '版本二']
          .map(
            /* 提供两张同名工单。 */ (source, i) => ({
              source,
              title: '只读问题',
              id: 'issue-' + i,
              project_id: projectOption.id,
              stage: '待修复',
              group: '待修复',
              updated_at: '2026-12-11T01:00:00Z',
            }),
          )
          .filter(/* 模拟服务端查询。 */ (item) => item.source.includes(q));
        return { items, total: items.length, counts: { 待修复: items.length } };
      },
    );
  show('/issues');
  expect(await screen.findAllByText('只读问题')).toHaveLength(2);
  fireEvent.change(screen.getByLabelText('搜索工单'), { target: { value: '版本二' } });
  await waitFor(
    /* 等待新的查询结果。 */ () => expect(screen.getAllByText('只读问题')).toHaveLength(1),
  );
  expect(screen.getByRole('link', { name: /版本二/ })).toHaveAttribute(
    'href',
    '/issues/issue-1?q=' + encodeURIComponent('版本二'),
  );
  expect(vi.mocked(request).mock.calls.every(/* 无写操作。 */ ([, init]) => !init?.method)).toBe(
    true,
  );
});

it('开始练习前不发送答题请求，暂停计时隐藏题面', /* 可见时间独立于网络等待。 */ async () => {
  vi.mocked(request)
    .mockReset()
    .mockImplementation(
      /* 计时与正式工单数据隔离。 */ async (url, init) => {
        if (url === '/api/issues') return [];
        return init?.method === 'POST'
          ? {
              id: 'trial',
              arm: 'A',
              prompt: '请核对行为',
              baseline: '保留零',
              blocks: [],
              tests: 'passed',
            }
          : { groups: { A: {}, B: {} }, rows: [] };
      },
    );
  show('/issues?study=1');
  const start = await screen.findByRole('button', { name: '开始练习' });
  expect(request).not.toHaveBeenCalledWith(
    '/api/issue-study',
    expect.objectContaining({ method: 'POST' }),
  );
  fireEvent.click(start);
  await screen.findByText('请核对行为');
  fireEvent.click(screen.getByRole('button', { name: '暂停计时' }));
  await waitFor(
    /* 暂停时不可继续阅读。 */ () => expect(screen.queryByText('请核对行为')).toBeNull(),
  );
});

it('工单助手先让用户澄清目标，再按预览确认续轮', /* 避免原会话被重复启动。 */ async () => {
  const target = { issue_id: 'i2', version: 3, channel: 'followup', run_id: 'r' };
  const items = ['i1', 'i2'].map(/* 两张同号工单。 */ (id) => ({
    id, source: 'bug-1', project_id: id, title: '只读问题', stage: '待返修', latest: null,
  }));
  const writes: Record<string, unknown>[] = [];
  vi.mocked(request).mockReset().mockImplementation(/* 区分预览和正式入队。 */ async (path, init) => {
    if (path === '/api/forge') return { bindings: [], notices: [], pending: [] };
    if (!init?.body) return { items: [], total: 0, counts: {} };
    const body = JSON.parse(String(init.body));
    if (path.endsWith('/preview')) return body.issue_id
      ? { matches: [items[1]], action: 'work', reason: '待返修', target }
      : { matches: items, action: 'clarify', reason: '请选择工单', target: null };
    writes.push(body);
    return { issue_id: 'i2', job_id: 'job', channel: 'followup', run_id: 'new' };
  });
  show('/issues');
  const button = await screen.findByRole('button', { name: '工单助手' });
  await waitFor(/* 等待登记项目加载。 */ () => expect(button).toBeEnabled());
  fireEvent.click(button);
  fireEvent.change(await screen.findByLabelText('工单消息'), { target: { value: '修复 #1' } });
  fireEvent.click(screen.getByText('预览去向'));
  fireEvent.click(await screen.findByRole('button', { name: /选择 i2/ }));
  const confirm = await screen.findByText('确认续修');
  expect(writes).toEqual([]);
  fireEvent.click(confirm);
  expect(await screen.findByRole('link', { name: '查看作业' })).toHaveAttribute('href', '/jobs/job');
  expect(writes).toEqual([expect.objectContaining({
    issue_id: 'i2', target, message: '修复 #1', request_id: expect.any(String),
  })]);
});
