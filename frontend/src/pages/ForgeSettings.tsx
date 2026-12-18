import { useState } from 'react';
import { Alert, Button, Checkbox, Input, InputNumber, Popconfirm, Select } from 'antd';
import { Link } from 'react-router';
import { errorMessage } from '../api';
import { cleanIntake, initialIntake, IntakeControls } from './IntakeRules';
import { type Binding, type ForgeOptions, type Rule, type TapdBinding, useForge, useForgeAction } from './forge';
import { useQueryClient } from '@tanstack/react-query';
import { send } from './issueBook';
import './Forge.css';

// 每个投递只参与一次同步，明确区分已失效、已取消和需要手动补查。
const deliveryStatus: Record<ForgeOptions['events'][number]['status'], string> = {
  pending: '待同步', queued: '已派发', done: '已同步', cancelled: '已取消',
  failed: '同步未完成，可手动补查', superseded: '授权已变化，投递失效',
};

/** 向用户显示宿主已整理的操作失败原因。 */
export function ForgeError({ error }: { error: unknown }) {
  return error ? <Alert showIcon type="error" title={errorMessage(error)} /> : null;
}

/** 账号管理只保存连接标识；桌面 token 验证结束后清空输入。 */
export function ForgeAccounts() {
  const { data, error } = useForge();
  const change = useForgeAction();
  const [alias, setAlias] = useState('');
  const [token, setToken] = useState('');
  return (
    <div className="fg">
      <h2>GitHub 账号</h2>
      <ForgeError error={error || change.error} />
      {data && !data.enabled && <Alert type="warning" title="当前插件组合未启用 GitHub" />}
      {data?.accounts.map(
        /* 展示账号与本机别名。 */ (a) => (
          <div className="fg-row fg-line" key={a.id}>
            <b>{a.login}</b>
            <span>{a.id}</span>
            <Popconfirm
              title="移除后停用相关仓库同步与发布"
              onConfirm={
                /* 只清理本机授权。 */ () =>
                  change.mutate({ path: 'connections/' + a.id, method: 'DELETE' })
              }
            >
              <Button danger type="text">
                移除
              </Button>
            </Popconfirm>
          </div>
        ),
      )}
      <div className="fg-row">
        <Input
          aria-label="连接别名"
          placeholder="连接别名，如 work"
          value={alias}
          maxLength={31}
          onChange={/* 只允许独立别名。 */ (e) => setAlias(e.target.value)}
        />
        {data?.desktop ? (
          <Input.Password
            aria-label="GitHub 令牌"
            autoComplete="off"
            placeholder="Fine-grained token"
            value={token}
            onChange={/* 仅保留在未提交表单中。 */ (e) => setToken(e.target.value)}
          />
        ) : (
          <code>KAZAMI_GITHUB_{alias.toUpperCase() || '别名'}</code>
        )}
        <Button
          type="primary"
          loading={change.isPending}
          disabled={
            !data?.enabled || !/^[a-z][a-z0-9_-]{0,30}$/.test(alias) || (!!data.desktop && !token)
          }
          onClick={
            /* 更换凭据后不能沿用旧授权。 */ () => {
              change.mutate({
                path: 'connections',
                body: { alias, token: data?.desktop ? token : undefined },
              });
              setToken('');
            }
          }
        >
          验证并保存
        </Button>
      </div>
      <small>
        {data?.desktop ? '凭据仅保存在系统加密存储中。' : 'Web 版从宿主同名环境变量读取凭据。'}{' '}
        同名连接更新后需要重新绑定项目。
      </small>
      <p>
        读取工单需要 Issues 读取权限。检查结果按需读取 Actions、Checks、Commit
        statuses。仅在发布时需要 Contents 与 Pull requests 写权限。
      </p>
    </div>
  );
}

