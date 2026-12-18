import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { Lab } from './Lab';
import type { FailureAnalysis, Study } from './evolution';

/** 按 path 打开独立的实验页，read 只处理列明的同源请求。 */
function view(path: string, read: (path: string, init?: RequestInit) => unknown) {
  const api = vi.fn(
    /* 以真正的响应格式经过公共请求层。 */ async (path: string, init?: RequestInit) =>
      Response.json(read(path, init)),
  );
  vi.stubGlobal('fetch', api);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter initialEntries={['/evaluations?lab=' + path]}>
        <Lab />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return api;
}
afterEach(/* 每次恢复当前测试的浏览器环境。 */ () => vi.unstubAllGlobals());

it('回放图表区分零分和缺少有效样本', /* 暂无有效结果的分组保留原始分母，不绘制数值刻度。 */ async () => {
  view(
    'report&id=partial',
    /* 只读固定定位实验，一组结果为零，另一组没有可评分的样本。 */ () => ({
      status: 'completed',
      protocol: { name: '定位报告', mode: 'search', split: 'dev', repeats: 1, groups: [] },
      schedule: [],
      trials: [],
      bindings: {},
      ledger: [],
      seconds: 1,
      summary: {
        groups: [
          { id: 'A', planned: 1, valid: 1, recall: 0 },
          { id: 'B', planned: 1, valid: 0, recall: null },
        ],
        pairs: [{ metric: 'recall', a: 'A', b: 'B', changes: [], valid: 0, planned: 1 }],
        failures: {},
      },
    }),
  );
  expect(await screen.findByLabelText('A 文件 Recall@3')).toHaveAttribute('value', '0');
  expect(screen.queryByLabelText('B 文件 Recall@3')).toBeNull();
  expect(screen.getByText('0/1 有效')).toBeVisible();
});

it('只对当前筛选的版本创建待批准预览', /* 不允许导入开发集以外的版本或提前启动。 */ async () => {
  const data = {
    projects: [],
    studies: [],
    experiments: [],
    cases: ['dev', 'test'].map(
      /* 固定两个分区。 */ (split) => ({
        id: split,
        split,
        project: 'P',
        title: split + '-sample',
        family: split,
        mode: 'search',
        archived: false,
        preflight: { valid: true, reasons: [], facts: {} },
      }),
    ),
  };
  const calls: unknown[] = [];
  view(
    'cases',
    /* 模拟预览保存。 */ (path, init) => {
      if (path === '/api/lab') return data;
      if (path === '/api/lab/experiments') {
        calls.push(JSON.parse(String(init?.body)));
        return { id: 'preview' };
      }
      return {
        status: 'ready',
        protocol: { groups: [], mode: 'search', name: '预览已保存' },
        bindings: {},
        schedule: [],
        trials: [],
        seconds: 0,
        ledger: [],
      };
    },
  );
  fireEvent.click(await screen.findByRole('checkbox', { name: 'dev-sample' }));
  expect(screen.queryByText('test-sample')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '配置实验' }));
  fireEvent.click(screen.getByRole('button', { name: '冻结并预览' }));
  await screen.findByRole('button', { name: '启动实验' });
  expect(calls).toEqual([
    expect.objectContaining({ cases: ['dev'], mode: 'search', split: 'dev' }),
  ]);
});

it('盲评只读取当前分派，提交不带标准答案', /* 参与入口没有部署管理查询。 */ async () => {
  const api = view(
    'read&id=abc',
    /* 提交后恢复状态。 */ (path) =>
      path.endsWith('next')
        ? {
            id: 'one',
            prompt: '保留零值',
            criteria: ['区分空值'],
            checks: {},
            blocks: [{ file: 'form.py', diff: '-a\n+b' }],
          }
        : { saved: true },
  );
  expect(api).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('匿名编号'), { target: { value: 'p1' } });
  fireEvent.click(screen.getByText('开始审阅'));
  fireEvent.change(await screen.findByLabelText('根因和判断依据'), {
    target: { value: '条件缺失' },
  });
  fireEvent.click(screen.getByLabelText('退回'));
  fireEvent.click(screen.getByText('提交并继续'));
  await waitFor(
    /* 只提交一次判断。 */ () =>
      expect(
        api.mock.calls.some(/* 请求类型。 */ ([url]) => url === '/api/lab/responses/one'),
      ).toBe(true),
  );
  expect(api.mock.calls.every(/* 未读取题库。 */ ([url]) => url !== '/api/lab')).toBe(true);
  const answer = JSON.parse(String(api.mock.calls[1][1]?.body));
  expect(answer).toMatchObject({ approve: false, cause: '条件缺失' });
  expect(answer).not.toHaveProperty('defects');
});

it('审阅评测先冻结标注，离线比对不授权模型且保留待判结果', /* 覆盖样本、投递与报告回读。 */ async () => {
  const writes: Record<string, unknown>[] = [];
  const metrics = {
    defects: 1,
    findings: 1,
    location_hits: 1,
    root_hits: 0,
    false_positives: 0,
    false_negatives: 0,
    pending_findings: 1,
    pending_defects: 1,
  };
  const row = {
    path: 'calc.py',
    side: 'after',
    start: 1,
    end: 1,
    result: 'pending',
    text: '遗漏下界',
  };
  const report = {
    id: 'r',
    title: '边界',
    metrics,
    decisions: [],
    findings: [row],
    defects: [row],
    candidate_hash: 'abc',
    sample_id: 's',
  };
  view(
    'review',
    /* 离线传输固定差异和完整报告。 */ (path, init) => {
      if (init?.method === 'POST') {
        writes.push(JSON.parse(String(init.body)));
        return path.endsWith('score') ? report : { id: 's', title: '边界' };
      }
      if (path === '/api/lab')
        return {
          cases: [{ id: 'one', mode: 'validation', title: '边界', project: 'P', version: 1 }],
        };
      if (path.endsWith('review-samples')) return { samples: [], reports: [] };
      if (path.includes('review-reports')) return report;
      return {
        title: '边界',
        revision: 'sealed',
        files: [{ path: 'calc.py', before: 1, after: 1 }],
        diff: [],
        reference: [],
      };
    },
  );
  fireEvent.change(await screen.findByLabelText('评测题目'), { target: { value: 'one' } });
  fireEvent.click(await screen.findByText('添加缺陷'));
  fireEvent.change(screen.getByLabelText('根因 1'), { target: { value: '遗漏下界' } });
  expect(screen.getByText('冻结标注')).toBeDisabled();
  fireEvent.click(screen.getByLabelText('已核对全部缺陷'));
  fireEvent.click(screen.getByText('冻结标注'));
  fireEvent.click(await screen.findByText('添加意见'));
  fireEvent.change(screen.getByLabelText('审阅意见 1'), { target: { value: '遗漏下界' } });
  fireEvent.click(screen.getByLabelText('独立模型复核根因'));
  expect(screen.getByText('开始评分')).toBeDisabled();
  fireEvent.click(screen.getByLabelText('独立模型复核根因'));
  fireEvent.click(screen.getByText('开始评分'));
  expect(await screen.findByText('待判缺陷')).toBeVisible();
  expect(writes).toEqual([
    expect.objectContaining({ case_id: 'one', revision: 'sealed', reviewed: true }),
    expect.objectContaining({
      findings: [expect.objectContaining({ path: 'calc.py' })],
      judge: false,
      confirmed: false,
    }),
  ]);
});

