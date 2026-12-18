import type { SchedulerView } from './types';
import type {
  TeamView, TeamState,
  IntegrationView,
  IntegrationTarget,
  PermissionAction,
  PermissionState,
  PermissionPolicy,
  ArtifactRef,
  ConversationPage,
  LocalProjectOption,
  ConversationView,
  FollowupRequest,
  CreateRunRequest,
  EventsResponse,
  DiffResponse,
  ProjectReview,
  IssueReview,
  IssueDecision,
  IssueDraft,
  IssueIntake,
  OptionsResponse,
  RunView,
  DesktopRunSettings,
  ModelProvider,
  CustomProviderSettings,
  DiscoveredModel,
  ModelProbeResult,
  JobView,
  TaskSnapshot,
  ProjectFileTarget,
  ProjectFileListing,
  ProjectFileRange,
  ProjectFilePreview,
  ProjectFileSnapshot,
} from './types';
import type {
  RuntimeView,
  RuntimeInputRequest,
  RuntimeMessage,
  CommandOutput,
  CommandExecution,
} from './runtimeTypes';
import type { HookCatalog } from './hookTypes';
import type { AutomationDefinition, AutomationFire, AutomationGrant, AutomationList, AutomationNotification, AutomationReview, AutomationRule, AutomationSchedule } from './automationTypes';

/** 读取 target 下 directory 的一页项目文件，offset 从零开始；signal 用于取消已离开的请求。 */
export function listProjectFiles(
  target: ProjectFileTarget, directory: string, offset: number, signal?: AbortSignal,
): Promise<ProjectFileListing> {
  return request('/api/file-references/list', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, directory, offset }), signal,
  });
}

/** 预览 target 的 selection，返回可随普通消息提交核对的版本，不写项目文件。 */
export function previewProjectFile(
  target: ProjectFileTarget, selection: ProjectFileRange, signal?: AbortSignal,
): Promise<ProjectFilePreview> {
  return request('/api/file-references/preview', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, selection }), signal,
  });
}

/** 读取 runId 的第 index 项固定资料，index 从零开始；历史只读取本轮快照。 */
export function getProjectFileReference(
  runId: string, index: number, signal?: AbortSignal,
): Promise<ProjectFileSnapshot> {
  return request('/api/runs/' + encodeURIComponent(runId) + '/file-references/' + index, { signal });
}

/** 读取持久规则和调度状态，不恢复执行。 */
export function getAutomations(): Promise<AutomationList> {
  return request('/api/automations');
}

/** 新建definition或以rule当前版本完整替换，保存后保持暂停。 */
export function saveAutomation(definition: AutomationDefinition, rule?: AutomationRule): Promise<AutomationRule> {
  return request('/api/automations' + (rule ? '/' + rule.id : ''), { method: rule ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(rule ? { revision: rule.revision, definition } : definition) });
}

