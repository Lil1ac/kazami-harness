import { useEffect, useState, useRef } from 'react';
import { Alert, Button, Checkbox, Form, Input, Select, Segmented } from 'antd';
import { ArrowUpOutlined, AuditOutlined, FormOutlined, SettingOutlined } from '@ant-design/icons';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router';
import { createRun, errorMessage } from '../api';
import { useConfigDraft, effectiveConfig } from '../config';
import type {
  LocalProjectOption,
  OptionsResponse,
  CreateRunRequest,
  IssueDraft,
  ProjectFileTarget,
} from '../types';
import { modelChoices, modelChoiceValue, modelLabel, modelVersions } from '../modelSelection';
import { hasService } from '../composition';
import { SkillSelector } from './SkillSelector';
import { McpSelector } from './McpSelector';
import { ProjectSelector } from './ProjectSelector';
import { ModeSelect } from './ModeSelect';
import { PermissionSelect } from './PermissionPanel';
import { ExecutionContext } from './ExecutionContext';
import { ProjectReferences } from './ProjectReferences';
import { useProjectFileDraft } from '../hooks/useProjectFileDraft';
import { editableIssue, issueProblem, readIssueDraft } from '../issues';
import { IssuePreparation, useIssueIntake } from './IssuePreparation';

/** 新任务的可编辑内容；项目来源由用户明确选择，不从示例默认推断。 */
interface TaskValues {
  prompt: string; // 本轮要求，提交时去首尾空白。
  base_ref?: string; // 仅隔离Git执行使用，空白沿用HEAD。
  verifier_id?: string; // 普通目录可选宿主验收器编号。
}

/** 网络结果未知的新建请求；正文和编号一起冻结，刷新后只核对该请求。 */
interface PendingNewSubmission {
  id: string; // 幂等请求 UUID。
  body: CreateRunRequest; // 已发送的受限参数，不含凭据。
}

/** 读取 key 下待确认请求；损坏或非对象返回 null，不触发任何网络请求。 */
function readPendingSubmission(key: string): PendingNewSubmission | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key + ':submission') || 'null');
    return value && typeof value.id === 'string' && typeof value.body?.prompt === 'string'
      ? value
      : null;
  } catch {
    return null;
  }
}

/** 当前标签页的新任务草稿键；不保存密钥、宿主路径或模型执行状态。 */
const TASK_DRAFT_KEY = 'harness-new-task-draft';

/** 恢复可编辑文字；损坏或非对象存储退回默认值，限制字段类型与长度。 */
function taskDraft(key = TASK_DRAFT_KEY): Partial<TaskValues> {
  try {
    const saved: unknown = JSON.parse(sessionStorage.getItem(key) || '{}');
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return {};
    const values = saved as Record<string, unknown>;
    const restored: Partial<TaskValues> = {};
    for (const key of ['prompt', 'verifier_id'] as const) {
      if (typeof values[key] === 'string') restored[key] = values[key].slice(0, 20000);
    }
    return restored;
  } catch {
    return {};
  }
}

/** 保存当前标签页文字；存储被禁用时保留表单内存值，不影响目录选择与提交。 */
function saveTaskDraft(values: Partial<TaskValues>, key = TASK_DRAFT_KEY): void {
  try {
    sessionStorage.setItem(key, JSON.stringify(values));
  } catch {
    /* 草稿持久化失败不阻塞用户操作。 */
  }
}

/** 读取 key 对应节点最近选中的项目编号；存储不可用时返回空值，不触发后端操作。 */
function lastProject(key: string): string {
  try {
    return localStorage.getItem(key) || '';
  } catch {
    return '';
  }
}