it('审阅断线沿用请求号，新一轮调用须再次确认', /* 点击新建只清理旧确认，核对原请求不会改号。 */ async () => {
  const attempts: string[] = [];
  const policies: string[] = [];
  view(
    'review',
    /* 模拟提交审阅后连接中断的结果不明场景。 */ (url, init) => {
      if (url === '/api/lab')
        return {
          cases: [{ id: 'one', mode: 'validation', title: '边界', project: 'P', version: 1 }],
        };
      if (url.endsWith('review-samples'))
        return {
          samples: [{ id: 's', case_id: 'one', updated: '2026-12-12', count: 1 }],
          reports: [],
        };
      if (url.endsWith('/score')) {
        attempts.push(JSON.parse(String(init?.body)).request_id);
        policies.push(JSON.parse(String(init?.body)).policy);
        throw new Error('临时断开');
      }
      return {
        title: '边界',
        revision: 'sealed',
        files: [{ path: 'calc.py', before: 1, after: 1 }],
        diff: [],
        reference: [],
      };
    },
  );
  fireEvent.change(await screen.findByLabelText('评测题目'), { target: { value: 'one' } });
  fireEvent.change(await screen.findByLabelText('标注版本'), { target: { value: 's' } });
  fireEvent.click(screen.getByLabelText('让模型独立审阅候选'));
  fireEvent.click(screen.getByLabelText(/确认向配置的模型发送/));
  fireEvent.change(screen.getByLabelText('审阅策略'), {target:{value:'baseline'}});
  expect(screen.getByText('开始评分')).toBeDisabled();
  fireEvent.click(screen.getByLabelText(/确认向配置的模型发送/));
  fireEvent.click(screen.getByText('开始评分'));
  fireEvent.click(await screen.findByText('重试原请求'));
  fireEvent.click(await screen.findByText('新建评分请求'));
  expect(policies).toEqual(['baseline','baseline']);
  expect(attempts).toHaveLength(2);
  expect(attempts[0]).toBe(attempts[1]);
  expect(screen.getByText('开始评分')).toBeDisabled();
  fireEvent.click(screen.getByLabelText(/确认向配置的模型发送/));
  fireEvent.click(screen.getByText('开始评分'));
  expect(await screen.findByText('重试原请求')).toBeEnabled();
  expect(attempts[2]).not.toBe(attempts[0]);
});

it('从已判定的开发报告建组，经确认启动，逐题核查后启用和回滚', /* 使用同一任务的版本化接口验证所有页面操作。 */ async () => {
  const samples = ['开发异常', '开发正常', '留出异常', '留出正常', '已用留出'].map(
    /* 开发、独立和禁止重用的题。 */ (title, i) => ({
      id: 's' + i, project: 'P', title, positive: i % 2 === 0, split: i < 2 ? 'dev' : 'test', used: i === 4,
    }),
  );
  const metrics = { defects: 1, findings: 0, root_hits: 0, location_hits: 0,
    false_negatives: 1, false_positives: 0, pending_findings: 0, pending_defects: 0 };
  const report = { id: 'report', sample_id: 's0', sample:'s0', title:'漏检工单', split:'dev', project:'P', metrics,
    updated:'2026-12-14', signals:[{reason:'漏报'}], candidate_hash:'abc', decisions:[], findings:[], defects:[] };
  const writes: Record<string, unknown>[] = [];
  const counts = { ...metrics, negatives:1, positives:1, tokens:400, calls:4, elapsed_ms:500, cost:null,
    f1:0, precision:0, recall:0, location_f1:0, missed_rate:1, false_alarm:0 };
  const comparison = { families:2, pairs:[{ title:'留出异常', repeat:0, baseline:{slot:'left',metrics,signals:['漏报']},
    candidate:{slot:'right', metrics:{...metrics,root_hits:1,false_negatives:0}, signals:[]} }], delta:1, interval:[0,1],
    totals:{baseline:counts,candidate:{...counts, f1:1, precision:1, recall:1, location_f1:1, missed_rate:0}} };
  let status = 'ready';
  const api = view('review&id=report', /* 模拟后端保存的分区、逐题证据和启用版本。 */ (url, init) => {
    if (url.endsWith('/review-reports/report')) return report;
    if (url.endsWith('/trials/right')) return { ...report, findings:[
      {path:'calc.py',side:'after',start:2,end:2,text:'遗漏限制',result:'hit'}] };
    if (url.includes('/impact?')) return {items:[],more:false};
    if (url.endsWith('/review-evolutions') && !init?.body) return {samples, reports:[report],items:[]};
    if (init?.body) {
      const body = JSON.parse(String(init.body));
      writes.push(body);
      if (body.action === 'start') status = 'completed';
      if (body.action === 'activate') status = 'active';
      if (body.action === 'rollback') status = 'rolled_back';
    }
    return {
      id:'task', target:'review', version:writes.length, digest:'fixed', status, project:'P',
      eligible:status === 'completed', best:1, rounds:[], current_epoch:0,
      plan:{ epoch:0, engine:{model:'mock', provider:'local'}, config:writes[0], analysis:{families:1,clusters:[]},
        baseline:{ dimensions:['regression'], reasoning:[] },
        bindings:Object.fromEntries(samples.map(/* 按编号检索原题。 */ s => [s.id,s])) },
      final:status === 'ready' ? null : {status:'accepted',comparison},
    };
  });
  fireEvent.click(await screen.findByText('基于本次结果进化'));
  expect(await screen.findByLabelText(/开发异常/)).toBeChecked();
  expect(screen.getByLabelText(/已用留出/)).toBeDisabled();
  fireEvent.click(screen.getByText('生成方案预览'));
  expect(screen.getByRole('alert')).toHaveTextContent('开发集和留出集');
  expect(writes).toHaveLength(0);
  for (const name of [/开发正常/,/留出异常/,/留出正常/]) fireEvent.click(screen.getByLabelText(name));
  fireEvent.click(screen.getByText('生成方案预览'));
  expect(await screen.findByText('开始进化')).toBeDisabled();
  expect(writes).toEqual([expect.objectContaining({reports:['report'],dev_cases:['s0','s1'],test_cases:['s2','s3']})]);
  fireEvent.click(screen.getByLabelText(/确认按上述预算/));
  fireEvent.click(screen.getByText('开始进化'));
  expect(await screen.findByText('启用审阅策略')).toBeDisabled();
  expect(writes[1]).toMatchObject({action:'start', confirmed:true, digest:'fixed', version:1});
  expect(screen.getByText(/无法证明稳定提升/)).toBeVisible();
  expect(api.mock.calls.some(/* 折叠时不请求原始证据。 */ ([url]) => url.includes('/trials/'))).toBe(false);
  fireEvent.click(screen.getByText(/逐题核对/));
  fireEvent.click(screen.getByText(/候选 · 命中 1/));
  expect(await screen.findByText(/遗漏限制/)).toBeVisible();
  fireEvent.change(screen.getByLabelText('决定依据'), {target:{value:'已核对'}});
  fireEvent.click(screen.getByText('启用审阅策略'));
  expect(await screen.findByText('回滚到上一版')).toBeDisabled();
  expect(await screen.findByText('尚无可见的审阅回执。')).toBeVisible();
  fireEvent.change(screen.getByLabelText('决定依据'), {target:{value:'恢复'}});
  fireEvent.click(screen.getByText('回滚到上一版'));
  expect(await screen.findByText(/P · 已回滚/)).toBeVisible();
  expect(writes[3]).toMatchObject({action:'rollback', version:3, note:'恢复'});
});

