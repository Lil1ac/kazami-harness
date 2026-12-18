import {RepositorySettings} from '../pages/ForgeSettings';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Checkbox, Form, Input, InputNumber, Select } from 'antd';
import { useState } from 'react';
import { errorMessage, request, renameProject, saveProjectSettings } from '../api';
import { cacheProject } from '../projects';
import { HookSettings } from './HooksPanel';
import type { LocalProjectOption, OptionsResponse } from '../types';
import './Issue.css';

/** 仅展开后查询 id 的派生索引，清空不影响用户已保存的调查和 Git 对象。 */
function IndexSettings({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const path = '/api/projects/' + id + '/issue-index';
  const info = useQuery({
    queryKey: ['issue-index', id],
    enabled: open,
    queryFn: /* 实际插件来自宿主。 */ () =>
      request<{ provider: string; cached: number; parser: string; services: string[] }>(path),
  });
  const clear = useMutation({
    mutationFn: /* 只删除指定仓库的解析缓存。 */ () => request(path, { method: 'DELETE' }),
    onSuccess: /* 重新统计。 */ () => void info.refetch(),
  });
  return (
    <details onToggle={/* 折叠时无需后台读取。 */ (e) => setOpen(e.currentTarget.open)}>
      <summary>插件与索引</summary>
      {info.data && (
        <>
          <p>
            {info.data.provider} · {info.data.parser} · 已缓存 {info.data.cached} 个对象
          </p>
          <p className="muted">host.web 依赖 host.issues · {info.data.services.join('、')}</p>
          <Button onClick={/* 下次调查自动重建。 */ () => clear.mutate()} loading={clear.isPending}>
            清空索引缓存
          </Button>
        </>
      )}
      {(info.error || clear.error) && (
        <Alert type="warning" title={errorMessage(info.error || clear.error)} />
      )}
    </details>
  );
}

/** 项目持久设置的表单值；仅保存配置，提交表单不执行命令。 */
interface ProjectSettingsValues {
  pythonExecutable: string; // 空白时清除专用解释器，运行时按 PATH 查找。
  command: string; // 登记的项目回归，留空时普通修复仍会尝试自动发现。
  seconds?: number; // 公开测试秒级超时，允许 1..3600；普通目录不注册该字段，使用默认 30。
  autoRepair?: boolean; // 明确授权工单行为失败后接续一次。
  repeatLimit?: number; // 重复失败停止次数。
  search?: 'host' | 'text' | 'python'; // host 表示使用宿主配置。
  checks?: { name: string; command: string }[]; // 仅 Git 项目登记的逐项检查，按名称供工单选择。
}

/** 把服务端已保存的项目配置转换为表单行；保存成功后清除过期的本地配置。 */
function settingsValues(project: LocalProjectOption): ProjectSettingsValues {
  return {
    pythonExecutable: project.python_executable || '',
    command: project.test_command || '',
    seconds: project.test_timeout_seconds || 30,
    autoRepair: project.issue_auto_repair ?? false,
    repeatLimit: project.issue_repeat_limit ?? 2,
    search: project.search_provider ?? 'host',
    checks: Object.entries(project.issue_commands ?? {}).map(
      /* 每一项均可单独改名或移除。 */ ([name, command]) => ({ name, command }),
    ),
  };
}

/** 编辑 Git 工单可引用的检查集合；重复名称会导致覆盖，提交前先拒绝。 */
function IssueCommands() {
  return (
    <Form.List
      name="checks"
      rules={[
        {
          validator: /* 校验去除首尾空白后的唯一名称，行内字段另行检查必填。 */ async (
            _,
            rows: ProjectSettingsValues['checks'],
          ) => {
            const names = rows?.map(/* 保留用户命名的大小写。 */ (row) => row.name?.trim()) ?? [];
            if (new Set(names).size !== names.length) throw new Error('工单检查名称不能重复');
          },
        },
      ]}
    >
      {/* 受控行的 key 在删除另一条后保持稳定。 */}
      {(fields, { add, remove }, { errors }) => (
        <section className="issue-commands" aria-label="工单检查命令">
          <div className="issue-heading">
            <h3>工单检查命令</h3>
            <Button
              disabled={fields.length >= 12}
              onClick={/* 只增加编辑行。 */ () => add({ name: '', command: '' })}
            >
              添加检查
            </Button>
          </div>
          <p className="muted">
            严格验收时按名称选择，每条检查分别运行原版和候选。普通修复无需绑定。
          </p>
          {fields.map(
            /* 名称是工单引用，命令保存后才可用。 */ ({ key, name }) => (
              <div key={key} className="issue-command-row">
                <Form.Item
                  name={[name, 'name']}
                  rules={[{ required: true, whitespace: true, message: '请填写检查名称' }]}
                >
                  <Input
                    aria-label={`检查名称 ${name + 1}`}
                    placeholder="检查名称"
                    maxLength={64}
                  />
                </Form.Item>
                <Form.Item
                  name={[name, 'command']}
                  rules={[{ required: true, whitespace: true, message: '请填写检查命令' }]}
                >
                  <Input
                    aria-label={`检查命令 ${name + 1}`}
                    placeholder="python -m pytest tests/test_admin.py -q"
                    maxLength={4096}
                  />
                </Form.Item>
                <Button
                  type="text"
                  aria-label={`移除检查 ${name + 1}`}
                  onClick={/* 保存后生效。 */ () => remove(name)}
                >
                  移除
                </Button>
              </div>
            ),
          )}
          <Form.ErrorList errors={errors} />
        </section>
      )}
    </Form.List>
  );
}

/** 独立保存project名称并展示绑定目录；名称保存不依赖解释器可用性，返回项目身份表单。 */
function ProjectIdentityForm({ project }: { project: LocalProjectOption }) {
  const cache = useQueryClient();
  const [saved, setSaved] = useState(false); // 只在服务端确认后显示保存结果。
  const mutation = useMutation({
    mutationFn: /* 去除首尾空白，后端再次校验名称边界。 */ (values: { label: string }) =>
      renameProject(project.id, values.label.trim()),
    onSuccess: /* 侧栏、首页和已有会话标题同步展示新名称。 */ (updated) => {
      cacheProject(cache, updated, false);
      setSaved(true);
    },
  });
  return (
    <Form
      layout="vertical"
      requiredMark={false}
      initialValues={{ label: project.label }}
      onFinish={/* 校验通过才更新名称，不操作项目文件。 */ (values) => mutation.mutate(values)}
      onValuesChange={/* 修改草稿后清除上次保存提示。 */ () => setSaved(false)}
      className="project-identity-form"
    >
      <Form.Item
        name="label"
        label="项目名称"
        rules={[{ required: true, whitespace: true, message: '请输入项目名称' }]}
      >
        <Input maxLength={100} />
      </Form.Item>
      <Form.Item label="绑定文件夹">
        <Input aria-label="绑定文件夹" readOnly value={project.path} />
      </Form.Item>
      {mutation.error && (
        <Alert type="error" title="名称保存失败" description={errorMessage(mutation.error)} />
      )}
      <div className="settings-actions">
        <Button htmlType="submit" loading={mutation.isPending}>
          保存项目名称
        </Button>
        {saved && (
          <span role="status" className="applied-note">
            项目名称已保存
          </span>
        )}
      </div>
    </Form>
  );
}

/** 编辑 project 的后续运行环境并返回表单；保存失败保留输入，成功后同步全站项目快照。 */
export function ProjectSettingsPanel({
  project,
  hooksEnabled,
}: {
  project: LocalProjectOption;
  hooksEnabled: boolean;
}) {
  const [form] = Form.useForm<ProjectSettingsValues>();
  const [saved, setSaved] = useState(false); // 仅确认配置已落盘，不表示测试通过。
  const cache = useQueryClient();
  const mutation = useMutation({
    mutationFn: /* 普通目录只设置解释器；测试命令只适用于 Git 项目。 */ (
      values: ProjectSettingsValues,
    ) => {
      if (project.kind !== 'project')
        return saveProjectSettings(project.id, '', 30, values.pythonExecutable);
      return saveProjectSettings(
        project.id,
        values.command,
        values.seconds ?? 30,
        values.pythonExecutable,
        {
          issue_auto_repair: values.autoRepair,
          issue_repeat_limit: values.repeatLimit,
          search_provider: values.search === 'host' ? null : values.search,
          issue_commands: Object.fromEntries(
            (values.checks ?? []).map(
              /* 表单已保证名称唯一，空列表会明确清空已有配置。 */ (row) => [
                row.name.trim(),
                row.command.trim(),
              ],
            ),
          ),
        },
      );
    },
    onSuccess: /* 使用服务器返回值刷新界面，不以草稿伪造已保存事实。 */ (updated) => {
      cache.setQueryData<OptionsResponse>(
        ['options'],
        /* 保留原排序与其他项目。 */ (current) =>
          current
            ? {
                ...current,
                recent_projects: current.recent_projects.map(
                  /* 稳定编号匹配同一项目。 */ (item) => (item.id === updated.id ? updated : item),
                ),
              }
            : current,
      );
      form.setFieldsValue(settingsValues(updated));
      setSaved(true);
    },
  });
  return (
    <>
      <ProjectIdentityForm project={project} />
      <Form
        form={form}
        layout="vertical"
        requiredMark={false}
        className="project-settings-form"
        initialValues={settingsValues(project)}
        onFinish={/* 校验通过才发送保存请求。 */ (values) => mutation.mutate(values)}
        onValuesChange={/* 编辑后撤去此前保存确认。 */ () => setSaved(false)}
      >
        <p className="muted">用于该项目后续运行。保存不会执行命令。</p>
        <Form.Item
          name="pythonExecutable"
          label="Python 解释器"
          extra="留空按 PATH 查找；相对路径以实际执行目录为准。"
        >
          <Input maxLength={4096} placeholder="例如 .venv/Scripts/python.exe" />
        </Form.Item>
        {project.kind === 'project' && (
          <>
            <Form.Item name="search" label="代码检索">
              <Select
                virtual={false}
                options={[
                  { value: 'host', label: '跟随宿主' },
                  { value: 'text', label: '文本检索' },
                  { value: 'python', label: 'Python 符号与文本检索' },
                ]}
              />
            </Form.Item>
            <IndexSettings key={project.search_provider} id={project.id} />
            <Form.Item name="autoRepair" valuePropName="checked">
              <Checkbox>严格验收发现行为错误时自动返修一轮（会调用模型）</Checkbox>
            </Form.Item>
            <Form.Item name="repeatLimit" label="连续相同失败停止次数">
              <InputNumber min={2} max={3} precision={0} />
            </Form.Item>
            <Form.Item
              name="command"
              label="项目测试命令"
              extra="优先使用此命令。留空时，普通修复会尝试自动发现测试。"
            >
              <Input maxLength={8192} placeholder="例如 python -m pytest -q" />
            </Form.Item>
            <Form.Item
              name="seconds"
              label="测试超时（秒）"
              rules={[
                {
                  required: true,
                  type: 'number',
                  min: 1,
                  max: 3600,
                  message: '请输入 1 至 3600 秒',
                },
              ]}
            >
              <InputNumber min={1} max={3600} precision={0} />
            </Form.Item>
            <IssueCommands />
          </>
        )}
        {mutation.error && (
          <Alert type="error" title="保存失败" description={errorMessage(mutation.error)} />
        )}
        <div className="settings-actions">
          <Button type="primary" htmlType="submit" loading={mutation.isPending}>
            保存项目设置
          </Button>
          {saved && (
            <span role="status" className="applied-note">
              项目设置已保存
            </span>
          )}
        </div>
      </Form>
      {project.kind === 'project' && <RepositorySettings project={project.id}/>}
      {hooksEnabled && <HookSettings projectId={project.id} />}
    </>
  );
}