/** 对rule执行明确action；requestId由本次按钮动作生成，重试复用该编号。 */
export function automationAction(rule: AutomationRule, action: 'enable' | 'pause' | 'revoke' | 'stop' | 'run', requestId: string): Promise<AutomationRule> {
  return request(`/api/automations/${rule.id}/actions/${action}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision: rule.revision, request_id: requestId }) });
}

/** 预览schedule未来时间，不保存规则。 */
export function previewAutomation(schedule: AutomationSchedule): Promise<{ items: string[] }> {
  return request('/api/automations/preview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(schedule) });
}

/** 读取ruleId真实触发及作业历史。 */
export function getAutomationHistory(ruleId: string): Promise<{ items: AutomationFire[] }> {
  return request(`/api/automations/${ruleId}/history`);
}

/** 读取ruleId当前授权审核内容和指纹，不授予权限。 */
export function getAutomationReview(ruleId: string): Promise<AutomationReview> {
  return request(`/api/automations/${ruleId}/review`);
}

/** 为ruleId保存grant精确持续许可，宿主关闭时由后端拒绝。 */
export function grantAutomation(ruleId: string, grant: AutomationGrant): Promise<AutomationRule> {
  return request(`/api/automations/${ruleId}/grant`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(grant) });
}

/** 读取持久收件箱；刷新不重复弹出原生通知。 */
export function getAutomationNotifications(): Promise<{ items: AutomationNotification[] }> {
  return request('/api/automation-notifications');
}

/** 将id通知明确标为已读，重复操作幂等。 */
export function readAutomationNotification(id: string): Promise<AutomationNotification> {
  return request(`/api/automation-notifications/${id}/read`, { method: 'POST' });
}

/** 读取已登记 projectId 的规则；返回当前定义，不执行脚本。 */
export function getHooks(projectId: string): Promise<HookCatalog> {
  return request(`/api/hooks?project_id=${encodeURIComponent(projectId)}`);
}

/** 对当前定义 key/fingerprint 审核或启停；返回新目录，定义变化由后端拒绝。 */
export function reviewHook(projectId: string, key: string, fingerprint: string, action: 'trust' | 'enable' | 'disable'): Promise<HookCatalog> {
  return request(`/api/hooks/review?project_id=${encodeURIComponent(projectId)}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key, fingerprint, action }),
  });
}

/** 读取 runId 控制与父子命令；返回持久快照，不触发执行。 */
export function getRuntime(runId: string): Promise<RuntimeView> {
  return request(`/api/runs/${encodeURIComponent(runId)}/runtime`);
}

/** 幂等提交 runId 的固定 body；请求失败时调用方保留同一编号重试。 */
export function sendRuntimeInput(
  runId: string,
  body: RuntimeInputRequest,
): Promise<RuntimeMessage> {
  return request(`/api/runs/${encodeURIComponent(runId)}/inputs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** 请求 runId 在安全边界暂停；requestId 重试保持，返回值不代表进程已停止。 */
export function pauseRuntime(
  runId: string,
  requestId: string,
): Promise<NonNullable<RuntimeView['state']>> {
  return request(`/api/runs/${encodeURIComponent(runId)}/pause`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId }),
  });
}

/** 撤回 runId 尚未投递的 messageId；已处理内容不能撤销。 */
export function retractRuntimeInput(runId: string, messageId: string): Promise<RuntimeMessage> {
  return request(`/api/runs/${encodeURIComponent(runId)}/inputs/${encodeURIComponent(messageId)}`, {
    method: 'DELETE',
  });
}

/** 读取 runId 中 commandId 的 owner/stream 输出，offset 为原始字节游标，每页至多 32 KiB。 */
export function getCommandOutput(
  runId: string,
  commandId: string,
  owner: string,
  stream: string,
  offset: number,
): Promise<CommandOutput> {
  return request(
    `/api/runs/${encodeURIComponent(runId)}/commands/${encodeURIComponent(commandId)}/output?owner_run_id=${encodeURIComponent(owner)}&stream=${stream}&offset=${offset}&max_bytes=32768`,
  );
}

/** 停止 runId 直属 owner 的 commandId 并等待真实清理；不接受系统 PID。 */
export function stopCommand(
  runId: string,
  commandId: string,
  owner: string,
): Promise<{ command: CommandExecution; result: NonNullable<CommandExecution['result']> }> {
  return request(
    `/api/runs/${encodeURIComponent(runId)}/commands/${encodeURIComponent(commandId)}/stop?owner_run_id=${encodeURIComponent(owner)}`,
    { method: 'POST' },
  );
}

/** 明确投递 runId 会话中未自动入队的下一轮要求；返回已有或新建的原队列作业。 */
export function dispatchNextInput(
  runId: string,
  requestId: string,
): Promise<{ job: JobView | null }> {
  return request(`/api/runs/${encodeURIComponent(runId)}/dispatch-next`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId }),
  });
}



/** 读取runId同仓库的已登记目标；只读，不创建或切换代码分支。 */
export function getIntegrationTargets(runId: string, parentRunId?: string): Promise<{ items: IntegrationTarget[] }> {
  return request(`/api/runs/${runId}/integration-targets${parentRunId ? `?parent_run_id=${encodeURIComponent(parentRunId)}` : ''}`);
}

/** 读取runId所属会话全部固定采纳历史；不重放副作用。 */
export function getIntegrations(runId: string, parentRunId?: string): Promise<{ items: IntegrationView[] }> {
  return request(`/api/runs/${runId}/integrations${parentRunId ? `?parent_run_id=${encodeURIComponent(parentRunId)}` : ''}`);
}

/** 创建requestId标识的集成准备；targetId只能引用已登记项目，重试保持编号。 */
export function createIntegration(
  runId: string,
  targetId: string,
  requestId: string,
  parentRunId?: string,
  sourceRunIds?: string[],
): Promise<IntegrationView> {
  return request(`/api/runs/${runId}/integrations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target_id: targetId, request_id: requestId, ...(parentRunId ? { parent_run_id: parentRunId } : {}), ...(sourceRunIds?.length ? { source_run_ids: sourceRunIds } : {}) }),
  });
}