/** 原工单的两次失败来自同题，不能形成跨题族的簇。 */
const trace = {
  result: '未交付',
  requests: 3,
  tools: 6,
  writes: 1,
  first_request_after_write: 2,
  max_lookup_failures: 0,
  max_reads_after_write: 3,
  last_remaining_tools: null,
};
const initial: FailureAnalysis = {
  method: 'complete-link-v1',
  threshold: 0.3,
  runs: 3,
  failed: 2,
  unassigned: 2,
  singles: ['first', 'second'],
  clusters: [],
  target: null,
  representatives: { first: trace, second: { ...trace, last_remaining_tools: 0 } },
  origins: { first: { batch_id: null }, second: { batch_id: null }, ok: { batch_id: null } },
};

/** 返回内存中的自进化预览，用 status 切换已完成或已启用状态，避免真实调用。 */
function preview(status = 'ready') {
  return {
    id: 'e',
    version: 1,
    status,
    project: '表单',
    current_epoch: 0,
    digest: 'frozen',
    stage: 'generate',
    plan: {
      analysis: initial,
      config: {
        source: { issue_id: 'x' },
        dev_cases: ['dev'],
        test_cases: ['test'],
        rounds: 2,
        patience: 2,
        repeats: 1,
        max_model_calls: 32,
        max_known_tokens: 5000,
        max_seconds: 120,
        max_cost_cents: null,
        max_cost_credits: null,
      },
      project: '表单',
      engine: { provider: 'local', model: '模拟服务' },
      workspace: 'bound',
      epoch: 0,
      bindings: { dev: { dev: { title: '开发原题' } }, test: { test: { title: '留出原题' } } },
    },
    usage: { calls: 0, generated: 0, tokens: 0, seconds: 0, pending: 0, cost: null, unit: null },
    rounds: [],
    history: [],
    eligible: false,
    best: 0,
  };
}

it('从工单直达后只能联合选择同项目来源，核对信号不自动执行', /* 仅接口夹具，不启动任何试验。 */ async () => {
  const api = view('evolution&issue=x', /* 不给跨项目的联合核验请求提供任何回执。 */ url => {
    if (url === '/api/lab') return { cases: [] };
    if (url.endsWith('/evolutions')) return { batches: [], items: [], issues: [
      { id: 'x', project: 'shop', title: '库存没有恢复' },
      { id: 'y', project: 'shop', title: '重复退货' },
      { id: 'z', project: 'billing', title: '退款延迟' },
    ] };
    if (url.includes('/sources/issue/x')) return {
      project: 'shop', analysis: initial, dev_cases: [], test_cases: [], conflicts: {},
      proof: url, sources: [{ issue_id: 'x', failed: 1, signals: ['项目回归失败'] },
        ...(url.endsWith('?related=y') ? [{ issue_id: 'y', failed: 1, signals: ['人工退回·验收遗漏'] }] : [])],
    };
    throw Error(url);
  });
  expect(await screen.findByText(/1 条失败 · 项目回归失败/)).toBeInTheDocument();
  fireEvent.click(screen.getByText(/联合复盘 · 已选/));
  expect(screen.queryByRole('checkbox', { name: /退款延迟/ })).toBeNull();
  fireEvent.click(screen.getByRole('checkbox', { name: /重复退货/ }));
  expect(await screen.findByText(/1 条失败 · 人工退回·验收遗漏/)).toBeInTheDocument();
  expect(api.mock.calls.every(/* 预览不能启动执行。 */ call => !call[1]?.method || call[1]?.method === 'GET')).toBe(true);
});

it('策略记录中未知触发轮次单独显示，实际请求可定位', /* 用内存数据验证执行事件和签发信息分开。 */ async () => {
  view('evolution&id=e', /* 没有启用动作，只有签发过的历史快照。 */ url => {
    if (url.includes('/impact?')) return { more: false, offset: 0, items: [
      { issue: 'a', run: 'one', epoch: 2, status: 'completed', adopted: true, decision: 'approve',
        feedback: { calls: 4, triggered: 1, kind: 'success', tokens: null, tags: [] } },
      { issue: 'b', run: 'two', epoch: 2, status: 'queued', adopted: false, decision: null, feedback: null },
    ] };
    return { ...preview('rolled_back'), active_digest: 'fixed' };
  });
  expect(await screen.findByText(/本页签发 2 轮，已核对 1 轮，其中 1 轮实际触发/)).toBeVisible();
  expect(screen.getByText(/触发情况未知/)).toBeVisible();
  expect(screen.getByRole('link', { name: '使用 1 / 4 次' })).toHaveAttribute('href', '/runs/one');
});