/** 首页主输入区；项目选择、确认绑定与发送各自独立，切换保留任务文字。 */
export function TaskForm({
  options,
  activeRunIds,
  initialProjectId,
}: {
  options: OptionsResponse; // 当前宿主目录与能力。
  activeRunIds: string[]; // 已建立的活动运行集合；新请求仍可按资源排队。
  initialProjectId?: string; // 项目新建入口明确指定来源，优先于浏览器上次选择。
}) {
  const scope = options.node ? ':worker:' + options.node.id : ''; // 与同源本机表单隔离，避免把待确认请求转发给其他节点。
  const selectKey = 'harness-selected-project' + scope;
  const draftKey = TASK_DRAFT_KEY + scope + (initialProjectId ? ':' + initialProjectId : ''); // 不同项目的新会话草稿分别保存。
  const [form] = Form.useForm<TaskValues>(); // 失败时保留要求与高级字段。
  const [createWorktree, setCreateWorktree] = useState(false); // 只由本次明确选择开启，不从草稿恢复。
  const [initialDraft] = useState(() => taskDraft(draftKey)); // 调整配置后返回或刷新时恢复本标签页文字。
  const [selectedId, setSelectedId] = useState(() => initialProjectId || lastProject(selectKey)); // 持久化的编号只用于定位当前可访问登记。
  const [opened, setOpened] = useState<LocalProjectOption | null>(null); // 目录POST返回后立即可用，等待选项刷新。
  const [projectBusy, setProjectBusy] = useState(false); // 项目切换或创建弹窗期间防止向旧目录发送。
  const [autoRepair, setAutoRepair] = useState<boolean>(); // 本次显式选择优先，普通工单默认启用受限返修。
  const [mode, setMode] = useState<'auto' | 'plan'>('auto'); // 自动也允许Agent主动进入规划。
  const { draft, setDraft } = useConfigDraft();
  const config = effectiveConfig(options.config, draft);
  const pendingSubmission = useRef<PendingNewSubmission | null>(readPendingSubmission(draftKey)); // 网络未知时固定原载荷及编号。
  const [confirmingSubmission, setConfirmingSubmission] = useState(
    Boolean(pendingSubmission.current),
  ); // 刷新后保留确认提示。
  const frozen = confirmingSubmission ? pendingSubmission.current?.body : undefined;
  // 仅订阅“是否有有效任务”以切换按钮强调，留空提交仍由表单显示校验信息。
  const [promptText, setPromptText] = useState(initialDraft.prompt ?? ''); // 与表单草稿同时更新，切换工单入口时不依赖字段重新注册。
  const hasPrompt = !!promptText.trim();
  const [selectedModel, setSelectedModel] = useState<string>(); // 未显式选择时使用设置默认值。
  const modelProviders = options.model_providers;
  const availableModels = modelChoices(modelProviders);
  const selectedChoice =
    availableModels.find((choice) => choice.value === selectedModel) ??
    availableModels.find((choice) => choice.value === modelChoiceValue(config)) ??
    availableModels[0];
  const model =
    frozen?.config?.provider && frozen.config.requested_model
      ? { provider: frozen.config.provider, requested_model: frozen.config.requested_model }
      : selectedChoice?.selection;
  const modelConnection = model && modelProviders[model.provider];
  const modelReady =
    modelConnection?.enabled && (modelConnection.auth === 'none' || modelConnection.key_configured);
  const navigate = useNavigate();
  const cache = useQueryClient();
  const choices = options.recent_projects;
  const targetId = frozen?.project_id || frozen?.workspace_id || selectedId;
  const selected =
    choices.find(/* 以当前宿主记录核对本机目录。 */ (item) => item.id === targetId) ||
    (opened?.id === targetId ? opened : undefined);
  const issueKey = draftKey + ':issue:' + targetId; // 绑定当前项目，避免命令名被带到其他项目。
  const [issueDraft, setIssueDraft] = useState<IssueDraft | null>(
    /* 从项目设置返回时保留未提交的条件。 */ () => readIssueDraft(issueKey),
  );
  const [issueMode, setIssueMode] = useState<IssueDraft['verification_mode'] | null>(
    /* 只从当前项目的明确草稿恢复。 */ () => issueDraft?.verification_mode ?? null,
  );
  const intake = useIssueIntake(issueKey);
  const issue = selected?.kind === 'project' ? (frozen ? frozen.issue : issueDraft) : null;
  const strategy = selected?.kind === 'project' ? (frozen ? frozen.issue?.verification_mode : issueMode) : null;
  const isolated = frozen ? frozen.execution_mode === 'isolated' : Boolean(options.node || strategy || createWorktree);
  const issueError = issue && !frozen && !intake.needsExtraction ? issueProblem(issue, selected?.issue_commands ?? {}) : '';

  /** 保存项目专属工单草稿；切回普通对话时清除结构化内容，保留原文。 */
  function changeIssue(value: IssueDraft | null): void {
    setIssueDraft(value);
    try {
      if (value) sessionStorage.setItem(issueKey, JSON.stringify(value));
      else sessionStorage.removeItem(issueKey);
    } catch {
      // 存储不可用时仍可在当前页面编辑。
    }
  }
  const baseRef = Form.useWatch('base_ref', { form, preserve: true })?.trim() || 'HEAD';
  const referenceTarget: ProjectFileTarget | undefined = selected?.available
    ? selected.kind === 'project'
      ? {
          project_id: selected.id,
          execution_mode: isolated ? 'isolated' : 'local',
          base_ref: isolated ? frozen?.base_ref || baseRef : 'HEAD',
        }
      : { workspace_id: selected.id }
    : undefined;
  const references = useProjectFileDraft(draftKey, referenceTarget);
  const repairLimit = strategy ? (issue?.repair_limit ?? intake.repairLimit ?? 2) : 2; // 关闭时不能在高级选项再次授权。
  const repairAvailable = selected?.kind === 'project' && repairLimit > 0 && (strategy === 'standard' || Boolean(selected.test_argv?.length));
  const repairEnabled = repairAvailable && (autoRepair ?? strategy === 'standard');
  useEffect(
    /* 换项目必须重新选择，避免把旧项目的自动修复授权带到其他目录。 */ () => {
      setAutoRepair(undefined);
      setCreateWorktree(false);
      const saved = readIssueDraft(issueKey);
      setIssueDraft(saved);
      setIssueMode(saved?.verification_mode ?? null);
      form.setFieldValue('base_ref', 'HEAD');
    },
    [selected?.id, issueKey],
  );
  const mutation = useMutation({
    mutationFn: /* 首次投递前落浏览器草稿，网络未知时重试只确认原请求。 */ (
      body: CreateRunRequest,
    ) => {
      if (!pendingSubmission.current) {
        try {
          pendingSubmission.current = JSON.parse(
            sessionStorage.getItem(draftKey + ':submission') || 'null',
          );
        } catch {
          /* 存储损坏时使用本次输入。 */
        }
      }
      const pending = pendingSubmission.current || {
        id: crypto.randomUUID(),
        body: structuredClone(body),
      };
      pendingSubmission.current = pending;
      try {
        sessionStorage.setItem(draftKey + ':submission', JSON.stringify(pending));
      } catch {
        /* 内存仍保持幂等编号。 */
      }
      return createRun(pending.body, pending.id);
    },
    onSuccess: /* 真实接纳后进入已有持续会话。 */ (run) => {
      try {
        if (form.getFieldValue('prompt')?.trim() === pendingSubmission.current?.body.prompt)
          sessionStorage.removeItem(draftKey);
        sessionStorage.removeItem(draftKey + ':submission');
        sessionStorage.removeItem(issueKey);
      } catch {
        /* 成功运行不依赖浏览器存储。 */
      }
      references.change([]);
      void cache.invalidateQueries({ queryKey: ['conversations'] });
      void cache.invalidateQueries({ queryKey: ['options'] });
      navigate('/jobs/' + run.id);
      pendingSubmission.current = null;
      setConfirmingSubmission(false);
    },
    onError: /* 确定未接纳的4xx允许更正；网络未知只确认原请求。 */ (error: unknown) => {
      const status = (error as { status?: number }).status;
      if (status && status >= 400 && status < 500) {
        pendingSubmission.current = null;
        try {
          sessionStorage.removeItem(draftKey + ':submission');
        } catch {
          /* 不影响表单。 */
        }
      } else setConfirmingSubmission(true);
    },
  });

  const busy = intake.busy || mutation.isPending; // 理解和投递属于同一次提交，避免在两步之间切换项目。

  /** 只读理解当前任务原文，使用本次明确选择的模型并核对连接版本，失败或缺信息时不提交。 */
  async function interpret(): Promise<IssueDraft | null> {
    if (!strategy || !selected || !model || !modelReady) return null;
    return intake.extract({
      project_id: selected.id, description: form.getFieldValue('prompt').trim(),
      verification_mode: strategy, model, model_version: modelConnection?.version || undefined,
    }, issue);
  }

  /** 更新当前已明确打开的目录；返回void，只保存编号，任务文字保持。 */
  function acceptProject(project: LocalProjectOption): void {
    setOpened(project);
    setSelectedId(project.id);
    setCreateWorktree(false); // 切换或新建项目都回到原目录执行，隔离须再次明确选择。
    saveTaskDraft(form.getFieldsValue(), draftKey);
    try {
      localStorage.setItem(selectKey, project.id);
    } catch {
      /* 内存选择仍可使用。 */
    }
    void cache.invalidateQueries({ queryKey: ['options'] });
  }
  /** 提交当前选择的编号与可编辑任务；无目录时不请求模型，失败不清空输入。 */
  async function submit(values: TaskValues): Promise<void> {
    if (busy || projectBusy) return;
    if (frozen) {
      mutation.mutate(frozen);
      return;
    }
    if (!selected || !model || !modelReady || issueError) return;
    let resolved = issue;
    if (strategy && (!resolved || intake.needsExtraction)) {
      resolved = await interpret();
      if (!resolved) return;
      if (strategy === 'strict') {
        changeIssue(resolved);
        return; // 严格验收需要先让用户核对条件与绑定。
      }
    }
    const versions = modelVersions(modelProviders, model, config.role_models);
    mutation.mutate({
      prompt: values.prompt.trim(),
      ...(mode === 'plan' ? { mode } : {}),
      execution_mode: isolated ? 'isolated' : 'local',
      ...(resolved ? { issue: editableIssue(resolved) } : {}),
      ...(selected.kind === 'project'
        ? {
            project_id: selected.id,
            base_ref: isolated ? values.base_ref?.trim() || 'HEAD' : 'HEAD',
          }
        : { workspace_id: selected.id, verifier_id: values.verifier_id || null }),
      config: {
        ...draft,
        provider: model.provider,
        requested_model: model.requested_model,
        auto_repair: repairEnabled,
      },
      ...(Object.keys(versions).length ? { model_versions: versions } : {}),
      ...(references.items.length ? { file_references: references.items } : {}),
    });
  }
  const error = mutation.error;
  if (options.node?.role === 'viewer') return <Alert type="info" title="只读连接无法新建会话"
    description={<Link to="/jobs">查看节点运行记录</Link>} />;
  return (
    <section className="task-start" aria-labelledby="new-task-heading">
      <div className="task-start-heading">
        <h1 id="new-task-heading">
            {strategy ? <AuditOutlined className="page-emblem" aria-hidden /> : <FormOutlined className="page-emblem" aria-hidden />}
            {strategy ? '新建修复工单' : '新建对话'}
          </h1>
        <ProjectSelector
          projects={choices}
          value={selected}
          pickerAvailable={options.folder_picker_available}
          registeredOnly={!!options.node}
          disabled={confirmingSubmission || busy}
          onChange={acceptProject}
          onBusyChange={setProjectBusy}
        />
      </div>
      {!modelReady && !frozen && (
        <Alert
          type="warning"
          showIcon
          title={model ? '所选模型服务缺少 API Key' : '请先添加模型服务'}
          description={<Link to="/settings#model-services">前往模型服务</Link>}
        />
      )}
      {activeRunIds.length > 0 && (
        <Alert
          type="info"
          title={`有 ${activeRunIds.length} 项工作正在执行`}
          description={
            <Button type="link" onClick={/* 打开现有任务，不重复发送。 */ () => navigate('/jobs')}>
              查看运行队列
            </Button>
          }
        />
      )}
      {Boolean(error) && (
        <Alert type="error" showIcon title="操作未完成" description={errorMessage(error)} />
      )}
      {confirmingSubmission && (
        <p role="status">上次提交尚未确认。再次点击开始执行会核对原请求，保留原编号与内容。</p>
      )}
      <Form
        form={form}
        layout="vertical"
        onFinish={submit}
        disabled={busy}
        initialValues={{ base_ref: 'HEAD', ...initialDraft }}
        onValuesChange={
          /* 仅在原文确实修改时刷新提取入口，其他字段更新不覆盖未提交文字。 */ (changed, values) => {
            if (typeof changed.prompt === 'string') setPromptText(changed.prompt);
            saveTaskDraft(values, draftKey);
          }
        }
        requiredMark={false}
        className="start-form"
      >
        {selected?.kind === 'project' && (
          <Segmented className="issue-mode" aria-label="任务类型"
            options={[{ label: '普通对话', value: 'chat' }, { label: '修复工单', value: 'issue' }]}
            value={strategy ? 'issue' : 'chat'} disabled={confirmingSubmission || busy || projectBusy}
            onChange={/* 切换入口不调用模型，提交或主动提取时才读取原文。 */ (value) => {
              intake.reset();
              setAutoRepair(undefined);
              setIssueMode(value === 'issue' ? 'standard' : null);
              changeIssue(null);
            }} />
        )}
        <div className="start-input-surface">
          {selected && (
            <ExecutionContext
              project={selected.label}
              path={selected.path}
              mode={isolated ? 'isolated' : 'local'}
              onModeChange={
                selected.kind === 'project' && !strategy && !options.node
                  ? /* 独立工作树只由本次明确选择创建。 */ (value) =>
                      setCreateWorktree(value === 'isolated')
                  : undefined
              }
              disabled={projectBusy || busy || confirmingSubmission}
              details={
                <>
                  <p>
                    {isolated
                      ? '从提交基线创建工作树。原目录的未提交改动不会带入。'
                      : '在所选目录执行，文件直接保存到该目录。'}
                  </p>
                  {selected.kind === 'project' && (
                    <>
                      {selected.branch && (
                        <p>
                          {selected.branch} · {selected.head_commit?.slice(0, 8)}
                        </p>
                      )}
                      {isolated &&
                        (frozen ? (
                          <p>
                            提交基线 <code>{frozen.base_ref || 'HEAD'}</code>
                          </p>
                        ) : (
                          <Form.Item label="提交基线" name="base_ref">
                            <Input placeholder="HEAD" maxLength={200} />
                          </Form.Item>
                        ))}
                    </>
                  )}
                  <Link to={'/projects/' + encodeURIComponent(selected.id) + '?settings=1'}>
                    项目设置
                  </Link>
                </>
              }
            />
          )}
          <Form.Item
            label={strategy ? '工单原文' : '任务描述'}
            name="prompt"
            className="start-prompt"
            rules={
              frozen ? [] : [{ required: true, whitespace: true, message: '请描述要完成的任务' }]
            }
          >
            <Input.TextArea
              autoSize={{ minRows: 4, maxRows: 10 }}
              maxLength={20000}
              disabled={Boolean(frozen || busy)}
              placeholder={strategy ? '例如，订单取消后库存没有恢复，帮我修复一下。' : '修复一个问题、实现一个功能，或分析项目中的文件…'}
            />
          </Form.Item>
          {strategy && selected && (
            <section className="issue-create" aria-label="工单内容">
              <IssuePreparation draft={issue ?? null} mode={strategy}
                description={promptText} intake={intake}
                projectId={selected.id} commands={selected.issue_commands ?? {}}
                disabled={confirmingSubmission || busy || projectBusy} canExtract={!!modelReady}
                extract={interpret} problem={issueError}
                change={/* 普通模式无需逐项配置，改变策略时重置默认返修选择。 */ (next, value) => {
                  if (next !== strategy) setAutoRepair(undefined);
                  setIssueMode(next);
                  changeIssue(value);
                }} />
            </section>
          )}
          <div className="start-input-toolbar">
            <div className="start-send-area">
              <ProjectReferences
                target={referenceTarget}
                scope={references.scope}
                items={frozen?.file_references ?? references.items}
                onChange={references.change}
                disabled={projectBusy || confirmingSubmission || busy}
              />
              <ModeSelect
                value={frozen ? frozen.mode || 'auto' : mode}
                onChange={setMode}
                disabled={confirmingSubmission || busy}
              />
              <PermissionSelect
                value={frozen?.config?.permission_mode || config.permission_mode}
                onChange={
                  /* 只覆盖新任务公开模式。 */ (permission_mode) =>
                    setDraft({ ...draft, permission_mode })
                }
                disabled={confirmingSubmission || busy}
              />
              {model && (
                <Select
                  aria-label="会话模型"
                  className="start-model-select"
                  showSearch={{ optionFilterProp: 'label' }}
                  value={modelChoiceValue(model)}
                  size="small"
                  variant="borderless"
                  virtual={false}
                  popupMatchSelectWidth={false}
                  disabled={confirmingSubmission || busy}
                  options={availableModels}
                  labelRender={
                    /* 发送区保留实际模型 ID，完整连接信息可从下拉选项读取。 */ () => (
                      <span title={modelLabel(model, undefined, modelConnection?.name)}>
                        {model.requested_model}
                      </span>
                    )
                  }
                  onChange={setSelectedModel}
                />
              )}
              <Button
                type={frozen || hasPrompt ? 'primary' : 'default'}
                htmlType="submit"
                aria-label={strategy === 'strict' && !issue ? '提取并核对' : '开始执行'}
                className="start-send"
                icon={<ArrowUpOutlined />}
                loading={busy}
                disabled={
                  !frozen &&
                  (!selected || selected.available === false || !modelReady || projectBusy || Boolean(issueError))
                }
              >
                {strategy === 'strict' && (!issue || intake.needsExtraction) ? '提取并核对' : '开始执行'}
              </Button>
            </div>
          </div>
        </div>
        {selected?.available === false && (
          <Alert type="error" title={selected.error || '项目暂不可用，请检查目录与 Git 状态。'} />
        )}
        {selected && config.planning_policy === 'required' && (
          <p className="project-mode-note">宿主要求先批准计划，批准前只能读取项目。</p>
        )}
        <details className="task-advanced">
          <summary>
            <SettingOutlined /> 高级设置
            {config.skills?.length ? ' · ' + config.skills.length + ' 个技能' : ''}
          </summary>
          <div className="task-advanced-body">
            {!options.node && hasService(options.composition, 'mcp.factory') && <McpSelector
              options={options.mcp_tools || []}
              selected={config.mcp_tools || []}
              onChange={
                /* 选择绑定当前定义，不增加连接信任。 */ (mcp_tools) =>
                  setDraft({ ...draft, mcp_tools })
              }
              disabled={confirmingSubmission}
            />}
            <div className="composer-config">
              <Link to="/settings">调整模型与预算</Link>
            </div>
            {hasService(options.composition, 'memory.factory') && <>
            <Checkbox
              checked={config.memory.use}
              onChange={
                /* 只覆盖公开选择，内部预算由宿主维护。 */ (event) =>
                  setDraft({
                    ...draft,
                    memory: { use: event.target.checked, capture: config.memory.capture },
                  })
              }
            >
              使用项目记忆
            </Checkbox>
            <Checkbox
              checked={config.memory.capture}
              onChange={
                /* 新增候选不自动生效。 */ (event) =>
                  setDraft({
                    ...draft,
                    memory: { use: config.memory.use, capture: event.target.checked },
                  })
              }
            >
              允许提出记忆候选
            </Checkbox>
            </>}
            {!options.node && hasService(options.composition, 'skills.library') && ((options.skills?.length || 0) > 0 ||
              (config.skills?.length || 0) > 0 ||
              config.skill_auto) && (
              <SkillSelector
                options={options.skills || []}
                selected={config.skills || []}
                onChange={/* 选名仍由宿主映射正文。 */ (skills) => setDraft({ ...draft, skills })}
                automatic={config.skill_auto}
                onAutomaticChange={
                  /* 仅作用于当前任务配置。 */ (skill_auto) => setDraft({ ...draft, skill_auto })
                }
              />
            )}
            {selected?.kind === 'project' && (
              <Checkbox
                checked={frozen?.config?.auto_repair ?? repairEnabled}
                disabled={!repairAvailable || busy || confirmingSubmission}
                onChange={
                  /* 只对本次发送授权，修复共用任务预算。 */ (event) =>
                    setAutoRepair(event.target.checked)
                }
              >
                {strategy === 'standard' ? `构建或测试失败自动返修（最多 ${repairLimit} 次）` : `测试失败自动修复（最多${repairLimit}次）`}
              </Checkbox>
            )}
            {selected?.kind === 'workspace' && options.verifiers.length > 0 && (
              <Form.Item label="独立验收" name="verifier_id" extra="不选择时，结果保持未验收。">
                <Select
                  allowClear
                  placeholder="不进行独立验收"
                  options={options.verifiers.map(
                    /* 只提交宿主已登记的受控编号。 */ (item) => ({
                      value: item.id,
                      label: item.label,
                    }),
                  )}
                />
              </Form.Item>
            )}
          </div>
        </details>
      </Form>
    </section>
  );
}
