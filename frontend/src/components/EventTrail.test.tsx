import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { makeEvent } from '../test/fixtures';
import { EventTrail } from './EventTrail';

it('入口整体验证不替代行为对照，展开事件只呈现脱敏结论', /* 非预期字段和原始观察均不得穿透。 */ () => {
  const raw = '私有命令和观察';
  const pair = { primary: 'passed', neighbor: 'missing', kind: 'none', reason: 'absent',
    version: 2, timing: 'after', feedback: false, expected: raw };
  render(<EventTrail events={[
    { ...makeEvent(1), type: 'tool_result', payload: { name: 'run_command',
      result: { ok: true, data: { status: 'verified', behavior_pair: pair, candidate: { command: raw } } } } },
    { ...makeEvent(2), type: 'tool_result', payload: { name: 'run_command',
      result: { ok: false, data: { behavior_pair: { ...pair, version: 0 } }, error: { message: raw } } } },
  ]} connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()} />);
  expect(screen.getByText('主例通过 · 相邻行为未覆盖')).toBeVisible();
  expect(screen.getByText(/未提供相邻证据 · 证据版本 2 · 首次源码修改后登记 · 未发出差异提示/)).toBeInTheDocument();
  expect(document.body).toHaveTextContent('行为对照不可用');
  expect(document.body).not.toHaveTextContent(/入口复验通过|私有命令和观察|behavior_pair/);
});

it('同一轨迹区分复验留位、整批未执行和工具余额实际归零', /* 仅消费宿主进度，不能将重选误判为超额终止。 */ () => {
  const changes = [
    { phase: 'verify', reason: 'delivery_reserve', delivery_state: 'verify_pending', reserved_tool_calls: 1, remaining_tool_calls: 2 },
    { phase: 'verify', reason: 'delivery_replan', batch_size: 2, remaining_tool_calls: 2 },
    { phase: 'verify', reason: 'delivery_blocked', delivery_state: 'comparison_blocked', remaining_tool_calls: 2 },
    { phase: 'blocked', reason: 'batch_rejected', batch_size: 3, remaining_tool_calls: 2 },
    { phase: 'blocked', reason: 'tool_reserve', delivery_state: 'verify_failed', remaining_tool_calls: 0 },
  ];
  render(<EventTrail events={changes.map(/* 按时间生成不同调度状态的合成证据。 */ (payload, i) => ({
    ...makeEvent(i + 1), type: 'agent_progress', payload,
  }))} connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()} />);
  expect(screen.getByText('验证改动 · 候选待复验，预留 1 次工具 · 剩余工具 2 次')).toBeVisible();
  expect(screen.getByText('验证改动 · 整批 2 次未执行，保留复验机会 · 剩余工具 2 次')).toBeVisible();
  expect(screen.getByText('验证改动 · 公开对照仍有风险 · 剩余工具 2 次')).toBeVisible();
  expect(screen.getByText('执行受阻 · 整批 3 次超额，未执行 · 剩余工具 2 次')).toBeVisible();
  expect(screen.getByText('执行受阻 · 工具额度已用尽 · 候选复验未通过 · 剩余工具 0 次')).toBeVisible();
});

it('请求摘要按真实来源计字节，风险建议不替代入口结论', /* 归档、补充建议及已通过的入口各有独立证据。 */ () => {
  render(<EventTrail events={[
    { ...makeEvent(1), type: 'model_request_started', payload: { model_turn: 8, requested_model: 'offline',
      source_bytes: { system: 200, user: 300, assistant: 400, read_file: 1024, search_files: 0,
        run_command: 0, read_context: 0, other_tools: 0, definitions: 100, framing: 24 } } },
    { ...makeEvent(2), type: 'context_action', payload: { kind: 'offload', reason: 'read_checkpoint', before_bytes: 2048, after_bytes: 512 } },
    { ...makeEvent(3), type: 'tool_result', payload: { name: 'run_command', result: { ok: true,
      data: { status: 'verified', behavior: { checks: 3, baseline_failures: 1, preserved: 2, patch_sha256: 'a'.repeat(64),
        risks: ['coarse_result'], review: 'requested' } } } } },
  ]} connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()} />);
  expect(screen.getByText('第 8 轮 · offline · 输入 2 KiB · 文件读取 1 KiB')).toBeVisible();
  expect(screen.getByText('归档早期只读结果 · 2 KiB → 0.5 KiB')).toBeVisible();
  expect(screen.getByText('入口复验通过 · 建议补充验证')).toBeVisible();
  expect(screen.getByText(/已有行为保持 2\/2 · 只核对了真假值 · 建议补充验证/)).toBeInTheDocument();
});