it('核对来源后隔离开发和留出题，冻结与付费启动分开', /* 切换计价单位不能沿用旧金额。 */ async () => {
  const sent: unknown[] = [];
  view(
    'evolution',
    /* 题库混有重复和跨项目的样本，来源只授权其中一部分。 */ (url, init) => {
      if (url === '/api/lab')
        return {
          cases: ['dev', 'test', 'duplicate', 'other'].map(
            /* 同名来源的不同分类。 */ (id) => ({
              id,
              split: id === 'dev' ? 'dev' : 'test',
              title: id + ' 样本',
              project: '表单',
              mode: 'validation',
              preflight: { valid: true, reasons: [] },
            }),
          ),
        };
      if (init?.method === 'POST') {
        sent.push(JSON.parse(String(init.body)));
        return preview();
      }
      if (url.endsWith('/sources/issue/x'))
        return {
          project: '表单',
          analysis: initial,
          dev_cases: ['dev'],
          test_cases: ['test', 'duplicate'],
          conflicts: { dev: ['duplicate'] },
        };
      if (url.endsWith('/evolutions/e')) return preview();
      return {
        items: [],
        batches: [],
        issues: [{ id: 'x', title: '显示异常', project: '表单' }],
        study: null,
      };
    },
  );
  fireEvent.change(await screen.findByLabelText('复盘来源'), { target: { value: 'issue/x' } });
  fireEvent.click(await screen.findByText(/2 条失败轨迹 · 0 簇 · 2 条未归组/));
  expect(await screen.findByRole('link', { name: '查看轨迹 first' })).toHaveAttribute(
    'href',
    '/runs/first',
  );
  expect(screen.getByText('末次请求剩余工具额度 未知')).toBeVisible();
  expect(screen.getByText('末次请求剩余工具额度 0 次')).toBeVisible();
  fireEvent.click(await screen.findByLabelText(/duplicate 样本/));
  fireEvent.click(screen.getByLabelText(/dev 样本/));
  expect(screen.queryByText('duplicate 样本')).not.toBeInTheDocument();
  expect(screen.queryByText('other 样本')).not.toBeInTheDocument();
  expect(screen.getByText('生成方案预览')).toBeDisabled();
  fireEvent.click(screen.getByLabelText(/test 样本/));
  const unit = screen.getByLabelText('计费单位');
  expect(screen.getByLabelText('总金额上限')).toBeDisabled();
  fireEvent.change(unit, { target: { value: 'credits' } });
  fireEvent.change(screen.getByLabelText('总金额上限'), { target: { value: '25' } });
  fireEvent.change(unit, { target: { value: 'cents' } });
  expect(screen.getByLabelText('总金额上限')).toHaveValue(null);
  fireEvent.change(screen.getByLabelText('总金额上限'), { target: { value: '9' } });
  fireEvent.click(screen.getByText('生成方案预览'));
  const start = await screen.findByRole('button', { name: '开始进化' });
  expect(screen.getByRole('link', { name: '查看来源工单' })).toHaveAttribute(
    'href',
    '/evaluations?lab=history&issue=x&project=' + encodeURIComponent('表单'),
  );
  expect(sent).toEqual([
    expect.objectContaining({
      source: { issue_id: 'x' },
      dev_cases: ['dev'],
      test_cases: ['test'],
      max_cost_cents: 9,
      max_cost_credits: null,
    }),
  ]);
  expect(start).toBeDisabled();
  expect(screen.getByText(/每代提议最多自动纠错一次/)).toBeVisible();
  fireEvent.click(screen.getByLabelText(/同意在此预算内/));
  fireEvent.click(start);
  await waitFor(
    /* 仅明确同意后发送启动操作。 */ () =>
      expect(sent[1]).toEqual({
        action: 'start',
        digest: 'frozen',
        version: 1,
        confirmed: true,
        note: '',
      }),
  );
});

it('来源批次能回到完整报告或单次试验', /* 选择开发集实验只加载匿名摘要，展开操作不启动评测。 */ async () => {
  const api = view(
    'evolution',
    /* 只允许读取用于选择来源的数据。 */ (url) => {
      if (url === '/api/lab') return { cases: [] };
      if (url === '/api/lab/evolutions')
        return {
          items: [],
          issues: [],
          batches: [{ id: 'dev', name: '首轮', project: '表单' }],
          study: null,
        };
      if (url === '/api/lab/evolutions/sources/batch/dev')
        return {
          project: '表单',
          dev_cases: [],
          test_cases: [],
          conflicts: {},
          analysis: {
            ...initial,
            origins: {
              first: { batch_id: 'dev' },
              second: { batch_id: 'dev' },
              ok: { batch_id: 'dev' },
            },
          },
        };
      throw new Error(url);
    },
  );
  fireEvent.change(await screen.findByLabelText('复盘来源'), { target: { value: 'batch/dev' } });
  expect(await screen.findByText('查看来源实验')).toHaveAttribute(
    'href',
    '/evaluations?lab=report&id=dev',
  );
  fireEvent.click(screen.getByText(/2 条失败轨迹 · 0 簇/));
  expect(await screen.findByRole('link', { name: '查看轨迹 second' })).toHaveAttribute(
    'href',
    '/evaluations?lab=report&id=dev&trial=second',
  );
  expect(api).toHaveBeenCalledTimes(3);
});

it('用真实父代展示策略变化且独立验收失败只能拒绝', /* 最新提议即使通过开发集也不能自动启用。 */ async () => {
  const writes: unknown[] = [];
  const strategy = {
    trigger: { event: 'after_write', count: 1, remaining_tools: 5 },
    steps: [{ action: 'read_only', text: '改后复查' }],
  };
  const item = {
    ...preview('completed'),
    best: 1,
    rounds: [
      {
        number: 1,
        parent: 0,
        status: 'kept',
        diagnostics: [
          { code: 'invalid_schema', fields: ['strategy.trigger.event', 'strategy.steps.0.text'] },
          { code: 'ok', fields: [] },
        ],
        analysis: initial,
        replay: {
          runs: 3,
          failed: 2,
          failed_hits: 2,
          other_hits: 0,
          target_hits: 0,
          target_runs: 0,
        },
        proposal: { name: '核对', hypothesis: '避免遗漏', strategy },
        batch_id: 'dev',
      },
      {
        number: 2,
        parent: 1,
        status: 'discarded',
        reason: '与已有策略重复。',
        diagnostics: [{ code: 'ok', fields: [] }],
        proposal: null,
        analysis: initial,
        replay: null,
      },
    ],
    final: { batch_id: 'final' },
    comparison: { eligible: false, reasons: ['完整交付数没有增加。'], totals: {}, pairs: [] },
  };
  view(
    'evolution&id=e',
    /* 记录拒绝的版本和理由。 */ (_, init) => {
      if (init?.method === 'POST') writes.push(JSON.parse(String(init.body)));
      return item;
    },
  );
  expect(await screen.findByText('完整交付数没有增加。')).toBeVisible();
  expect(screen.getByText('成功轨迹触发 0 / 1')).toBeVisible();
  expect(screen.queryByText(/目标簇命中/)).toBeNull();
  expect(screen.getByText('与已有策略重复。')).toBeVisible();
  expect(
    screen.getByText(
      '首次提议字段校验失败（strategy.trigger.event、strategy.steps.0.text），纠错后校验通过',
    ),
  ).toBeVisible();
  expect(screen.queryByText('首次提议校验通过')).toBeNull();
  expect(screen.getByRole('link', { name: '验收报告' })).toHaveAttribute(
    'href',
    '/evaluations?lab=report&id=final',
  );
  expect(screen.queryByRole('button', { name: '启用策略' })).toBeNull();
  fireEvent.change(screen.getByLabelText('决定依据'), { target: { value: '没有提升' } });
  fireEvent.click(screen.getByText('拒绝'));
  await waitFor(
    /* 不触发新的配对。 */ () =>
      expect(writes).toEqual([
        expect.objectContaining({ action: 'reject', version: 1, note: '没有提升' }),
      ]),
  );
});

