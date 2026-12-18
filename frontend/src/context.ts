/** 已知指令加载状态文案；未知服务端状态由调用者按原始文本展示。 */
export const instructionStatusLabels: Record<string, string> = {
  loaded: '已加载',
  missing: '未找到',
  disabled: '已关闭加载',
  error: '加载失败',
};

/** 项目指令的受控错误说明，不包含宿主异常堆栈或不可信路径。 */
const instructionErrors: Record<string, string> = {
  project_instructions_too_large: '项目指令文件超过本次大小上限，未截断加载。',
  project_instructions_invalid_utf8: '项目指令不是有效的 UTF-8 文本。',
  project_instructions_unreadable: '无法读取项目指令文件，请检查文件权限。',
  project_instructions_outside_workspace: '项目指令路径指向工作区外部。',
  project_instructions_run_records_forbidden: '项目指令路径指向受保护的运行记录。',
  project_instructions_not_regular_file: '项目指令路径不是普通文件。',
  project_instructions_changed: '读取期间项目指令文件发生变化，请核对后重新提交。',
  project_instructions_invalid_path: '项目指令路径无效。',
};

/** 将已知 UTF-8 字节数转换为 KiB，最多保留三位小数；不解释为 token 数。 */
export function formatContextBytes(bytes: number): string {
  return `${(bytes / 1024).toLocaleString('zh-CN', { maximumFractionDigits: 3 })} KiB`;
}

/** 上下文变换来自持久化动作，归档文件读取结果和模型生成摘要是两类操作。 */
const actionLabels: Record<string, string> = {
  offload: '输出外置', mask: '旧结果遮蔽', summary: '结构化摘要', summary_failed: '摘要未采用',
  scope_fold: '已完成子任务折叠', deduplicate: '重复输出折叠',
};

/** 将动作 kind 与可选触发原因 reason 合并为中文短句，未知原因不用于推断真实操作。 */
export function contextActionLabel(kind: unknown, reason: unknown): string {
  if (kind === 'offload' && reason === 'read_checkpoint') return '归档早期只读结果';
  if (reason === 'input_budget') return '按输入预算缩减';
  if (reason === 'command_excerpt') return '命令日志摘录';
  return typeof kind === 'string' && Object.hasOwn(actionLabels, kind) ? actionLabels[kind] : '上下文变换';
}

/** 每个接纳的请求按最终投影拆成互斥来源，标签不采用模型或动态工具提供的名称。 */
const sourceLabels: Record<string, string> = {
  system: '系统消息', user: '用户与宿主消息', assistant: '助手消息', read_file: '文件读取',
  search_files: '文件搜索', run_command: '命令回执', read_context: '原文回读',
  other_tools: '其他工具', definitions: '工具定义', framing: 'JSON 外层结构',
};

/** 解析单次已接纳请求的 source_bytes。缺失、分类不全或计数异常时返回 null，避免误报总量。 */
export function inputSources(value: unknown) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const sources = Object.entries(value);
  if (sources.length !== Object.keys(sourceLabels).length) return null;
  const rows: { label: string; bytes: number }[] = []; // 只展示该次请求实际非空的分类。
  let total = 0;
  for (const [key, bytes] of sources) {
    if (!Object.hasOwn(sourceLabels, key) || !Number.isSafeInteger(bytes) || bytes < 0) return null;
    if (bytes > 0) rows.push({ label: sourceLabels[key], bytes });
    total += bytes;
  }
  if (!Number.isSafeInteger(total) || total === 0) return null;
  rows.sort(/* 最大来源优先，便于定位当前输入的主要开销。 */ (a, b) => b.bytes - a.bytes);
  return { total, rows };
}

/** 根据稳定原因码返回指令读取说明；未知码保持可见以便排查，不推断原因。 */
export function instructionErrorLabel(code: string): string {
  return instructionErrors[code] ?? `项目指令加载失败（${code}）。`;
}
