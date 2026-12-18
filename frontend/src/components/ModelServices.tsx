import { Button, Checkbox, Drawer, Form, Input, Select } from 'antd';
import { ApiOutlined, EditOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { discoverModels, errorMessage, probeModelProvider, saveCustomProvider } from '../api';
import { modelFailureLabel } from '../format';
import { modelKind, modelKindLabels } from '../modelSelection';
import type { CustomProviderSettings, DiscoveredModel, ModelProbeResult, ModelProvider, ModelProviderOption, OptionsResponse } from '../types';
import './ModelServices.css';

/** 编辑器中连接、模型和本次凭据操作的输入。 */
interface ServiceValues extends Omit<CustomProviderSettings, 'models' | 'model_kinds'> {
  models: DiscoveredModel[]; // 额外模型的可编辑行，重命名或删除时用途随同行一起移动。
  secret?: string; // 留空保留同地址密钥，新的地址使用新分区。
  clearKey?: boolean; // 只有显式勾选才清除当前分区。
}

/** 描述各用途的可选值，用于用户分类新发现或手工登记的模型。 */
const kinds = Object.entries(modelKindLabels).map(/* 标签与后端枚举分别保存。 */ ([value, label]) => ({ value, label }));

/** 返回 address 的就地填写提示；为空表示可交给宿主做最终校验。 */
function addressError(address: string, auth: ServiceValues['auth']): string | undefined {
  try {
    const url = new URL(address);
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
    if (url.username || url.password || /[?#\\]/.test(address) || /\/chat\/completions\/*$/.test(url.pathname)) {
      return '请填写服务根地址，去掉凭据、查询参数和 /chat/completions。';
    }
    if (url.protocol !== 'https:' && !(url.protocol === 'http:' && local)) {
      return '请使用 HTTPS；本机回环地址可使用 HTTP。';
    }
    if (auth === 'none' && !local) return '免密连接只支持本机回环地址。';
  } catch {
    return '请输入完整的接口地址。';
  }
}

/** 用户登记的服务列表，桌面允许编辑，独立 Web 使用宿主配置。 */
export function ModelServices({ options }: { options: OptionsResponse }) {
  const cache = useQueryClient();
  const [editor, setEditor] = useState<{ id: ModelProvider; item: ModelProviderOption; imported: DiscoveredModel[] } | 'new' | null>(null); // 保留打开时的版本和待导入行，null 关闭侧栏。
  const [form] = Form.useForm<ServiceValues>(); // 地址、模型和密钥由一次提交处理。
  const [saving, setSaving] = useState(false); // 提交期间锁定侧栏，避免重复登记。
  const [failure, setFailure] = useState<string | null>(null); // 服务端的受控错误。
  const [edits, setEdits] = useState<Record<string, number>>({}); // 公开定义相同时，换密钥也使该行旧探测失效。
  const entries = Object.entries(options.model_providers) as [ModelProvider, ModelProviderOption][];
  const current = editor && editor !== 'new' ? editor.item : undefined;
  const auth = Form.useWatch('auth', form);
  const clearKey = Form.useWatch('clearKey', form);

  /** 打开 id 对应连接的当前快照或空白表单，imported 为用户勾选待确认的远端模型；null 关闭侧栏。 */
  function open(id: ModelProvider | 'new' | null, imported: DiscoveredModel[] = []): void {
    if (editor !== null) form.resetFields();
    setFailure(null);
    setEditor(id && id !== 'new' ? { id, item: options.model_providers[id], imported } : id);
  }

  /** 校验后保存 values，成功替换公开选项，失败保留输入供修正。 */
  async function save(values: ServiceValues): Promise<void> {
    const { secret, clearKey, models = [], ...definition } = values;
    const modelKinds = Object.fromEntries(models.map(/* 与手工模型的缺省语义相同，显式用途随模型 ID 保存。 */ (row) => [row.id.trim(), row.kind ?? 'chat']));
    const normalized = { ...definition, enabled: definition.enabled ?? true, name: definition.name.trim(), base_url: definition.base_url.trim(),
      default_model: definition.default_model.trim(), models: models.map(/* 保持表单内的模型顺序。 */ (row) => row.id.trim()),
      model_kinds: { ...modelKinds, [definition.default_model.trim()]: 'chat' as const } };
    const invalidAddress = addressError(normalized.base_url, normalized.auth);
    if (invalidAddress) {
      form.setFields([{ name: 'base_url', errors: [invalidAddress] }]);
      form.scrollToField('base_url', { focus: true, block: 'center' });
      return;
    }
    if (new Set([normalized.default_model, ...normalized.models]).size !== normalized.models.length + 1) {
      setFailure('模型 ID 不能重复。');
      return;
    }
    setSaving(true);
    setFailure(null);
    try {
      const key = normalized.auth === 'bearer' ? (clearKey ? '' : secret?.trim() || undefined) : undefined;
      const edit = editor && editor !== 'new' ? { provider: editor.id, version: editor.item.version } : undefined;
      const result = await saveCustomProvider(normalized, key, edit);
      setEdits(/* 只撤去刚保存连接的旧测试结果。 */ (previous) => ({
        ...previous, [result.provider]: (previous[result.provider] ?? 0) + 1,
      }));
      cache.setQueryData(['options'], result.options);
      open(null);
    } catch (error) {
      setFailure(errorMessage(error));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section id="model-services" className="model-services" aria-labelledby="model-services-heading">
      <div className="model-services-heading">
        <h2 id="model-services-heading">模型服务</h2>
        {options.desktop && <Button type="primary" aria-label="添加服务商" icon={<PlusOutlined />} onClick={/* 打开未填任何模型的新表单。 */ () => open('new')}>添加服务商</Button>}
      </div>
      {entries.length ? (
        <ul className="model-service-list">
          {entries.map(/* 地址、默认模型或凭据状态变化后撤去原探测结果。 */ ([id, item]) => (
            <ModelServiceRow key={JSON.stringify([id, item.version, item.default_model, item.key_configured, edits[id]])}
              id={id} item={item} edit={options.desktop ? /* 导入仅修改编辑草稿，保存后生效。 */ (models) => open(id, models) : undefined} />
          ))}
        </ul>
      ) : (
        <p className="model-services-empty">
          <ApiOutlined aria-hidden />
          {options.desktop ? '添加服务商后，即可在新建对话中选择模型。' : '请在宿主 TOML 中登记模型服务。'}
        </p>
      )}
      <Drawer
        className="model-service-editor"
        title={current ? '编辑服务商' : '添加服务商'}
        open={editor !== null}
        size="min(100vw, 540px)"
        onClose={/* 保存期间保留表单，防止提交状态丢失。 */ () => { if (!saving) open(null); }}
        destroyOnHidden
        footer={<div className="model-service-actions">
          <Button disabled={saving} autoInsertSpace={false} onClick={/* 关闭并清除未保存的密钥。 */ () => open(null)}>取消</Button>
          <Button type="primary" autoInsertSpace={false} loading={saving} onClick={/* 页脚触发侧栏内的表单验证。 */ () => form.submit()}>保存</Button>
        </div>}
      >
        <Form<ServiceValues>
          key={editor && editor !== 'new' ? editor.id : editor ?? 'closed'}
          form={form}
          layout="vertical"
          requiredMark={false}
          disabled={saving}
          preserve={false}
          clearOnDestroy
          initialValues={current ? {
            name: current.name, base_url: current.base_url, default_model: current.default_model,
            models: [...current.models.map(/* 打开表单时还原各模型用途。 */ (id) => ({ id, kind: modelKind(current, id) })), ...(editor && editor !== 'new' ? editor.imported : [])],
            auth: current.auth, enabled: current.enabled,
          } : { auth: 'bearer', enabled: true, models: [] }}
          onFinish={save}
        >
          <Form.Item name="name" label="名称" rules={[{ required: true, whitespace: true, message: '请输入服务商名称' }]}>
            <Input maxLength={80} />
          </Form.Item>
          <Form.Item name="base_url" label="Base URL" rules={[{ required: true, whitespace: true, message: '请输入接口地址' }]}>
            <Input placeholder="https://example.com/v1" maxLength={2048} />
          </Form.Item>
          <Form.Item name="auth" label="认证">
            <Select virtual={false} options={[{ value: 'bearer', label: 'API Key' }, { value: 'none', label: '本机免密' }]} />
          </Form.Item>
          {(auth ?? current?.auth ?? 'bearer') === 'bearer' && (
            <>
              <Form.Item name="secret" label="API Key">
                <Input.Password autoComplete="new-password" maxLength={2560} disabled={saving || clearKey}
                  placeholder={current?.key_configured ? '已保存，输入新密钥可替换' : undefined} />
              </Form.Item>
              {current?.key_configured && <Form.Item name="clearKey" valuePropName="checked"><Checkbox>清除已保存的密钥</Checkbox></Form.Item>}
            </>
          )}
          <div className="model-service-models">
            <Form.Item name="default_model" label="默认模型 ID" rules={[{ required: true, whitespace: true, message: '请输入模型 ID' }]}>
              <Input maxLength={200} />
            </Form.Item>
            <Form.List name="models">
              {/* 其他模型作为同一连接下的独立 ID 输入。 */}
              {(fields, { add, remove }) => (
                <>
                  {fields.map(/* 使用表单生成的稳定 key，删行后保留其余输入。 */ ({ key, name }) => (
                    <div key={key} className="model-service-extra">
                      <Form.Item name={[name, 'id']} label={`模型 ID ${name + 2}`} rules={[{ required: true, whitespace: true, message: '请输入模型 ID' }]}>
                        <Input maxLength={200} />
                      </Form.Item>
                      <Form.Item name={[name, 'kind']} label={`模型用途 ${name + 2}`}>
                        <Select options={kinds} virtual={false} />
                      </Form.Item>
                      <Button type="text" onClick={/* 从本次草稿删除对应模型。 */ () => remove(name)} aria-label={`移除模型 ${name + 2}`}>移除</Button>
                    </div>
                  ))}
                  <Button type="text" aria-label="添加模型" icon={<PlusOutlined />} disabled={saving || fields.length >= 31} onClick={/* 手工登记的模型默认为对话用途。 */ () => add({ id: '', kind: 'chat' })}>添加模型</Button>
                </>
              )}
            </Form.List>
          </div>
          {current && <Form.Item name="enabled" valuePropName="checked" className="model-service-enabled"><Checkbox>启用服务商</Checkbox></Form.Item>}
          {failure && <p role="alert" className="model-service-error">{failure}</p>}
        </Form>
      </Drawer>
    </section>
  );
}

/** 返回 result 中实际完成的探测项目及失败原因；未经测试的能力不显示为通过。 */
function probeMessage(result: ModelProbeResult): string {
  if (result.stream === 'passed' && result.tools === 'passed' && !result.error_code) return '测试通过 · 流式输出和工具调用可用';
  const checks = { passed: '通过', failed: '失败', not_tested: '未测试' };
  const error = result.error_code && (modelFailureLabel(result.error_code) || result.error_code);
  return [`流式输出${checks[result.stream]}`, `工具调用${checks[result.tools]}`, error].filter(Boolean).join(' · ');
}

/** 按 id、item.version 发现目录或测试单个已登记对话模型；edit 可将选中项放入桌面编辑草稿。 */
function ModelServiceRow({ id, item, edit }: { id: ModelProvider; item: ModelProviderOption; edit?: (models?: DiscoveredModel[]) => void }) {
  const [result, setResult] = useState<{ text: string; failed: boolean } | null>(null); // 当前版本最后一次探测反馈。
  const [testing, setTesting] = useState(false); // 同一行测试期间禁用重复操作。
  const [probeModel, setProbeModel] = useState(item.default_model); // 探测对象，与实际任务默认值独立。
  const [discovering, setDiscovering] = useState(false); // 目录请求在途时禁止重复刷新。
  const [found, setFound] = useState<DiscoveredModel[] | null>(null); // null 表示尚未成功发现，空列表表示服务未列出模型。
  const [discoveryError, setDiscoveryError] = useState(''); // 远端读取失败原因，保留已有发现结果。
  const [selected, setSelected] = useState<string[]>([]); // 用户主动勾选的新模型，尚未写入配置。
  const registered = [item.default_model, ...item.models];
  const chatModels = registered.filter(/* 仅聊天接口可验证流式和工具。 */ (model) => modelKind(item, model) === 'chat');
  const additions = found?.filter(/* 只导入新条目，保留用户已登记的名称与分类。 */ (model) => !registered.includes(model.id)) ?? [];
  const ready = item.auth === 'none' || item.key_configured;
  const status = !item.enabled ? '已停用' : ready ? '已配置' : '缺少 API Key';

  /** 以固定合成消息探测已保存连接，更新本行状态，不触发任务。 */
  async function testConnection(): Promise<void> {
    setTesting(true);
    setResult(null);
    try {
      const response = await probeModelProvider(id, item.version, probeModel);
      setResult({ text: probeModel + ' · ' + probeMessage(response), failed: Boolean(response.error_code) });
    } catch (error) {
      setResult({ text: errorMessage(error), failed: true });
    } finally {
      setTesting(false);
    }
  }

  /** 请求当前连接的最新目录，替换待选项并清空上次勾选；失败时不改已登记模型。 */
  async function discover(): Promise<void> {
    setDiscovering(true);
    setDiscoveryError('');
    try {
      const response = await discoverModels(id, item.version);
      setFound(response.models);
      setSelected([]);
    } catch (error) {
      setDiscoveryError(errorMessage(error));
    } finally {
      setDiscovering(false);
    }
  }

  return (
    <li className="model-service-row">
      <div className="model-service-identity">
        <strong title={item.name}><ApiOutlined aria-hidden />{item.name}</strong>
        <Select aria-label={item.name + ' 测试模型'} value={probeModel} disabled={testing}
          showSearch={{ optionFilterProp: 'label' }} virtual={false}
          options={chatModels.map(/* 探测绑定具体的模型 ID。 */ (model) => ({ label: model, value: model }))}
          onChange={/* 换模型后撤下旧结果。 */ (model) => { setProbeModel(model); setResult(null); }} />
      </div>
      <span
        className="model-service-status"
        data-state={!item.enabled ? 'disabled' : ready ? 'configured' : 'missing'}
      >
        {status}
      </span>
      <div className="model-service-actions">
        <Button loading={testing} disabled={!item.enabled || !ready} onClick={testConnection}>测试连接</Button>
        <Button type="text" icon={<ReloadOutlined aria-hidden />} loading={discovering}
          disabled={!item.enabled || !ready} onClick={discover}>刷新目录</Button>
        {edit && <Button type="text" icon={<EditOutlined aria-hidden />} disabled={testing}
          onClick={/* 手工编辑已登记的连接。 */ () => edit()}>编辑</Button>}
      </div>
      {result && <span role="status" className={result.failed ? 'model-service-error model-service-result' : 'model-service-result'}>{result.text}</span>}
      {discoveryError && <span role="alert" className="model-service-error model-service-result">{discoveryError}</span>}
      {found && <div className="model-service-result model-discovered">
        {found.length > 0 ? <>
          <ul aria-label={item.name + ' 远端模型目录'}>{found.map(/* 同时展示专用模型，使其能被分类登记。 */ (model) => (
            <li key={model.id}><span>{model.id}</span><span>{modelKindLabels[model.kind]}</span></li>
          ))}</ul>
          {edit && additions.length > 0 && <>
            <Select mode="multiple" aria-label="选择待导入模型" placeholder="选择待导入模型"
              virtual={false} value={selected} onChange={setSelected} disabled={item.models.length >= 31} maxCount={31 - item.models.length}
              options={additions.map(/* 列表的值使用远端返回的完整 ID。 */ (model) => ({ value: model.id, label: model.id }))} />
            <Button disabled={selected.length === 0} onClick={/* 在编辑器确认用途后再保存。 */ () => edit(additions.filter(/* 按远端顺序导入选中项。 */ (model) => selected.includes(model.id)))}>导入所选</Button>
          </>}
          {!edit && <p>请在宿主 TOML 中登记要使用的模型。</p>}
        </> : <span>服务商未返回模型。</span>}
      </div>}
      {!edit && item.auth === 'bearer' && !item.key_configured && item.api_key_env && (
        <span className="model-service-result">宿主环境变量 <code>{item.api_key_env}</code></span>
      )}
    </li>
  );
}
