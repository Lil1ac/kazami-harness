import { useMutation, useQueryClient } from '@tanstack/react-query';
import { request } from '../api';
import type { RunIssue, IssueReview, ValidationStatus } from '../types';

/** 固定候选、队列归属和独立的两类验收。 */
export interface Candidate {
  run_id: string; // 候选运行。
  revision: number; // 工单条件版本。
  job: string; // 执行作业。
  session: string; // 关联会话。
  at: string; // 提交时间。
  status: string; // 执行进度。
  available: boolean; // 已建立运行记录才允许打开会话，排队、准备或启动前失败时为假。
  regression?: ValidationStatus; // 项目回归。
  error?: string; // 执行失败原因。
  review: IssueReview; // 仅本版的分项依据。
  repair: boolean; // 是否计入返修次数。
}
/** 列表及相似推荐共享的最小投影。 */
export interface Summary {
  id: string; // 工单编号。
  project_id: string; // 唯一修复仓库。
  title: string; // 实际现象首行。
  intake?: { stage: string; reason: string }; // 自动接单最新阶段及停止原因。
  group?: string; // 对应待办筛选。
  pr?: number; // GitHub 草稿编号。
  ci?: string; // 当前远端检查状态。
  owner?: string; // 人工接手记录。
  stage: string; // 服务端依据作业和人工处置推导的阶段。
  source: string; // 可选来源。
  latest: Candidate | null; // 最新有效候选。
  open: number; // 未关闭的意见数。
  updated_at: string; // 最近变更时间。
  matches?: string[]; // 相似推荐的关键词。
  score?: number; // 只用于排序。
}
/** 调查数据中的每条引用都绑定同一仓库和提交。 */
export interface Investigation {
  id: string; // 本次查询。
  project_id: string; // 可为另一个只读仓库。
  commit: string; // 固定版本。
  query: string; // 查询原文。
  hypothesis: string; // 维护者提出的假设。
  provider: string; // 生效检索插件。
  mode: string; // 查询方向。
  limited: boolean; // 是否达到容量限制。
  fallback: number; // 退回文本的 Python 文件数。
  cached: number; // 已缓存对象。
  indexed: number; // 新建解析记录。
  share: boolean; // 允许后续修复引用。
  answer?: { text: string; refs: number[]; model: string }; // 显式请求的模型推断。
  hits: {
    path: string;
    line: number;
    kind: string;
    symbol: string;
    caller: string;
    uncertain: boolean;
    test: boolean;
  }[]; // 固定行和关系。
}
/** 原始意见和人工回应，跨候选保留。 */
export interface Thread {
  id: string; // 意见编号。
  text: string; // 风险描述。
  source: string; // 判断来源。
  state: string; // 当前人工处置。
  blocking: boolean; // 阻止批准。
  run_id: string; // 原始运行。
  criterion_id: string; // 关联条件。
  path: string; // 原始路径。
  line?: number; // 原行号。
  end?: number; // 意见覆盖的最后一行。整块意见和单行人工意见可以不提供。
  side?: string; // 行号所属版本。
  severity?: string; // 模型严重级别。
  basis?: string; // 意见依据。
  suggestion?: string; // 处理建议。
  replies: { run_id: string; note: string; state: string }[]; // 已提交的回应。
}
/** 工单详情投影，不从对话记录反推状态。 */
export interface Book {
  source_url: string; // 外部适配器核对后的稳定工单链接，手工工单留空。
  id: string; // 独立工单标识。
  project_id: string; // 修复项目。
  version: number; // 元数据乐观锁。
  base_commit: string; // 不随分支移动。
  state: string; // 人工处置。
  summary: Summary; // 当前阶段。
  runs: Candidate[]; // 全部提交。
  revisions: RunIssue[]; // 条件历史。
  investigations: Investigation[]; // 调查快照。
  relations: Record<string, string>; // 显式关联。
  related: Summary[]; // 同项目建议。
  history: { action: string; at: string; detail: string }[]; // 人工及宿主事件。
  threads: Thread[]; // 跨轮意见。
  reviews: {
    run_id: string;
    at: string;
    model: string | null;
    attempts: number;
    strategy?: import('./reviewPolicy').ReviewStamp; // 发起模型审阅时签发的版本，核对证据时为空。
    elapsed_ms: number; // 本轮分析耗时，含模型等待。
    usage?: {total_tokens?: number}; // 模型回执提供的用量，缺失时不推算。
    findings: Thread[];
  }[]; // 独立审阅批次。
  materials: {
    id: string;
    kind: string;
    name: string;
    preview: string;
    share: boolean;
    locations: string[];
    signals: string[];
    observation?: { text: string };
    check_request_id?: string;
    side: string;
    at: string;
    run_id?: string;
    criterion_id?: string;
    sha256: string;
    patch?: string;
    bytes: number;
  }[]; // 原件不随页面下发。
  experiences: { memory_id: string; run_id: string }[]; // 记忆系统中的实际编号。
}
/** 行号映射保留原版和候选两侧。 */
export interface Block {
  anchor: string; // 完整补丁内唯一锚点。
  path: string; // 新路径。
  old_path: string; // 旧路径。
  old: number; // 原行起点。
  new: number; // 候选行起点。
  group: string; // 意图或未归组。
  origin: string; // 分组来源。
  text: string; // 完整文本块或二进制占位。
  previous_comments: string[]; // 上版同上下文意见。
}
/** 统一提交同源 JSON，不自动重试可能产生外部动作的请求。 */
export function send<T>(path: string, body: unknown, method = 'POST') {
  return request<T>(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}
/** 按组件提交时的 book 版本写入并在成功或冲突后重新读取服务端状态。 */
export function useChange(book: Book) {
  const cache = useQueryClient();
  return useMutation({
    mutationFn: /* 所有元数据写入共用版本约束。 */ ({
      path,
      body,
      method,
    }: {
      path: string;
      body: object;
      method?: string;
    }) =>
      send<Book>('/api/issues/' + book.id + '/' + path, { ...body, version: book.version }, method),
    onSettled: /* 变更可能撤销批准，同步失效运行页和审阅页。 */ async () => {
      await Promise.all(
        ['issue-book', 'issue-list', 'issue-review', 'issue-diff', 'issue-report'].map(
          /* 只刷新挂载的视图。 */ (key) => cache.invalidateQueries({ queryKey: [key] }),
        ),
      );
    },
  });
}
