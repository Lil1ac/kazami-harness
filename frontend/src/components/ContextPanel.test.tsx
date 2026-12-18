import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { ContextView } from '../types';
import { ContextPanel } from './ContextPanel';
import { makeEvent } from '../test/fixtures';

/** 构造已加载的完整上下文证据；覆盖项仅替换明确字段，不发起模型请求。 */
function makeContext(overrides: Partial<ContextView> = {}): ContextView {
  return {
    instruction: {
      status: 'loaded',
      path: 'AGENTS.md',
      content: '不要修改测试。\n<script>alert(1)</script>',
      sha256: 'a'.repeat(64),
      size_bytes: 50,
      error_code: null,
    },
    last_check: {
      model_turn: 2,
      input_bytes: 1024,
      max_input_bytes: 2048,
      message_count: 5,
      allowed: true,
    },
    serialization: 'json_utf8_v1',
    scopes: [], reads: [],
    ...overrides,
  };
}

describe('持久化上下文证据', /* 不从可截断的事件窗口推测加载和预算状态。 */ () => {
  it('单列最后一条接纳请求的来源，拒绝检查与未知分类不冒充真实输入', /* 字节分摊不能混用拟请求或前轮数据。 */ () => {
    const source_bytes = { system: 200, user: 300, assistant: 400, read_file: 1024, search_files: 0, run_command: 0,
      read_context: 0, other_tools: 0, definitions: 100, framing: 24 };
    const request = { ...makeEvent(1), type: 'model_request_started', payload: { model_turn: 1, source_bytes } };
    const rejected = { ...makeEvent(2), type: 'context_checked', payload: { model_turn: 2, allowed: false } };
    const { rerender } = render(<ContextPanel context={makeContext()} stopReason={null} events={[request, rejected]} />);
    fireEvent.click(screen.getByText('第 1 轮请求的输入来源 · 2 KiB'));
    expect(screen.getByText('文件读取')).toBeVisible();
    expect(screen.getByText('1,024 字节')).toBeVisible();
    expect(screen.getByText('JSON 外层结构')).toBeInTheDocument();
    const invalid = { ...request, seq: 3, payload: { model_turn: 2, source_bytes: { ...source_bytes, private_text: '非公开信息' } } };
    rerender(<ContextPanel context={makeContext()} stopReason={null} events={[request, invalid]} />);
    expect(screen.queryByText(/请求的输入来源|非公开信息/)).not.toBeInTheDocument();
  });

  it('缓存只展示完整回执，命中为零时仍可区分未知', () => {
    // 先核对命中与未命中相加，再切换为缺失回执，防止沿用上一次的统计。
    const complete = makeContext({ prompt_cache_hit_tokens: 0, prompt_cache_miss_tokens: 1200 });
    const { rerender } = render(<ContextPanel context={complete} stopReason={null} />);
    expect(screen.getByLabelText('本轮输入缓存')).toHaveTextContent(
      '本轮输入 1,200 token · 缓存命中 0 · 未命中 1,200',
    );
    rerender(<ContextPanel context={makeContext({ prompt_cache_hit_tokens: null })} stopReason={null} />);
    expect(screen.queryByLabelText('本轮输入缓存')).not.toBeInTheDocument();
  });

  it('已加载指令完整按纯文本展示，并展示最新预算而非 token 数', () => {
    // 指令即使包含 HTML 也只能展示文本，不得执行。
    const { container } = render(
      <ContextPanel context={makeContext()} stopReason="final_answer" />,
    );
    expect(screen.getByText('已加载')).toBeInTheDocument();
    expect(screen.getByLabelText('项目指令内容')).toHaveTextContent('<script>alert(1)</script>');
    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByText(/占用 50%/)).toBeInTheDocument();
    expect(screen.getByText('UTF-8 JSON 字节数')).toBeInTheDocument();
    expect(screen.queryByLabelText('本轮输入缓存')).not.toBeInTheDocument();
    expect(screen.getByText(/实际 1,024 字节，上限 2,048 字节/)).toBeInTheDocument();
  });
  it('超限显示实际超过 100% 的占比和本轮未请求的原因', () => {
    // 进度条只封顶视觉宽度，文字保留真实超限大小。
    render(
      <ContextPanel
        context={makeContext({
          last_check: {
            model_turn: 3,
            input_bytes: 3072,
            max_input_bytes: 2048,
            message_count: 9,
            allowed: false,
          },
        })}
        stopReason="max_model_input_bytes"
      />,
    );
    expect(screen.getByText(/占用 150%/)).toBeInTheDocument();
    expect(screen.getByText('整体输入达到上限，未发送本轮模型请求')).toBeInTheDocument();
    expect(screen.getByText('max_model_input_bytes')).toBeInTheDocument();
    expect(screen.getByLabelText('模型输入预算占比')).toHaveAttribute('value', '100');
  });
  it('指令读取错误显示明确原因，不伪造内容或零大小', () => {
    // 编码错误阻止指令加载，未得到的字节数仍显示未知。
    const instruction = {
      ...makeContext().instruction,
      status: 'error' as const,
      content: null,
      sha256: null,
      size_bytes: null,
      error_code: 'project_instructions_invalid_utf8',
    };
    render(
      <ContextPanel
        context={makeContext({ instruction, last_check: null })}
        stopReason={instruction.error_code}
      />,
    );
    expect(screen.getByText('项目指令不是有效的 UTF-8 文本。')).toBeInTheDocument();
    expect(screen.getByText('未记录')).toBeInTheDocument();
    expect(screen.getByText('尚无输入检查记录。')).toBeInTheDocument();
    expect(screen.queryByLabelText('项目指令内容')).not.toBeInTheDocument();
  });
  it('缺少旧记录上下文时只显示未记录，不用默认配置伪造加载结论', () => {
    // 旧记录可能确实没有加载过指令，前端不能根据新默认值推断。
    render(<ContextPanel context={null} stopReason={null} />);
    expect(screen.getByText(/未记录上下文数据/)).toBeInTheDocument();
    expect(screen.queryByText('已加载')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('模型输入预算占比')).not.toBeInTheDocument();
  });
  it.each(['missing', 'disabled'] as const)('状态 %s 与读取失败分开展示', (status) => {
    // 无文件和主动关闭都允许执行，但不应展示为成功读取。
    const instruction = {
      ...makeContext().instruction,
      status,
      content: null,
      sha256: null,
      size_bytes: null,
    };
    render(<ContextPanel context={makeContext({ instruction })} stopReason={null} />);
    expect(screen.getByText(status === 'missing' ? '未找到' : '已关闭加载')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('项目指令内容')).not.toBeInTheDocument();
  });
});