/** 读取固定path的三方正文及最终差异；二进制或超大正文为null。 */
export function getIntegrationFile(
  id: string,
  path: string,
): Promise<{
  base: string | null;
  target: string | null;
  source: string | null;
  candidate: string | null;
  diff: string;
}> {
  return request(`/api/integrations/${id}/file?path=${encodeURIComponent(path)}`);
}

/** 提交针对value版本的一次明确action；批准绑定具体差异，不授予后续任意动作。 */
export function integrationAction(
  value: IntegrationView,
  action: string,
  requestId: string,
  confirmEffect = false,
): Promise<IntegrationView> {
  return request(`/api/integrations/${value.id}/actions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      action,
      request_id: requestId,
      expected_revision: value.revision,
      fingerprint: value.fingerprint,
      confirm_effect: confirmEffect,
    }),
  });
}

/** 按value版本解决一个path冲突；edit允许空正文，其余选择不发送content。 */
export function resolveIntegration(
  value: IntegrationView,
  path: string,
  choice: 'target' | 'source' | 'edit' | 'delete',
  content: string,
  requestId: string,
): Promise<IntegrationView> {
  return request(`/api/integrations/${value.id}/resolutions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      request_id: requestId,
      expected_revision: value.revision,
      resolutions: [{ path, choice, ...(choice === 'edit' ? { content } : {}) }],
    }),
  });
}

/** 读取runId的权限与分页历史；historical=true固定当轮，不创建审批或作业。 */
export function getPermissions(
  runId: string,
  historical = false,
  offset = 0,
): Promise<{
  state: PermissionState;
  policy: PermissionPolicy;
  items: PermissionAction[];
  total: number;
}> {
  return request(`/api/runs/${runId}/permissions?historical=${historical}&offset=${offset}`);
}

/** 保存桌面默认设置并返回最新能力；只影响之后提交的任务，不改变活动任务快照。 */
export function saveDesktopSettings(
  config: DesktopRunSettings,
  downloadsDirectory: string,
): Promise<OptionsResponse> {
  return request('/api/desktop/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ config, downloads_directory: downloadsDirectory }),
  });
}

/** 保存 definition 与可选 secret；edit 缺省时新建。返回标识和更新后的公开选项。 */
export function saveCustomProvider(definition: CustomProviderSettings, secret?: string, edit?: {
  provider: ModelProvider; version: string;
}): Promise<{ provider: ModelProvider; options: OptionsResponse }> {
  return request('/api/desktop/model-providers' + (edit ? '/' + edit.provider : ''), {
    method: edit ? 'PUT' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ definition, secret, version: edit?.version }),
  });
}

