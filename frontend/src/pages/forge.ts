import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { IssueDelivery } from '../types';
import { request } from '../api';
import { send } from './issueBook';

/** 当前项目的仓库身份与同步策略。 */
export interface Binding {
  project: string; // 本地项目。
  connection: string; // 授权别名。
  repo: string; // 远端全名。
  base: string; // 已核对分支。
  prefix: string; // 专用修复分支前缀。
  minutes: number; // 零表示仅手动同步。
  version: string; // 设置修订。
  enabled: boolean; // 暂停后不能发布。
  permissions: { push?: boolean; pull?: boolean }; // 仓库侧权限，实际还受 token 限制。
}
/** 宿主在保存时校验的接单授权。 */
export interface IntakePolicy {
  mode: 'manual' | 'analyze' | 'start'; // 仅收集、分析建单或额外投递首修。
  batch: number; // 每次同步的分析上限。
  turns: number; // 每次修复的模型轮数上限。
  tools: number; // 每次修复的工具次数上限。
  seconds: number; // 每次修复最长秒数。
  repairs: number; // 全工单返修上限。
  delivery: IssueDelivery; // 可交付文件和测试策略。
  checks: string[]; // 自动差分检查的明确授权集合。
}
/** 仅同步当前空间符合两项筛选的缺陷。 */
export interface TapdRule {
  project: string; // 绑定的项目。
  owner: string; // 按单个人名或账号精确匹配。
  statuses: string[]; // 已明确选择的状态原值。
  minutes: number; // 零为仅手动同步。
  version: string; // 暂停和重启都会换版。
  enabled: boolean; // 仅主动开启才可运行。
  intake: IntakePolicy; // 项目授权。
}
/** 已发现尚未建单的来源对象。 */
export interface PendingIssue {
  id: string; // 独立于平台的本地待办编号。
  version: string; // 用户实际看到的这一版问题。
  source: 'github' | 'tapd'; // 决定选用的读取器。
  project: string; // 关联的 Git 项目。
  number: number | string; // TAPD 编号始终以字符串保存。
  title: string; // 已脱敏标题。
  url: string; // 由已验证的绑定构造。
  stage: 'manual' | 'pending' | 'analyzing' | 'questions' | 'error'; // 可操作性取决于当前状态。
  questions: string[]; // 模型提出的阻塞问题。
  error: string; // 仅展示受控的失败原因。
}
/** 自动化的可选动作与版本。 */
export interface Rule {
  intake: IntakePolicy; // 新单处理范围。
  project: string; // 所属项目。
  label: string; // 指定的 Issue 标签。
  enabled: boolean; // 保存后默认暂停。
  version: string; // 规则授权代次。
  issues: boolean; // 发现待处理 Issue。
  comments: boolean; // 提醒新增评论。
  reviews: boolean; // 提醒远端审阅。
  ci: boolean; // 失败告警。
  repair: boolean; // 已授权的自动返修。
  merged: boolean; // 合并通知。
}
/** 项目授权访问的单一 TAPD 空间，不下发加密存储键。 */
export interface TapdBinding {
  project: string; // 本地 Git 项目。
  workspace_id: string; // 不经浮点数转换的远端空间编号。
  name: string; // 当前空间名称。
  alias: string; // Web 凭据前缀或桌面显示名。
  version: string; // 更换绑定时使旧表单失效。
}