/** 项目设置按需加载绑定，离线使用不触发 GitHub 请求。 */
export function RepositorySettings({ project }: { project: string }) {
  const [open, setOpen] = useState(false);
  const [tapdOpen, setTapdOpen] = useState(false); // TAPD 独立读取宿主绑定，不要求配置 GitHub。
  const { data, error } = useForge(open || tapdOpen);
  const tapd = data?.tapd?.find(/* 只编辑当前项目。 */ (binding) => binding.project === project);
  const bound = data?.bindings.find(/* 始终对应当前项目。 */ (x) => x.project === project);
  return (
    <>
    <details
      className="fg"
      onToggle={/* 展开时读取本地身份。 */ (e) => setOpen(e.currentTarget.open)}
    >
      <summary>代码托管</summary>
      <ForgeError error={error} />
      {open &&
        data?.enabled &&
        (data.accounts.length ? (
          <BindingEditor
            key={bound?.version ?? project}
            project={project}
            current={bound}
            names={data.accounts.map(/* 授权别名。 */ (a) => a.id)}
          />
        ) : (
          <Link to="/settings#forge">连接 GitHub 账号</Link>
        ))}
      {open && data && !data.enabled && <span>未启用 GitHub</span>}
    </details>
    <details className="fg" onToggle={/* 折叠时销毁密码输入。 */ (event) => setTapdOpen(event.currentTarget.open)}>
      <summary>TAPD 工单</summary>
      {tapdOpen && <ForgeError error={error} />}
      {tapdOpen && data && (data.tapd_enabled
        ? <TapdSettings key={tapd?.version ?? project} project={project} desktop={data.desktop} binding={tapd} />
        : <span>未启用 TAPD</span>)}
    </details>
    </>
  );
}

/** 显示单项目 TAPD 空间绑定。Web 只传别名，桌面凭据仅用于本次提交，不进入查询或变更缓存。 */
function TapdSettings({ project, desktop, binding }: {
  project: string; // 本地 Git 登记编号。
  desktop: boolean; // 只有桌面私有桥能接收一次性明文。
  binding?: TapdBinding; // 未绑定时留空。
}) {
  const [workspace, setWorkspace] = useState(binding?.workspace_id || ''); // 完整数字编号。
  const [alias, setAlias] = useState(binding?.alias || ''); // 用于定位宿主凭据。
  const [oauth, setOAuth] = useState(false); // 默认 API 用户名与密码。
  const [user, setUser] = useState(''); // 提交后清空的 API 用户。
  const [secret, setSecret] = useState(''); // 切换方式立即清空。
  const [pending, setPending] = useState(false); // 防止重复写入。
  const [failure, setFailure] = useState<unknown>(); // 仅展示已脱敏错误。
  const cache = useQueryClient();
  const prefix = 'KAZAMI_TAPD_' + (alias.toUpperCase() || '别名');
  const valid = /^[1-9][0-9]{0,19}$/.test(workspace) && /^[a-z][a-z0-9_]{0,30}$/.test(alias)
    && (!desktop || (!!secret && (oauth || !!user.trim())));

  /** remove 为真时解除绑定，否则验证后保存。只刷新公开绑定，不保存请求体或密钥。 */
  async function update(remove: boolean) {
    if (pending || (!remove && !valid)) return;
    setPending(true);
    setFailure(undefined);
    const credentials = !desktop ? {} : oauth ? { token: secret } : { username: user.trim(), password: secret };
    setSecret('');
    setUser('');
    try {
      await send('/api/forge/projects/' + encodeURIComponent(project) + '/tapd',
        remove ? {} : { workspace_id: workspace, alias, ...credentials }, remove ? 'DELETE' : 'PUT');
      await cache.invalidateQueries({ queryKey: ['forge'] });
    } catch (reason) {
      setFailure(reason);
    } finally {
      setPending(false);
    }
  }
  return <section className="fg" aria-label="TAPD 绑定">
    {binding && <div className="fg-row">
      <strong>{binding.name} · {binding.workspace_id}</strong>
      <Popconfirm title="解除绑定并保留已导入的工单和材料" onConfirm={/* 仅撤销本地授权。 */ () => update(true)}>
        <Button danger type="text" disabled={pending}>解除绑定</Button>
      </Popconfirm>
    </div>}
    <div className="fg-row">
      <Input aria-label="TAPD 空间编号" placeholder="空间编号" value={workspace} disabled={pending}
        maxLength={20} onChange={/* 编号始终以字符串保存。 */ (e) => setWorkspace(e.target.value.trim())} />
      <Input aria-label="TAPD 连接别名" placeholder="连接别名，如 team" value={alias} disabled={pending}
        maxLength={31} onChange={/* 与宿主变量映射。 */ (e) => setAlias(e.target.value.trim())} />
    </div>
    {desktop ? <div className="fg-row">
      <Select aria-label="TAPD 认证方式" value={oauth ? 'token' : 'basic'} disabled={pending}
        options={[{ label: 'API 账号', value: 'basic' }, { label: 'OAuth 令牌', value: 'token' }]}
        onChange={/* 令牌和密码不跨认证方式复用。 */ (value) => {
          setOAuth(value === 'token'); setUser(''); setSecret('');
        }} />
      {!oauth && <Input aria-label="TAPD API 用户" autoComplete="off" placeholder="API 用户"
        value={user} disabled={pending} onChange={/* 不写草稿。 */ (e) => setUser(e.target.value)} />}
      <Input.Password aria-label={oauth ? 'TAPD 令牌' : 'TAPD API 密码'} autoComplete="new-password"
        placeholder={oauth ? 'OAuth 令牌' : 'API 密码'} value={secret} disabled={pending}
        onChange={/* 仅留在当前表单。 */ (e) => setSecret(e.target.value)} />
    </div> : <small>宿主环境变量使用 <code>{prefix}_USER</code> 和 <code>{prefix}_PASSWORD</code>，或单独设置 <code>{prefix}_TOKEN</code>。</small>}
    <ForgeError error={failure} />
    <div className="fg-row">
      <Button loading={pending} disabled={!valid} onClick={/* 只检查空间访问权限。 */ () => update(false)}>验证并绑定 TAPD</Button>
      <small>只读导入缺陷、需求、任务及所选材料。</small>
    </div>
  </section>;
}