/** 读取 provider 在 version 对应端点的模型列表；返回 ID 和用途，发现结果由用户选择后保存。 */
export function discoverModels(provider: ModelProvider, version: string): Promise<{ models: DiscoveredModel[] }> {
  return request('/api/model-providers/' + provider + '/discover', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version }),
  });
}

/** 用固定合成消息探测已登记连接 provider 的 requestedModel；version 用于校验端点，返回逐项状态。 */
export function probeModelProvider(provider: ModelProvider, version: string, requestedModel: string): Promise<ModelProbeResult> {
  return request('/api/model-providers/' + provider + '/probe', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version, requested_model: requestedModel }),
  });
}

/** 由原生宿主处理用户点击的 url；下载/定位仅接受已登记产物，外链只开放网页与邮件。 */
export function desktopAction(
  action: 'download' | 'reveal' | 'external',
  url: string,
): Promise<{ filename?: string; path?: string; opened?: boolean }> {
  return request(`/api/desktop/${action}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  });
}

/** HTTP 请求失败；message 使用后端受控文案，code 用于稳定分类。 */
export class ApiError extends Error {
  readonly code: string; // 后端稳定错误码或 network_error。
  readonly status: number; // HTTP 状态，网络错误为 0。
  readonly details: { conflicts?: import('./types').MemoryConflict[]; session_id?: string } | null; // 同项目冲突审阅信息，其他错误为空。
  /** 根据安全提示与状态构建错误；参数不应包含密钥，返回 Error 实例。 */
  constructor(message: string, code: string, status: number, details: ApiError['details'] = null) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
    this.status = status;
    this.details = details;
  }
}

/** 请求同源 API 并返回 JSON；signal 用于页面离开时停止读取，不取消后台任务。 */
export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, cache: 'no-store' }); // API状态可变，恢复后不能沿用浏览器缓存的410。
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError('无法连接本地服务，请确认服务仍在运行。', 'network_error', 0);
  }
  if (!response.ok) {
    const body = await response
      .json()
      .catch(/* 非 JSON 失败使用固定提示，不回显 HTML。 */ () => null);
    throw new ApiError(
      body?.error?.message || '请求未完成，请稍后重试。',
      body?.error?.code || 'http_error',
      response.status,
      body?.error?.details || null,
    );
  }
  return response.json() as Promise<T>;
}

/** 读取宿主允许的工作区、验收器和默认配置；可传 AbortSignal 中止本次请求。 */
export function getOptions(signal?: AbortSignal): Promise<OptionsResponse> {
  return request('/api/options', { signal });
}

/** 读取作业状态；只观察，不重新投递或调用模型。 */
export function getJob(id: string): Promise<JobView> {
  return request('/api/jobs/' + encodeURIComponent(id));
}

/** 只读parentId直属childId的轨迹和报告；after为子事件序号，offset为报告UTF-8字节偏移。 */
export function getSubagent(
  parentId: string,
  childId: string,
  after = 0,
  offset = 0,
  signal?: AbortSignal,
): Promise<import('./types').SubagentDetail> {
  return request(
    `/api/runs/${encodeURIComponent(parentId)}/subagents/${encodeURIComponent(childId)}?after=${after}&offset=${offset}`,
    { signal },
  );
}

/** 停止parentId直属childId并等待封存；重复调用返回原终态，不停止父或兄弟研究。 */
export function cancelSubagent(
  parentId: string,
  childId: string,
): Promise<{ subagent: import('./types').SubagentRecord }> {
  return request(
    `/api/runs/${encodeURIComponent(parentId)}/subagents/${encodeURIComponent(childId)}/cancel`,
    { method: 'POST' },
  );
}

/** 返回后台清单与暂停状态，供后台中心刷新。 */
export function getJobs(): Promise<{ items: JobView[]; paused: boolean; scheduler: SchedulerView }> {
  return request('/api/jobs');
}

/** 明确执行作业 action；resolve 表示用户已核对进程及目录。 */
export function jobAction(id: string, action: 'cancel' | 'resolve'): Promise<JobView> {
  return request(`/api/jobs/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
}

/** 明确接续中断作业 id。requestId 用于同请求重试，revision 绑定用户看到的核对结果。 */
export function recoverJob(id: string, requestId: string, revision: string): Promise<JobView> {
  return request(`/api/jobs/${encodeURIComponent(id)}/recover`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId, expected_revision: revision }),
  });
}