it('暂停在纠错前时只展示首次诊断', /* 初筛之前也可追踪失败，不能把未发出的请求算成纠错失败。 */ async () => {
  view(
    'evolution&id=e',
    /* 已结算提议仍在草稿阶段。 */ () => ({
      ...preview('paused'),
      draft: { diagnostics: [{ code: 'invalid_json', fields: [] }] },
    }),
  );
  expect(await screen.findByText(/第 1 代.*纠错尚未完成/)).toBeVisible();
  expect(screen.getByText('首次提议返回的 JSON 格式错误')).toBeVisible();
  expect(screen.queryByText(/纠错后/)).toBeNull();
});

it('纠错仍无效时保留两次诊断和提前结束原因', /* 没有有效策略就没有留出结果和启用入口。 */ async () => {
  view(
    'evolution&id=e',
    /* 输入诊断只有白名单字段，原始响应未写入提议。 */ () => ({
      ...preview('completed'),
      reason: '开发集没有可保留的策略，未使用留出题。',
      rounds: [
        {
          number: 1,
          parent: 0,
          status: 'discarded',
          analysis: initial,
          proposal: null,
          diagnostics: [
            { code: 'invalid_schema', fields: ['strategy.steps.1.action'] },
            { code: 'truncated', fields: [] },
          ],
        },
      ],
    }),
  );
  expect(await screen.findByText('开发集没有可保留的策略，未使用留出题。')).toBeVisible();
  expect(
    screen.getByText('首次提议字段校验失败（strategy.steps.1.action），纠错后输出被截断'),
  ).toBeVisible();
  expect(screen.queryByText('独立验收')).toBeNull();
  expect(screen.queryByRole('button', { name: '启用策略' })).toBeNull();
});

it('按当代失败分布回看目标簇，代表轨迹直达原开发批次', /* 同一簇可含真实工单与开发配对的运行。 */ async () => {
  const analysis: FailureAnalysis = {
    method: 'complete-link-v1',
    threshold: 0.3,
    runs: 5,
    failed: 3,
    unassigned: 1,
    singles: ['second'],
    target: 'C1',
    clusters: [
      {
        id: 'C1',
        label: '连续定位失败',
        count: 2,
        families: 2,
        losses: 1,
        loss_families: 1,
        triggered: 1,
        representative: 'trial',
        members: ['trial', 'first'],
      },
    ],
    representatives: { trial: { ...trace, max_lookup_failures: 3 }, second: trace },
    origins: { ...initial.origins, trial: { batch_id: 'dev' }, passed: { batch_id: 'dev' } },
  };
  view(
    'evolution&id=e',
    /* 除目录中的批次与代表轨迹外，禁止自动加载同簇其他详情。 */ (url) => {
      if (url === '/api/lab/evolutions/e')
        return {
          ...preview('completed'),
          rounds: [
            {
              number: 1,
              parent: 0,
              status: 'discarded',
              analysis: initial,
              batch_id: 'dev',
              diagnostics: [{ code: 'ok', fields: [] }],
            },
            {
              number: 2,
              parent: 0,
              status: 'discarded',
              analysis,
              batch_id: 'later',
              diagnostics: [{ code: 'ok', fields: [] }],
              replay: {
                runs: 5,
                failed: 3,
                failed_hits: 2,
                other_hits: 1,
                target_hits: 1,
                target_runs: 2,
              },
              feedback: {
                totals: { baseline: { delivery: 1 }, candidate: { delivery: 1 } },
                triggered: 3,
                improved: 0,
                losses: 0,
              },
            },
          ],
        };
      if (url === '/api/lab/experiments/dev')
        return {
          protocol: { name: '第一代配对' },
          evolution_id: 'e',
          trials: [{ run_id: 'trial' }],
        };
      if (url === '/api/lab/experiments/dev/trials/trial')
        return { valid: true, ms: 12, calls: 2, tokens: 145, strategy: '候选', title: '分类检索' };
      throw new Error(url);
    },
  );
  expect(await screen.findByText('本代目标 · C1 连续定位失败')).toBeVisible();
  expect(screen.getByText('目标簇命中 1 / 2')).toBeVisible();
  expect(screen.getByText('失败轨迹命中 2 / 3')).toBeVisible();
  expect(screen.getByText('成功轨迹触发 1 / 2')).toBeVisible();
  expect(screen.getByText('实际触发 3 次')).toBeVisible();
  fireEvent.click(screen.getByText(/3 条失败轨迹 · 1 簇 · 1 条未归组/));
  expect(await screen.findByText('66.7%')).toBeVisible();
  fireEvent.click(screen.getByText('2 条 · 2 个题族'));
  expect(screen.getByText('已确认退化 1 条，涉及 1 个题族')).toBeVisible();
  expect(screen.getByText('最多连续定位失败 3 次')).toBeVisible();
  fireEvent.click(screen.getByText('全部 2 条轨迹'));
  expect(screen.getByRole('link', { name: 'first' })).toHaveAttribute('href', '/runs/first');
  fireEvent.click(screen.getByRole('link', { name: '查看轨迹 trial' }));
  expect(await screen.findByText('候选 · 分类检索')).toBeVisible();
  expect(screen.getByRole('link', { name: '查看完整实验' })).toHaveAttribute(
    'href',
    '/evaluations?lab=report&id=dev',
  );
  expect(screen.getByRole('link', { name: '返回自进化任务' })).toHaveAttribute(
    'href',
    '/evaluations?lab=evolution&id=e',
  );
});

it('报告只读取属于当前批次的轨迹', /* 更换 URL 中的试次不能直接请求其他批次证据。 */ async () => {
  const api = view(
    'report&id=dev&trial=foreign',
    /* 唯一可见运行是该批次的本地试次。 */ () => ({
      protocol: { name: '本地配对' },
      trials: [{ run_id: 'local' }],
    }),
  );
  expect(await screen.findByRole('alert')).toHaveTextContent('此批次中没有对应的运行记录');
  expect(api).toHaveBeenCalledTimes(1);
});

it('人工启用只使用核对过的版本并清空回滚理由', /* 模拟后端批准结果的下一版本。 */ async () => {
  let current = { ...preview('completed'), eligible: true };
  view(
    'evolution&id=e',
    /* 按当前状态读取或批准。 */ (_, init) => {
      if (init?.method === 'POST') {
        expect(JSON.parse(String(init.body))).toMatchObject({
          action: 'activate',
          version: 1,
          note: '已复核',
        });
        current = { ...current, status: 'active', eligible: false, version: 2 };
      }
      return current;
    },
  );
  expect(await screen.findByText('启用策略')).toBeDisabled();
  fireEvent.change(screen.getByLabelText('决定依据'), { target: { value: '已复核' } });
  fireEvent.click(screen.getByText('启用策略'));
  expect(await screen.findByText('回滚到上一版')).toBeDisabled();
  expect(screen.getByLabelText('决定依据')).toHaveValue('');
});