/** 修改项目绑定后，原规则不会自动生效。 */
function BindingEditor({
  project,
  current,
  names,
}: {
  project: string;
  current?: Binding;
  names: string[];
}) {
  const [connection, setConnection] = useState(current?.connection || names[0]);
  const [repo, setRepo] = useState(current?.repo || '');
  const [base, setBase] = useState(current?.base || '');
  const [prefix, setPrefix] = useState(current?.prefix || 'kazami');
  const [minutes, setMinutes] = useState(current?.minutes || 0);
  const change = useForgeAction<{ id: string }>();
  const path = 'projects/' + project;
  return (
    <div className="fg">
      <div className="fg-row">
        <Select
          aria-label="GitHub 账号"
          options={names.map(/* 仅引用已有账号。 */ (value) => ({ value }))}
          value={connection}
          onChange={setConnection}
        />
        <Input
          aria-label="远端仓库"
          placeholder="owner/repository"
          value={repo}
          onChange={/* 修改仓库全名。 */ (e) => setRepo(e.target.value)}
        />
      </div>
      <div className="fg-row">
        <Input
          aria-label="目标分支"
          value={base}
          placeholder="仓库默认分支"
          onChange={/* 绑定时解析。 */ (e) => setBase(e.target.value)}
        />
        <Input
          aria-label="修复分支前缀"
          value={prefix}
          onChange={/* 限制新分支范围。 */ (e) => setPrefix(e.target.value)}
        />
      </div>
      <div className="fg-row">
        <span>每隔</span>
        <InputNumber
          aria-label="同步间隔"
          precision={0}
          min={0}
          max={1440}
          value={minutes}
          onChange={/* 零表示关闭定时轮询。 */ (v) => setMinutes(v || 0)}
        />
        分钟同步，0 关闭轮询
      </div>
      {current && (
        <small>
          {current.enabled ? '已绑定' : '已停用'}　{current.repo} / {current.base}　
          {current.permissions.push ? '仓库允许推送，发布时核验令牌权限' : '未确认推送权限'}
        </small>
      )}
      <div className="fg-row">
        <Button
          loading={change.isPending}
          disabled={!repo || !names.includes(connection)}
          onClick={
            /* 显式保存才发起远端身份检查。 */ () =>
              change.mutate({
                path,
                method: 'PUT',
                body: { connection, repo, base, prefix, minutes },
              })
          }
        >
          核对并绑定
        </Button>
        {current?.enabled && (
          <>
            <Button onClick={/* 读取远端资料后可能按已启用的规则分析、建单和修复。 */ () => change.mutate({ path: path + '/sync' })}>
              立即同步
            </Button>
            <Button
              type="text"
              onClick={
                /* 冻结凭据代次。 */ () =>
                  change.mutate({ path: path + '/disable', body: { version: current.version } })
              }
            >
              停用
            </Button>
          </>
        )}
        {change.data && change.variables?.path.endsWith('/sync') && (
          <Link to={'/jobs/' + change.data.id}>查看同步进度</Link>
        )}
      </div>
      <small>重新绑定会停用已有远端规则。</small>
      <ForgeError error={change.error} />
    </div>
  );
}