/** 明确恢复重启后保留的队列，结果待核对的资源继续局部阻塞。 */
export function resumeQueue(): Promise<{ paused: boolean }> {
  return request('/api/queue/resume', { method: 'POST' });
}

/** 读取任务；historical 为 true 时只读当轮固定快照。 */
export function getTasks(runId: string, historical = false): Promise<TaskSnapshot> {
  return request(`/api/runs/${encodeURIComponent(runId)}/tasks?historical=${historical}`);
}

/** 人工任务变更；body 携带稳定请求编号及编辑时的任务版本，返回精简回执。 */
export function mutateTask(runId: string, body: object, create = false): Promise<object> {
  return request(`/api/runs/${encodeURIComponent(runId)}/tasks`, {
    method: create ? 'POST' : 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** 提交新任务，返回已登记视图；失败时调用方保留表单内容。 */
export function createRun(
  body: CreateRunRequest,
  requestId: string = crypto.randomUUID(),
): Promise<JobView> {
  return request('/api/jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId, create: body }),
  });
}

/** 仅解析 body 原文，signal 可取消当前等待，返回可编辑草稿或必须澄清的问题。 */
export function understandIssue(body: IssueIntake, signal: AbortSignal): Promise<{
  draft: IssueDraft | null; // 存在歧义时不会生成半成品工单。
  questions: string[]; // 用户可在原文或补充栏中逐个回答。
}> {
  return request('/api/issues/understand', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
}

/** 请求 runId 对应的只读修复报告，signal 用于取消过期轮次读取，不触发模型或测试。 */
export function getRepairReport(runId: string, signal: AbortSignal): Promise<import('./types').RepairReport> {
  return request('/api/runs/' + encodeURIComponent(runId) + '/issue/report', { signal });
}

/** 读取单次任务快照；不会触发模型调用。 */
export function getRun(runId: string, signal?: AbortSignal): Promise<RunView> {
  return request(`/api/runs/${encodeURIComponent(runId)}`, { signal });
}

/** 幂等请求后台取消；成功返回仍可能处于清理中的视图。 */
export function cancelRun(runId: string): Promise<RunView> {
  return request(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' });
}

/** 从 after 之后读取最多 limit 条事件；用于初次加载、缺口补齐和历史展开。 */
export function getEvents(
  runId: string,
  after: number,
  limit = 100,
  signal?: AbortSignal,
): Promise<EventsResponse> {
  return request(
    `/api/runs/${encodeURIComponent(runId)}/events?${new URLSearchParams({ after: String(after), limit: String(limit) })}`,
    { signal },
  );
}

/** 生成受控产物 URL；preview=false 时后端以附件提供，路径仍由后端校验。 */
export function artifactUrl(runId: string, artifact: ArtifactRef, preview = false, parentRunId?: string): string {
  const query = new URLSearchParams({ location: artifact.location, path: artifact.path });
  if (preview) query.set('preview', 'true');
  if (parentRunId) query.set('parent_run_id', parentRunId);
  return `/api/runs/${encodeURIComponent(runId)}/artifacts?${query}`;
}

/** 返回 runId 内 version 的 Markdown 附件地址；版本从 1 开始，下载不发起执行或改变批准。 */
export function planMarkdownUrl(runId: string, version: number): string {
  return artifactUrl(runId, { location: 'run', path: `plans/v${version}.md`, kind: 'file' });
}

/** 请求 UTF-8 有界文本预览；二进制或不可读文件由后端给出明确错误。 */
export function previewArtifact(
  runId: string,
  artifact: ArtifactRef,
  parentRunId?: string,
): Promise<{ content: string; truncated: boolean; size_bytes: number; encoding: 'utf-8' }> {
  return request(artifactUrl(runId, artifact, true, parentRunId));
}

/** 把未知异常转为用户可读文案；不把对象或堆栈直接写进页面。 */
export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '操作未完成，请重试。';
}

/** 读取任务保存的代码补丁预览；signal 只取消下载，不影响工作树或后台任务。 */
export function getDiff(runId: string, signal?: AbortSignal): Promise<DiffResponse> {
  return request(`/api/runs/${encodeURIComponent(runId)}/diff`, { signal });
}

/** 生成完整补丁附件 URL；即使任务工作树已丢弃也从运行证据下载。 */
export function patchUrl(runId: string, parentRunId?: string): string {
  return `/api/runs/${encodeURIComponent(runId)}/patch${parentRunId ? `?parent_run_id=${encodeURIComponent(parentRunId)}` : ''}`;
}

/** 明确记录人工审阅；keep 只保留工作树，discard 仅移除本任务工作树，均不合并代码。 */
export function reviewRun(runId: string, decision: 'keep' | 'discard'): Promise<ProjectReview> {
  return request(`/api/runs/${encodeURIComponent(runId)}/review`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision }),
  });
}