it('来源不可见仍可撤销项目策略', /* 不展示回收站中的请求、轨迹和决定内容。 */ async () => {
  view(
    'evolution&id=e',
    /* 只返回最小撤销凭据。 */ () => ({
      id: 'e',
      project: '表单',
      version: 3,
      digest: 'frozen',
      status: 'active',
      plan: null,
      current_epoch: 1,
      history: [],
      rounds: [],
    }),
  );
  expect(await screen.findByText(/来源会话已移入回收站/)).toBeVisible();
  expect(screen.queryByText('开发集试验')).toBeNull();
  fireEvent.change(screen.getByLabelText('决定依据'), { target: { value: '撤销' } });
  expect(screen.getByText('回滚到上一版')).toBeEnabled();
});

it('自进化创建的配对报告只读且能回到所属任务', /* 子实验不得独立重启或取消。 */ async () => {
  view(
    'report&id=a',
    /* 返回暂停的进化子实验。 */ () => ({
      evolution_id: 'e',
      status: 'paused',
      protocol: { name: '开发对照', mode: 'agent', split: 'dev', groups: [], repeats: 1 },
      bindings: {},
      trials: [],
      schedule: [],
      ledger: [],
      seconds: 0,
      summary: {
        groups: [],
        pairs: [
          { a: 'baseline', b: 'candidate', metric: 'truth', changes: [], valid: 0, planned: 1 },
        ],
        failures: {},
      },
    }),
  );
  expect(await screen.findByText('返回自进化任务')).toHaveAttribute(
    'href',
    '/evaluations?lab=evolution&id=e',
  );
  expect(screen.queryByText('继续实验')).toBeNull();
  expect(screen.queryByText('取消批次')).toBeNull();
});

it('暂停时保留进度，继续前重新确认总预算', /* 本次确认只发给当前冻结版本。 */ async () => {
  const writes: unknown[] = [];
  const item = {
    ...preview('paused'),
    stage: 'dev',
    progress: { done: 3, total: 4 },
    rounds: [
      {
        number: 1,
        parent: 0,
        status: 'testing',
        batch_id: 'dev',
        analysis: initial,
        replay: null,
        diagnostics: [{ code: 'ok', fields: [] }],
      },
    ],
  };
  view(
    'evolution&id=e',
    /* 模拟暂停的任务。 */ (_, init) => {
      if (init?.method === 'POST') writes.push(JSON.parse(String(init.body)));
      return item;
    },
  );
  expect(await screen.findByText('配对已暂停')).toBeVisible();
  expect(screen.getByText(/已暂停 3 \/ 4/)).toBeVisible();
  const button = screen.getByRole('button', { name: '继续进化' });
  expect(button).toBeDisabled();
  fireEvent.click(screen.getByLabelText(/同意在此预算内/));
  fireEvent.click(button);
  await waitFor(
    /* 任务原地恢复，题集和预算均不重发。 */ () =>
      expect(writes).toEqual([
        { action: 'resume', version: 1, digest: 'frozen', confirmed: true, note: '' },
      ]),
  );
});

it('请求达到总上限后显示原因并禁止继续', /* 未结算记录不作为零成本处理。 */ async () => {
  const item = preview('blocked');
  view(
    'evolution&id=e',
    /* 暂无计价回执。 */ () => ({
      ...item,
      reason: 'batch_model_limit',
      usage: { ...item.usage, calls: 32, generated: 2, pending: 1 },
    }),
  );
  expect(await screen.findByRole('alert')).toHaveTextContent('已用完模型请求额度');
  expect(screen.getByText(/1 次调用待核账/)).toBeVisible();
  expect(screen.queryByText('继续进化')).toBeNull();
  expect(screen.queryByText('启用策略')).toBeNull();
});

it('时间线区分执行步骤准备、实际发单和超限跳过', /* 只用模型请求上的标记统计真实触发。 */ async () => {
  const events = [
    {
      seq: 1,
      ms: 2,
      stage: '策略',
      event: 'issue_guidance',
      step: 1,
      status: 'applied',
      name: 'search_only',
      digest: '0123456789',
    },
    {
      seq: 2,
      ms: 3,
      stage: '输入',
      event: 'model_request_started',
      guidance_applied: true,
      remaining_tools: 3,
    },
    {
      seq: 3,
      ms: 4,
      stage: '策略',
      event: 'issue_guidance',
      step: 2,
      status: 'over_budget',
      name: 'hint',
      digest: '0123456789',
    },
    {
      seq: 4,
      ms: 5,
      stage: '输入',
      event: 'model_request_started',
      guidance_applied: false,
      remaining_tools: 2,
    },
  ];
  view(
    'history&issue=x',
    /* 提供含策略执行证据的一轮工单。 */ () => ({
      unavailable: [{ ordinal: 2, job: 'new', status: 'preparing' }],
      runs: [{ run: 'run', ordinal: 1, revision: 1, deviations: [], ci: [], trace: { events } }],
      questions: 0,
      comments: 0,
      repairs: 0,
      approvals: 0,
      takeovers: 0,
    }),
  );
  expect(await screen.findByText('第 1 步 · 仅检索 · 已准备 · 01234567')).toBeVisible();
  expect(screen.getByRole('link', { name: '第 2 轮 · 准备中' })).toHaveAttribute('href', '/jobs/new');
  expect(screen.getAllByRole('link', { name: '查看运行' })).toHaveLength(1);
  expect(screen.getAllByText(/本次请求已使用策略/)).toHaveLength(1);
  expect(screen.getByText('本次请求已使用策略 · 剩余工具 3 次')).toBeVisible();
  expect(screen.getByText(/第 2 步 · 提示 · 输入超限，已跳过/)).toBeVisible();
});

/** 在空项目中打开独立研究 study，返回可检查请求边界的本地替身。 */
function studyCatalog(study: Study) {
  return view(
    'evolution',
    /* 只提供题库和进化目录，不提供启动接口。 */ (url) => {
      if (url === '/api/lab') return { cases: [] };
      if (url === '/api/lab/evolutions') return { items: [], batches: [], issues: [], study };
      throw new Error(url);
    },
  );
}

/** 研究准备就绪时只有方案和试次数，不解封结果。 */
const prepared: Study = {
  title: '自进化对照实验',
  protocol: 'a'.repeat(64),
  status: 'prepared',
  simulated: false,
  dev: 12,
  holdout: 24,
  done: 0,
  max_trials: 132,
  reason: null,
  groups: [],
  contrasts: [],
  cases: [],
  patterns: [],
};