/** 在自动化页按仓库选择 GitHub 触发策略。 */
export function ForgeRules() {
  const [open, setOpen] = useState(false);
  const { data, error } = useForge(open);
  const [id, setId] = useState('');
  const projects = data?.bindings.filter(/* 停用项目不触发。 */ (b) => b.enabled) ?? [];
  const selected = projects.find(/* 优先用户选择。 */ (b) => b.project === id) ?? projects[0];
  const rule = data?.rules.find(/* 按项目展示审核版本。 */ (r) => r.project === selected?.project);
  return (
    <details
      className="fg fg-section"
      onToggle={/* 不展开时不拉取配置。 */ (e) => setOpen(e.currentTarget.open)}
    >
      <summary>GitHub 事件与自动返修</summary>
      <ForgeError error={error} />
      {open &&
        data &&
        (selected ? (
          <>
            <div className="fg-row">
              <Select
                aria-label="自动化仓库"
                value={selected.project}
                onChange={setId}
                options={projects.map(
                  /* 展示可读仓库名。 */ (b) => ({ label: b.repo, value: b.project }),
                )}
              />
              <small>
                {selected.minutes ? selected.minutes + ' 分钟轮询' : '手动同步'}
                {data.webhook ? ' · Webhook 已启用' : ''}
              </small>
            </div>
            <RuleEditor key={selected.project + rule?.version} selected={selected} saved={rule} options={data} />
            {data.events
              .filter(/* 只列本项目投递。 */ (e) => e.project === selected.project)
              .slice(0, 6)
              .map(
                /* 展示真实接收历史。 */ (e) => (
                  <small key={e.id}>
                    {new Date(e.at).toLocaleString()}　{e.kind}　{deliveryStatus[e.status]}
                  </small>
                ),
              )}
          </>
        ) : (
          <p>先在<Link to="/projects">项目管理</Link>绑定 GitHub 仓库。</p>
        ))}
    </details>
  );
}

