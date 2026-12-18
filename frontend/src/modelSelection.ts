import type { CustomProviderSettings, ModelKind, ModelProvider, ModelSelection, OptionsResponse, RoleModels, RunConfig } from './types';

/** 展示目录中的模型用途，键与服务端公开值一致。 */
export const modelKindLabels: Record<ModelKind, string> = {
  chat: '对话', embedding: '向量', rerank: '重排', image: '生图', tts: '语音合成', decision: '决策', unknown: '待分类',
};

/** 按连接定义读取 modelId 的用途；手工登记时未指定用途的模型可用于对话。 */
export function modelKind(service: CustomProviderSettings, modelId: string): ModelKind {
  return service.model_kinds?.[modelId] ?? 'chat';
}

/** 返回主模型及各独立角色当前所见的端点版本，用于随任务提交和幂等重试。 */
export function modelVersions(directory: OptionsResponse['model_providers'], main: ModelSelection, roles: RoleModels): Record<string, string> {
  const versions: Record<string, string> = {};
  for (const selection of [main, ...Object.values(roles)]) {
    const version = selection && directory[selection.provider]?.version;
    if (selection && version) versions[selection.provider] = version;
  }
  return versions;
}

/** 优先使用登记名称，历史缺少名称时保留原始 provider 标识。 */
export function modelProviderName(provider: ModelProvider | null, name?: string | null): string {
  return name || provider || '未配置模型';
}

/** 显示 selection 请求的模型和供应商 name；网关响应的 actual 与请求名不同时，补充真实响应名。 */
export function modelLabel(selection: Pick<RunConfig, 'provider' | 'requested_model'>, actual?: string | null, name?: string | null): string {
  if (!selection.requested_model) return '未配置模型';
  const requested = modelProviderName(selection.provider, name) + ' · ' + selection.requested_model;
  return actual && actual !== selection.requested_model ? requested + '（响应模型 ' + actual + '）' : requested;
}

/** 将 selection 编码为下拉控件值，两个字段允许各自包含分隔符。未选时返回 undefined。 */
export function modelChoiceValue(selection?: Pick<RunConfig, 'provider' | 'requested_model'>): string | undefined {
  return selection?.provider && selection.requested_model ? JSON.stringify([selection.provider, selection.requested_model]) : undefined;
}

/** 返回启用服务中能接收聊天消息的模型，供主会话、续轮及角色选择。 */
export function modelChoices(directory: OptionsResponse['model_providers']) {
  return (Object.entries(directory) as [ModelProvider, OptionsResponse['model_providers'][ModelProvider]][])
    .filter(/* 停用服务商仍留在目录设置，任务与角色选择仅显示启用模型。 */ ([, item]) => item.enabled)
    .flatMap(/* 同一连接可以选择多个模型。 */ ([provider, item]) =>
      [item.default_model, ...item.models].filter(/* 专用模型使用独立接口。 */ (id) => modelKind(item, id) === 'chat').map((requested_model) => {
        const selection: ModelSelection = { provider, requested_model };
        return { selection, value: modelChoiceValue(selection)!, label: modelLabel(selection, undefined, item.name) };
      }),
    );
}