// 以下均为合成公告，用不同补位数验证前端不自行推断题数或研究进度。
const receiptNote = '按 ecnu-plus 服务统计，保留两种原始模型回执名。';
const replacementNote = '留出集有 1 道漏标题按原顺序同难度补位，仍为 24 题。';
const sealedNote = receiptNote + replacementNote + 'A 组基线已封存，等待签发。';
const finalNote = receiptNote + '留出集有 2 道漏标题按原顺序同难度补位，仍为 24 题。';

/** 核对合并后的公告 note 只出现一次，展开报告也不会把服务或补位说明拆开重复展示。 */
function expectStudyNotice(note: string) {
  const notice = screen.getByText(note);
  expect(notice).toBeVisible();
  expect(notice).toHaveAttribute('role', 'status');
  expect(screen.getAllByText(/按 ecnu-plus 服务统计/)).toHaveLength(1);
  expect(screen.getAllByText(/按原顺序同难度补位/)).toHaveLength(1);
}

it('封存后折叠、展开、再次折叠均完整展示同档补位与回执说明', /* 只读取合成公告，不签发研究。 */ async () => {
  const api = studyCatalog({ ...prepared, status: 'paused', done: 12, reason: sealedNote });
  const title = await screen.findByText(prepared.title);
  const report = title.closest('details');
  expect(report).not.toHaveAttribute('open');
  expectStudyNotice(sealedNote);
  fireEvent.click(title);
  expect(report).toHaveAttribute('open');
  expectStudyNotice(sealedNote);
  expect(screen.queryByText(/累计已结算/)).toBeNull();
  expect(screen.queryByText(/整代不参与择优/)).toBeNull();
  expect(screen.getByText(/开发题 12 道.*留出题 24 道/)).toBeVisible();
  expect(screen.queryByRole('link', { name: /下载/ })).toBeNull();
  expect(screen.queryByRole('button')).toBeNull();
  fireEvent.click(title);
  expect(report).not.toHaveAttribute('open');
  expectStudyNotice(sealedNote);
  expect(api).toHaveBeenCalledTimes(2);
});

it('开发代淘汰只展示保护原因和已结算消耗', /* 合成账本只包含开发进度，保留无成绩及无下载约束。 */ async () => {
  const api = studyCatalog({
    ...prepared,
    status: 'paused',
    done: 25,
    spent_microcredits: 201_000_003,
    disqualified_rounds: [
      { number: 1, arm: 'candidate', trials: 10, microcredits: 101_250_000 },
      { number: 2, arm: 'baseline', trials: 3, microcredits: 40_000_001 },
    ],
  });
  const title = await screen.findByText(prepared.title);
  expect(screen.getByText('累计已结算 201.000003 点')).toBeVisible();
  fireEvent.click(title);
  expect(screen.getByText('第 1 代淘汰').parentElement).toHaveTextContent(
    /候选策略修改了受保护的测试，整代不参与择优。\s*已执行 10 次，含提议共 101\.25 点，已计入累计开销。/,
  );
  expect(screen.getByText('第 2 代淘汰').parentElement).toHaveTextContent(
    /父策略修改了受保护的测试，整代不参与择优。\s*已执行 3 次，含提议共 40\.000001 点，已计入累计开销。/,
  );
  expect(screen.queryByRole('table')).toBeNull();
  expect(screen.queryByRole('link', { name: /下载/ })).toBeNull();
  expect(api).toHaveBeenCalledTimes(2);
});

it.each([
  { status: 'prepared', name: '已准备', reason: null },
  { status: 'running', name: '运行中', reason: receiptNote },
  { status: 'paused', name: '已暂停', reason: receiptNote + '等待人工继续。' },
  { status: 'blocked', name: '已阻断', reason: '缺少用量回执' },
  { status: 'blocked', name: '已阻断', reason: '提议纠错后仍未通过校验。无可用策略，提前停止。' },
] as const)(
  '研究$name时只呈现方案且没有下载和启动控制',
  /* 展开详情不产生额外请求。 */ async ({ status, name, reason }) => {
    const api = studyCatalog({ ...prepared, status, reason });
    const title = await screen.findByText(prepared.title);
    expect(screen.getByText(name)).toBeVisible();
    if (reason) expect(screen.getByText(reason)).toBeVisible();
    fireEvent.click(title);
    if (reason) expect(screen.getAllByText(reason)).toHaveLength(1);
    expect(screen.queryAllByRole('alert')).toHaveLength(status === 'blocked' ? 1 : 0);
    expect(screen.getByText(/开发题 12 道.*留出题 24 道/)).toBeVisible();
    expect(screen.getByText(/最多 132 次试验/)).toBeVisible();
    expect(screen.getByText(/A 固定基线与 C 聚类自进化/)).toBeVisible();
    if (status === 'blocked') expect(screen.getByText(/暂无可报告的配对结果/)).toBeVisible();
    expect(screen.queryByRole('link', { name: /下载/ })).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByRole('table')).toBeNull();
    expect(api).toHaveBeenCalledTimes(2);
  },
);