it('技能详情保留本轮指纹与完整原文，纯文本展示且默认折叠', () => {
  // 直接使用持久快照，目录后来发生变更也不能替换运行证据。
  const content = '---\nname: review-code\ndescription: 旧版本指导\n---\n<script>unsafe()</script>';
  const { container } = render(
    <ContextPanel
      context={makeContext({
        skills: [
          {
            name: 'review-code',
            description: '旧版本指导',
            source: '/skills/v1/SKILL.md',
            content,
            sha256: 'c'.repeat(64),
            size_bytes: 100,
          },
        ],
        skill_error: null,
      })}
      stopReason="final_answer"
    />,
  );
  expect(screen.getByText('/skills/v1/SKILL.md')).toBeInTheDocument();
  expect(screen.getByText('c'.repeat(64))).toBeInTheDocument();
  expect(screen.getByLabelText('技能 review-code 正文')).toHaveTextContent(
    '<script>unsafe()</script>',
  );
  expect(container.querySelector('script')).toBeNull();
  expect(container.querySelector('.skill-snapshot')).not.toHaveAttribute('open');
});

it('技能加载失败展示原因，空列表与旧记录缺省分别说明', () => {
  // 失败时不能显示“未选择”，否则用户会误以为选择没有生效。
  const { rerender } = render(
    <ContextPanel
      context={makeContext({
        skills: [],
        skill_error: {
          name: 'missing-skill',
          code: 'skill_not_found',
          message: '所选技能已不存在。',
        },
      })}
      stopReason="skill_not_found"
    />,
  );
  expect(screen.getByText('技能加载失败：missing-skill')).toBeInTheDocument();
  expect(screen.getByText('skill_not_found')).toBeInTheDocument();
  expect(screen.queryByText('本轮未加载技能。')).not.toBeInTheDocument();
  rerender(
    <ContextPanel context={makeContext({ skills: [], skill_error: null })} stopReason={null} />,
  );
  expect(screen.getByText('本轮未加载技能。')).toBeInTheDocument();
  rerender(<ContextPanel context={makeContext()} stopReason={null} />);
  expect(screen.getByText('此记录未保存技能快照，无法推断当时的加载情况。')).toBeInTheDocument();
});