/** 公开的连接状态和可见待办，不含凭据。 */
export interface ForgeOptions {
  tapd_enabled: boolean; // 与 GitHub 发布授权独立。
  tapd: TapdBinding[]; // 可见的项目与空间映射。
  enabled: boolean; // 插件已加载。
  desktop: boolean; // 桌面加密可用入口。
  webhook: boolean; // 配置了独立接收器。
  accounts: { id: string; login: string; version: string }[]; // 已校验身份。
  bindings: Binding[]; // 当前项目绑定。
  rules: Rule[]; // 待审核与启用的规则。
  events: {
    id: string; // 投递去重标识。
    project: string; // 只在对应项目下展示。
    kind: string; // GitHub 事件类型。
    status: 'pending' | 'queued' | 'done' | 'cancelled' | 'failed' | 'superseded'; // 本次同步进度与终态。
    at: string; // 最近一次状态变化时间。
  }[];
  pending: PendingIssue[]; // 尚未建单。
  tapd_rules: TapdRule[]; // 处理人同步规则。
  available_checks: Record<string, Record<string, string[]>>; // 项目到已登记名称和具体参数的映射。
  automatic_checks: boolean; // 当前宿主是否允许自动执行登记检查。
  notices: {
    id: string; // 按通知编号标为已读，不改变工单状态。
    issue: string; // 点击时使用的本地工单编号。
    project: string; // 同一来源编号可存在于不同项目中。
    source: string; // 与工单列表相同的来源和业务编号，手工单可为空。
    run?: string | null; // 有关联运行时直接定位对应候选。
    title: string; // 触发此次提醒的事件。
    detail: string; // 工单摘要或需处理的原因。
  }[];
}
/** 外部材料的独立修订。 */
export interface Revision {
  id: string; // 修订标识。
  kind: string; // 原文、评论或审阅。
  author: string; // 提交人。
  body: string; // 脱敏内容。
  updated: string; // 远端时间。
  title?: string; // Issue 标题。
  state?: string; // 远端状态。
  labels?: string[]; // 远端标签。
  sha?: string; // 意见指向的提交。
  path?: string; // 审阅路径。
  line?: number; // 审阅行。
}
/** 固定候选的发布记录，编辑后须重新生成。 */
export interface Preview {
  id: string; // 本次预览。
  run: string; // 候选来源。
  repo: string; // 远端仓库。
  base: string; // 目标分支。
  base_sha: string; // 冻结的目标提交。
  branch: string; // 专用分支。
  previous?: string; // 上一版预期提交。
  message: string; // 本次提交说明。
  title: string; // 对外标题。
  body: string; // 对外正文。
  fingerprint: string; // 完整内容指纹。
  state: string; // 当前步骤。
  number?: number; // 已关联 PR。
  commit?: string; // 实际生成的提交。
  pushed?: boolean; // 核对后确认远端分支已指向本次提交。
}
/** 一项真实检查及其基线。 */
interface Check {
  id: string; // 本次检查的不可变键。
  name: string; // 远端名称。
  head: string; // PR 头。
  target: string; // 检查对象，可能是临时合并版本。
  state: string; // 原始状态。
  detail: string; // 日志摘要。
  reason: string; // 失败分类。
  attempt: number; // 重跑批次。
  url: string; // 远端详情。
  started?: string; // 远端开始时间。
  finished?: string; // 远端结束时间。
}
/** 本地验收之外的托管证据。 */
export interface Delivery {
  source?: { number: number; state: string; title: string; labels: string[] }; // 外部原文。
  revisions: Revision[]; // 资料与意见。
  checks: Check[]; // 当前版本检查。
  history: Check[]; // 包含过期批次。
  publications: Preview[]; // 本地发布记录。
  steps: { id: string; state: string; at: string; commit?: string }[]; // 发布回执。
  repair_limit: number; // 工单共享上限。
  spent: number; // 跨轮返修消耗。
  pr?: {
    number: number;
    run: string;
    head: string;
    ci: string;
    state: string;
    changed: boolean;
    actual?: string;
    eligible: boolean;
    evidence: string;
    gaps: string[];
  }; // 当前远端头。
  handoff?: { owner: string; note: string; action: string; version: string }; // 当前接手情况。
  transfers: { id: string; owner: string; action: string; note: string; at: string }[]; // 交接记录。
}
/** 共享已脱敏的托管工作台数据，组件无须各自请求。 */
export function useForge(enabled = true) {
  return useQuery({
    queryKey: ['forge'],
    enabled,
    queryFn: /* 只读本机。 */ () => request<ForgeOptions>('/api/forge'),
    refetchInterval: 15000,
    retry: false,
  });
}
/** 一次显式动作用同一缓存刷新规则，禁止写请求自动重试。 */
export function useForgeAction<T = unknown>() {
  const cache = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: /* 只提交同源业务路由。 */ ({
      path,
      body = {},
      method = 'POST',
    }: {
      path: string;
      body?: unknown;
      method?: string;
    }) => send<T>('/api/forge/' + path, body, method),
    onSettled: /* 远端调用失败时也要回读本地步骤。 */ async () => {
      await Promise.all(
        ['forge', 'delivery', 'issue-list', 'issue-book', 'jobs'].map(
          /* 只失效工作台视图。 */ (key) => cache.invalidateQueries({ queryKey: [key] }),
        ),
      );
    },
  });
}