/** 读取终止任务的审阅记录；宿主可为重启遗留 pending 状态补捕获一次，不恢复任务执行。 */
export function getProjectReview(runId: string, signal?: AbortSignal): Promise<ProjectReview> {
  return request(`/api/runs/${encodeURIComponent(runId)}/review`, { signal });
}

/** 查询 runId 的逐项验证和人工决定，signal 用于离开页面时中断读取。 */
export function getIssueReview(runId: string, signal?: AbortSignal): Promise<IssueReview> {
  return request(`/api/runs/${encodeURIComponent(runId)}/issue`, { signal });
}

/** 以已确认的 version 运行原版本和候选检查；requestId 为同一次操作的重试标识。 */
export function runIssueChecks(
  runId: string,
  version: number,
  requestId: string,
  retryTransient = false, // 明确勾选才允许单批一次临时故障重试。
  dockerImage: string | null = null, // 仅用户确认的本地不可变镜像 ID，null 在本机执行。
): Promise<IssueReview> {
  return request(`/api/runs/${encodeURIComponent(runId)}/issue/checks?wait=false`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version, request_id: requestId, retry_transient: retryTransient, docker_image: dockerImage }),
  });
}

/** 将该运行的审阅决定和证据版本交给宿主，返回已保存的工单审阅记录。 */
export function decideIssue(runId: string, decision: IssueDecision): Promise<IssueReview> {
  return request(`/api/runs/${encodeURIComponent(runId)}/issue/decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(decision),
  });
}

/** 读取某运行所属会话，不启动执行；signal只取消HTTP读取。 */
export function getConversation(runId: string, signal?: AbortSignal): Promise<ConversationView> {
  return request(`/api/runs/${encodeURIComponent(runId)}/conversation`, { signal });
}

/** 幂等追加新要求，成功返回新轮或原请求对应运行；禁止自动换请求编号重试。 */
export function createFollowup(runId: string, body: FollowupRequest): Promise<JobView> {
  return request('/api/jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: body.request_id, parent_run_id: runId, followup: body }),
  });
}

/** 打开原生目录窗口，返回临时selection草稿或取消；不会立即登记项目或创建任务。 */
export function pickProject(): Promise<{
  cancelled: boolean;
  selection: import('./types').ProjectSelection | null;
}> {
  return request('/api/projects/pick', { method: 'POST' });
}

/** 用10分钟内的selectionId确认绑定并保存label；同目录复用已有项目，失败保留表单。 */
export function createProject(selectionId: string, label: string): Promise<LocalProjectOption> {
  return request('/api/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ selection_id: selectionId, label }),
  });
}

/** 把id项目重命名为label；只修改名称，保留绑定目录、运行设置和会话归属。 */
export function renameProject(id: string, label: string): Promise<LocalProjectOption> {
  return request('/api/projects/' + encodeURIComponent(id), {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ label }),
  });
}

/** 重新核验已登记项目id并更新最近时间；只读打开，不调用模型。 */
export function openProject(id: string): Promise<LocalProjectOption> {
  return request('/api/projects/' + encodeURIComponent(id) + '/open', { method: 'POST' });
}

/** 保存项目下一轮使用的测试设置；空命令清空，保存动作不执行程序。 */
export function saveProjectSettings(
  id: string,
  command: string,
  seconds: number,
  pythonExecutable = '', // 空白清除项目解释器，按 PATH 查找。
  projectOptions?: Pick<LocalProjectOption, 'issue_commands' | 'search_provider' | 'issue_auto_repair' | 'issue_repeat_limit'>, // Git 项目的检查和检索实现。
): Promise<LocalProjectOption> {
  return request('/api/projects/' + encodeURIComponent(id) + '/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      test_command: command,
      test_timeout_seconds: seconds,
      python_executable: pythonExecutable,
      ...projectOptions,
    }),
  });
}

/** 查询会话页；默认全项目、offset=0、limit=20，按最新轮状态筛选，只读不执行。 */
export function getConversations(
  filters: {
    projectId?: string;
    offset?: number;
    limit?: number;
    status?: string;
    state?: string;
    query?: string;
    ungrouped?: boolean;
  } = {},
  signal?: AbortSignal,
): Promise<ConversationPage> {
  const query = new URLSearchParams({
    offset: String(filters.offset || 0),
    limit: String(filters.limit || 20),
  });
  if (filters.projectId) query.set('project_id', filters.projectId);
  if (filters.status) query.set('status', filters.status);
  if (filters.state) query.set('state', filters.state);
  if (filters.query) query.set('q', filters.query);
  if (filters.ungrouped) query.set('ungrouped', 'true');
  return request('/api/conversations?' + query, { signal });
}

/** 读取 scope 绑定的当前项目列表或当前运行候选；只读，不启动执行。 */
export function getMemories(scope: string, params = ''): Promise<import('./types').MemoryPage> {
  return request('/api/' + scope + '/memories' + params);
}

/** 保存或更新 scope 的记忆；body 发送后保持编号及载荷一致，返回服务端修订。 */
export function mutateMemory(
  scope: string,
  id: string | null,
  body: object,
): Promise<import('./types').MemoryEntry> {
  return request('/api/' + scope + '/memories' + (id ? '/' + encodeURIComponent(id) : ''), {
    method: id ? 'PATCH' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** 读取 scope 中 id 的不可变修订；仅供人工追溯，不把旧正文注入活动运行。 */
export function getMemoryRevisions(
  scope: string,
  id: string,
): Promise<{ items: import('./types').MemoryEntry[] }> {
  return request('/api/' + scope + '/memories/' + encodeURIComponent(id) + '/revisions');
}

/** 读取 projectId 的主题、候选来源及整理列表；页面打开不会发起模型请求。 */
export function getMemoryLibrary(projectId: string): Promise<import('./types').MemoryLibrary> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-library');
}

/** 回读 projectId 中 reference 的原始历史摘录和定位信息。 */
export function getMemoryEvidence(projectId: string, reference: string): Promise<import('./types').MemoryEvidenceRef & { text: string }> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-evidence/' + encodeURIComponent(reference));
}

/** 按 projectId 和 id 获取整理详情；只读，已删除来源不返回正文。 */
export function getMemoryConsolidation(projectId: string, id: string): Promise<import('./types').MemoryConsolidation> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-consolidations/' + encodeURIComponent(id));
}

/** 将 projectId 下所选 runIds 以稳定 requestId 接纳到后台队列。 */
export function startMemoryConsolidation(projectId: string, requestId: string, runIds: string[]): Promise<JobView> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-consolidations', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId, run_ids: runIds }),
  });
}

/** 提交 id 的明确审阅选择 selected；空数组拒绝整份草案。 */
export function reviewMemoryConsolidation(projectId: string, id: string, requestId: string, selected: number[]): Promise<import('./types').MemoryConsolidation> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-consolidations/' + encodeURIComponent(id) + '/review', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ request_id: requestId, selected }),
  });
}

/** 保存 projectId 的空闲整理选择 idleEnabled，返回宿主确认值。 */
export function configureMemoryConsolidation(projectId: string, idleEnabled: boolean): Promise<{ idle_enabled: boolean }> {
  return request('/api/projects/' + encodeURIComponent(projectId) + '/memory-consolidation-settings', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ idle_enabled: idleEnabled }),
  });
}

/** 读取id会话的管理信息；回收站和清理墓碑仍可读取，不返回消息正文。 */
export function getConversationManagement(
  id: string,
): Promise<import('./types').ConversationManagement> {
  return request('/api/conversations/' + encodeURIComponent(id));
}

/** 按id和body中的稳定请求编号修改管理状态；不提交执行目录或模型配置。 */
export function manageConversation(
  id: string,
  body: object,
  purge = false,
): Promise<import('./types').ConversationManagement> {
  return request('/api/conversations/' + encodeURIComponent(id), {
    method: purge ? 'DELETE' : 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** 对body明确选中的当前页会话批量整理；逐项返回成功或受控失败，不包含彻底删除。 */
export function manageConversationBatch(body: object): Promise<{
  items: {
    session_id: string;
    success: boolean;
    conversation?: import('./types').ConversationManagement;
    error?: { code: string; message: string };
  }[];
}> {
  return request('/api/conversations/batch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** 读取parentId登记的childId固定补丁预览；只读取证据，全文保存在宿主快照。 */
export function getSubagentDiff(parentId: string, childId: string): Promise<{ content: string; truncated: boolean }> {
  return request(`/api/runs/${parentId}/subagents/${childId}/diff`);
}

/** 明确丢弃parentId登记的childId工作树；固定报告、补丁和采纳历史仍保留。 */
export function discardSubagentWorkspace(parentId: string, childId: string): Promise<ProjectReview> {
  return request(`/api/runs/${parentId}/subagents/${childId}/review`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision: 'discard' }),
  });
}


/** 读取runId团队；historical=true强制当轮固定快照，读取不唤醒成员。 */
export function getTeam(runId: string, historical = false): Promise<TeamView> {
  return request(`/api/runs/${runId}/team?historical=${historical}`);
}

/** 提交版本化用户指示或管理决定；requestId重试沿用，wake仅显式请求一次负责人续轮。 */
export function teamAction(runId: string, body: {
  request_id: string; // 同内容重试稳定编号。
  expected_revision: number; // 实际审阅版本。
  action: 'message' | 'stop' | 'discard' | 'confirm_stopped'; // 固定管理操作。
  recipient?: string; // 默认负责人。
  content?: string; // 不提供权限的消息正文。
  wake?: boolean; // 空闲时通过既有队列继续一次。
}): Promise<{ team: TeamState; job?: JobView | null }> {
  return request(`/api/runs/${runId}/team/actions`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
}

/** 持久保存启动后继续未开始请求的明确选择；不恢复当前暂停，不批准旧动作。 */
export function configureQueue(resumeOnStart: boolean): Promise<SchedulerView> {
  return request('/api/queue/settings', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ resume_on_start: resumeOnStart }),
  });
}