// 进度原因与实时剩余量来自同一条宿主事件，连线重试仍属于原模型轮次。
it('展示预算介入时的进度和模型建连重试', () => {
  render(<EventTrail
    events={[
      { ...makeEvent(1), type: 'agent_progress',
        payload: { phase: 'explore', reason: 'no_candidate', remaining_tool_calls: 19, remaining_model_turns: 37 } },
      { ...makeEvent(2), type: 'model_connect_retry', payload: { model_turn: 6, retry: 1, exception_type: 'ConnectTimeout' } },
      { ...makeEvent(3), type: 'model_connect_retry', payload: { model_turn: 6, retry: 2, exception_type: 'ConnectError' } },
      { ...makeEvent(4), type: 'agent_progress', payload: { phase: 'deliver', reason: 'verified', remaining_tool_calls: 0 } },
    ]}
    connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()}
  />);
  expect(screen.getByText('定位问题 · 预算已过半，尚无源码改动 · 剩余工具 19 次、模型 37 轮')).toBeVisible();
  expect(screen.getByText('第 6 轮 · 连接超时 · 第 1 次重连')).toBeVisible();
  expect(screen.getByText('第 6 轮 · 建连失败 · 第 2 次重连')).toBeVisible();
  expect(screen.getByText('交付 · 入口已复验，准备交付 · 剩余工具 0 次')).toBeVisible();
});

// 回执摘要保持入口、源码选择、公开测试对照相互独立，提交模板留在展开内容里。
it('把复现纠正、入口复验和公开测试差异分开展示', () => {
  const results = [
    { ok: false, error: { code: 'reproduction_error', message: '缺少实际观察。\n完整示例代码' } },
    { ok: true, data: { status: 'unverified', baseline: { status: 'failed' } } },
    { ok: true, data: { comparison: { status: 'preexisting', selector: 'tests/test_a.py::test_x' } } },
    { ok: true, data: { status: 'verified', selected: ['a.py'], comparison: { status: 'regression' } } },
    { ok: false, error: { code: 'comparison_error' }, data: { comparison: { status: 'inconclusive' } } },
    { ok: false, error: { code: 'reproduction_error', message: '请检查结果。' }, data: { candidate: { status: 'failed' } } },
    { ok: true, data: { stdout: 'PASSED' } },
  ];
  render(<EventTrail
    events={results.map(
      /* 将 result 按 index 排为工具回执，模拟同一运行中的多次复现。 */ (result, index) => ({
        ...makeEvent(index + 1), type: 'tool_result', payload: { name: 'run_command', result },
      }),
    )}
    connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()}
  />);
  expect(screen.getByText('复现未确认 · 缺少实际观察。')).toBeVisible();
  expect(screen.getByText('已在干净基线复现')).toBeVisible();
  expect(screen.getByText('公开测试对照 · 基线已有相同失败 · tests/test_a.py::test_x')).toBeVisible();
  expect(screen.getByText('入口复验通过 · 1 个文件 · 候选新增失败')).toBeVisible();
  expect(screen.getByText('公开测试对照 · 无法确定失败原因')).toBeVisible();
  expect(screen.getByText('入口复验未通过 · 请检查结果。')).toBeVisible();
  expect(screen.getByText('run_command')).toBeVisible();
});