it.each([
  { same: true, simulated: false, reason: finalNote, recovered: false },
  { same: false, simulated: true, reason: null, recovered: false },
  { same: false, simulated: false, reason: finalNote, recovered: true },
])(
  '对照报告按最终策略和首题恢复标记解释差异（相同 $same，复用 $recovered）',
  /* 结案后保留统计说明，区分模拟结果。 */ async ({ same, simulated, reason, recovered }) => {
    const baseline = {
      n: prepared.holdout,
      delivered: 0,
      correct: 0,
      undelivered: 0,
      triggered: 0,
      calls: 72,
      tokens: 12000,
      seconds: 60,
      cost: 1250000,
      losses: 0,
      development_calls: 36,
      development_tokens: 6000,
      development_cost: simulated ? 650000 : null,
      policy: null,
      eligible: false,
      reasons: [],
    };
    const api = studyCatalog({
      ...prepared,
      status: 'completed',
      simulated,
      reason,
      recovered_first_a: recovered,
      done: 108,
      groups: [
        { ...baseline, id: 'A' },
        {
          ...baseline,
          id: 'C',
          policy: same ? null : 'c'.repeat(64),
          eligible: !same,
          reasons: same ? ['交付没有增加。'] : [],
          delivered: same ? 0 : 12,
          correct: same ? 0 : 16,
          undelivered: same ? 0 : 4,
          triggered: same ? 0 : 24,
          calls: 48,
          tokens: 9600,
          cost: 1200000,
          development_calls: 122,
          development_tokens: 26000,
          development_cost: simulated ? 2800000 : null,
        },
      ],
      contrasts: [
        same
          ? { name: 'C-A', delta: 0, low: 0, high: 0, p: 1, wins: 0, losses: 0 }
          : {
              name: 'C-A',
              delta: 50,
              low: 29.17,
              high: 70.83,
              p: 0.00048828125,
              wins: 12,
              losses: 0,
            },
      ],
      cases: Array.from(
        { length: prepared.holdout },
        /* 合成 24 道独立留出题，回退时两组均未交付。 */ (_, i) => ({
          id: 'case-' + (i + 1),
          A: false,
          C: !same && i < 12,
        }),
      ),
      patterns: [{ label: '写后反复读取', before: 4, after: 1 }],
    });
    const title = await screen.findByText(prepared.title);
    if (reason) expectStudyNotice(reason);
    if (simulated) expect(screen.getByText('离线模拟')).toBeVisible();
    fireEvent.click(title);
    if (simulated) {
      expect(screen.getByText('使用预设的模型响应和用量，仅供验证流程。')).toBeVisible();
    } else {
      expect(screen.queryByText('离线模拟')).toBeNull();
      expectStudyNotice(finalNote);
      expect(screen.queryByText(/等待签发/)).toBeNull();
      expect(screen.queryByRole('alert')).toBeNull();
    }
    expect(screen.getByText('已完成 108 次，最多 132 次试验')).toBeVisible();
    const quality = within(screen.getByRole('table', { name: 'A/C 留出集结果' }));
    expect(quality.getAllByRole('columnheader')).toHaveLength(3);
    expect(quality.getByRole('row', { name: /指标 A · 固定基线 C · 聚类自进化/ })).toBeVisible();
    const contrast = within(screen.getByRole('table', { name: '完整交付率配对比较' }));
    expect(contrast.getAllByRole('row')).toHaveLength(2);
    expect(contrast.getByRole('rowheader', { name: 'C-A' })).toBeVisible();
    if (recovered) {
      expect(screen.getByText(/无法确认完整交付/)).toHaveTextContent(
        '剩余 23 对的完整交付率差值（C-A）为 +47.83 个百分点',
      );
    } else {
      expect(screen.queryByText(/敏感性分析/)).toBeNull();
    }
    if (same) {
      expect(screen.getByText('C 组未通过准入')).toBeVisible();
      expect(screen.getByText(/交付没有增加。/)).toBeVisible();
      expect(screen.getByText(/C 组回退到固定基线。两组使用相同策略/)).toBeVisible();
      expect(quality.getByRole('row', { name: /^策略触发率/ })).toHaveTextContent('——');
      expect(contrast.getByText('0.00 至 0.00')).toBeVisible();
    } else {
      expect(screen.getByText('C 组符合准入条件')).toBeVisible();
      expect(screen.getByText(/无法单独估计聚类的贡献/)).toBeVisible();
      expect(quality.getByText('50.0%（12/24）')).toBeVisible();
      expect(quality.getByText('66.7%（16/24）')).toBeVisible();
      expect(quality.getByText('25.0%（4/16）')).toBeVisible();
      expect(contrast.getByText('+50.00')).toBeVisible();
      expect(contrast.getByText('+29.17 至 +70.83')).toBeVisible();
      expect(contrast.getByText('0.0005')).toBeVisible();
    }
    fireEvent.click(screen.getByText('执行消耗与策略版本'));
    const costs = within(screen.getByRole('table', { name: '留出集执行消耗与开发成本' }));
    expect(costs.getAllByRole('columnheader')).toHaveLength(3);
    expect(costs.getAllByText('初始基线')).toHaveLength(same ? 2 : 1);
    expect(costs.getByRole('row', { name: /^留出费用/ })).toHaveTextContent('1.25 点1.2 点');
    expect(costs.getByRole('row', { name: /^Token \/ 交付/ })).toHaveTextContent(
      same ? '——' : '—800',
    );
    expect(costs.getByRole('row', { name: /^费用 \/ 交付/ })).toHaveTextContent(
      same ? '——' : '—0.1 点',
    );
    expect(costs.getByRole('row', { name: /^开发费用/ })).toHaveTextContent(
      simulated ? '0.65 点2.8 点' : '未计价未计价',
    );
    expect(screen.queryByText(/NaN|Infinity/)).toBeNull();
    fireEvent.click(screen.getByText('逐题交付 · 24 道'));
    const cases = within(screen.getByRole('table', { name: 'A/C 逐题交付' }));
    expect(cases.getAllByRole('columnheader')).toHaveLength(3);
    expect(cases.getAllByRole('rowheader')).toHaveLength(24);
    if (reason) expectStudyNotice(reason);
    expect(cases.getByRole('row', { name: /^case-1 / })).toHaveTextContent(
      recovered ? '未交付（修订前中断）已交付' : same ? '未交付未交付' : '未交付已交付',
    );
    expect(cases.queryAllByText(/修订前中断/)).toHaveLength(recovered ? 1 : 0);
    fireEvent.click(screen.getByText('C 组开发集失败模式变化'));
    expect(screen.getByText('写后反复读取')).toBeVisible();
    for (const format of ['md', 'csv', 'json']) {
      const link = screen.getByRole('link', { name: '下载 ' + format.toUpperCase() + ' 对照报告' });
      expect(link).toHaveAttribute('href', '/api/lab/evolutions/study/download/' + format);
      expect(link).toHaveAttribute('download');
    }
    expect(screen.queryByRole('button')).toBeNull();
    expect(api).toHaveBeenCalledTimes(2);
    for (const [, init] of api.mock.calls) expect(init?.method ?? 'GET').toBe('GET');
  },
);

it('进化记录只标出待确认的项目版本', /* 任务完成并不意味着已通过验收或已经启用。 */ async () => {
  const job = {
    project: '表单',
    status: 'completed',
    updated: '2026-12-15T00:00:00Z',
    count: 3,
    best: 2,
  };
  view(
    'evolution',
    /* 同时返回待确认、普通完成和已启用三种状态。 */ (url) =>
      url === '/api/lab'
        ? { cases: [] }
        : {
            issues: [],
            batches: [],
            study: null,
            items: [
              { ...job, id: 'waiting', pending_activation: true },
              { ...job, id: 'done', pending_activation: false },
              { ...job, id: 'active', status: 'active', pending_activation: false },
            ],
          },
  );
  expect(await screen.findByRole('link', { name: /待确认启用/ })).toHaveAttribute(
    'href',
    '/evaluations?lab=evolution&id=waiting',
  );
  expect(screen.getByRole('link', { name: /已完成/ })).toHaveAttribute(
    'href',
    '/evaluations?lab=evolution&id=done',
  );
  expect(screen.getByRole('link', { name: /已启用/ })).toHaveAttribute(
    'href',
    '/evaluations?lab=evolution&id=active',
  );
  expect(screen.queryByRole('button', { name: '启用策略' })).toBeNull();
});