/** 每次修改先保存暂停版本，预览不调用模型。 */
function RuleEditor({ selected, saved, options }: { selected: Binding; saved?: Rule; options: ForgeOptions }) {
  const [policy, update] = useState(saved?.intake ?? initialIntake); // 编辑与启用分开，按仓库和版本重置。
  const intake = cleanIntake(policy); // 只以已规范化值计算是否可提交。
  const sync = useForgeAction(); // 同步作业独立于规则切换。
  const [label, setLabel] = useState(saved?.label ?? '');
  const [flags, setFlags] = useState({
    issues: saved?.issues ?? true,
    comments: saved?.comments ?? true,
    reviews: saved?.reviews ?? true,
    ci: saved?.ci ?? true,
    repair: saved?.repair ?? false,
    merged: saved?.merged ?? true,
  });
  const action = useForgeAction<{ matches?: number[]; repair?: boolean }>();
  const path = 'projects/' + selected.project + '/rules';
  const modified =
    !saved ||
    label !== saved.label || JSON.stringify(saved.intake) !== JSON.stringify(intake) ||
    Object.entries(flags).some(
      /* 比较已审核开关。 */ ([k, v]) => saved[k as keyof typeof flags] !== v,
    );
  /** 操作只应用到所见规则版本。 */
  function decide(name: string) {
    action.mutate({ path: path + '/' + name, body: { version: saved?.version } });
  }
  return (
    <div className="fg">
      <Input
        aria-label="Issue 标签"
        value={label}
        placeholder="限制 Issue 标签，留空接收全部"
        onChange={/* 标签只筛选未导入的工单。 */ (e) => setLabel(e.target.value)}
      />
      <div className="fg-row">
        {(Object.keys(flags) as (keyof typeof flags)[]).map(
          /* 按事件维护本地草稿。 */ (k) => (
            <Checkbox
              key={k}
              checked={flags[k]}
              onChange={
                /* 编辑不会直接启用。 */ (e) => setFlags({ ...flags, [k]: e.target.checked })
              }
            >
              {
                {
                  issues: '发现新工单',
                  comments: '评论提醒',
                  reviews: 'PR 审阅提醒',
                  ci: 'CI 失败提醒',
                  repair: '自动返修',
                  merged: '合并提醒',
                }[k]
              }
            </Checkbox>
          ),
        )}
      </div>
      {flags.issues && <IntakeControls project={selected.project} options={options} value={policy} onChange={update} />}
      {flags.issues && intake.mode !== 'manual' && !label.trim() && <small>自动处理前请先指定一个可信的 Issue 标签。</small>}
      {flags.repair && (
        <Alert
          type="warning"
          title="同时开启项目自动返修后，当前提交的明确失败可调用模型。每单合计最多两次，发布仍需确认。"
        />
      )}
      <div className="fg-row">
        <Button
          disabled={action.isPending || (flags.repair && !flags.ci) || (flags.issues && intake.mode !== 'manual' && !label.trim())}
          onClick={/* 保存时停用。 */ () => action.mutate({ path, body: { label: label.trim(), ...flags, intake: flags.issues ? intake : initialIntake } })}
        >
          保存为暂停
        </Button>
        {saved && (
          <>
            <Button disabled={modified} onClick={/* 只读抽样。 */ () => decide('preview')}>
              预览匹配
            </Button>
            <Button
              type="primary"
              disabled={action.isPending || (!saved.enabled && modified)}
              onClick={
                /* 用户明确切换生效状态。 */ () => decide(saved.enabled ? 'pause' : 'enable')
              }
            >
              {saved.enabled ? '暂停规则' : '启用规则'}
            </Button>
            {saved.enabled && <Button disabled={modified || sync.isPending}
              onClick={/* 只同步当前已启用的版本。 */ () => sync.mutate({ path: 'projects/' + selected.project + '/sync' })}>
              立即同步</Button>}
            <Button type="text" danger onClick={/* 取消持续授权。 */ () => decide('revoke')}>
              撤销授权
            </Button>
          </>
        )}
      </div>
      {sync.isSuccess && <p>已提交同步，请在队列查看结果。</p>}
      <ForgeError error={sync.error} />
      {action.data?.matches && (
        <p>
          近期匹配 {action.data.matches.map(/* 题号。 */ (n) => '#' + n).join('、') || '无'}
          ，自动返修{action.data.repair ? '可用' : '未启用'}
        </p>
      )}
      <ForgeError error={action.error} />
    </div>
  );
}