it('展示可编辑末轮的目标、额外写入和真实自测状态', () => {
  // 页面复用与 Runner 持久化相同的事件结构；提示不表示已经交付。
  render(<EventTrail events={[{ ...makeEvent(1), type: 'closeout_advice',
    payload: { model_turn: 12, remaining: 1, target: 'src/a.py', current_target_write: true,
      other_writes: ['scratch.py'], self_test: 'unavailable' } }]}
    connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()} />);
  expect(screen.getByText('可编辑收尾提醒')).toBeInTheDocument();
  expect(screen.getByText('第 12 轮 · 剩余 1 轮 · src/a.py（已核对写入） · 其他写入 scratch.py · 未执行自测')).toBeInTheDocument();
});

it('上下文事件使用中文摘要并保留真实拟请求轮次与超限状态', () => {
  // 事件窗口只负责展示历史摘要，详情聚合仍由 RunView 提供。
  render(
    <EventTrail
      events={[
        {
          ...makeEvent(1),
          type: 'context_prepared',
          payload: { instruction: { status: 'loaded' }, serialization: 'json_utf8_v1' },
        },
        {
          ...makeEvent(2),
          type: 'context_checked',
          payload: {
            model_turn: 3,
            input_bytes: 4096,
            max_input_bytes: 2048,
            message_count: 8,
            allowed: false,
          },
        },
      ]}
      connection="closed"
      error={null}
      canLoadOlder={false}
      loadingOlder={false}
      loadOlder={vi.fn()}
    />,
  );
  expect(screen.getByText('准备项目指令')).toBeInTheDocument();
  expect(screen.getByText('AGENTS.md · 已加载')).toBeInTheDocument();
  expect(screen.getByText('检查输入预算')).toBeInTheDocument();
  expect(screen.getByText('第 3 轮 · 4 KiB · 达到上限')).toBeInTheDocument();
});

it('区分同轮的普通输入与紧凑收尾，并保留公开自测的真实执行数', () => {
  // 自测和同轮两次检查来自三个独立的宿主事件。
  render(<EventTrail
    events={[
      { ...makeEvent(1), type: 'context_checked', payload: { model_turn: 21, input_bytes: 65642, allowed: false, phase: 'execution' } },
      { ...makeEvent(2), type: 'public_self_test_finished', payload: { self_test_id: 'check', status: 'passed', tests_run: 1, source: 'handoff' } },
      { ...makeEvent(3), type: 'budget_handoff_started', payload: { trigger: 'input_rejected' } },
      { ...makeEvent(4), type: 'context_checked', payload: { model_turn: 21, input_bytes: 4096, allowed: true, phase: 'handoff' } },
    ]}
    connection="closed" error={null} canLoadOlder={false} loadingOlder={false} loadOlder={vi.fn()}
  />);
  expect(screen.getByText(/普通输入 · 第 21 轮 · .* · 达到上限/)).toBeVisible();
  expect(screen.getByText('紧凑收尾 · 第 21 轮 · 4 KiB · 允许请求')).toBeVisible();
  expect(screen.getByText('公开自测结果')).toBeVisible();
  expect(screen.getByText('通过 · 实际执行 1 项')).toBeVisible();
  expect(screen.getByText('普通输入达到上限')).toBeVisible();
});

it('编辑失败的轨迹摘要直接展示后端原因，完整载荷仍可展开核对', () => {
  // 原因来自失败事件，不用前端按错误码猜测，也不覆盖事件原文。
  render(
    <EventTrail
      events={[
        {
          ...makeEvent(1),
          type: 'tool_result',
          payload: {
            name: 'edit_file',
            call_id: 'edit',
            result: {
              ok: false,
              error: { code: 'edit_not_found', message: '文件包含混合换行，请提供原文。' },
            },
          },
        },
      ]}
      connection="closed"
      error={null}
      canLoadOlder={false}
      loadingOlder={false}
      loadOlder={vi.fn()}
    />,
  );
  expect(screen.getByText('edit_file · 文件包含混合换行，请提供原文。')).toBeVisible();
});
