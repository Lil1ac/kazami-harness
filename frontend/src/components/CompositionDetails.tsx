import type { CompositionSnapshot } from '../composition';
import { lifecycleStages } from '../lifecycle';

/** 诊断展开某个角色时显示其产品名称；新增角色沿用快照中的标识。 */
const roleLabels: Record<string, string> = { root: '主 Agent', explore: '探索', review: '审阅', develop: '开发' };

/** 展示指定 snapshot 的实际组合；toolSources 仅在运行详情提供并来自该运行的启动事件。 */
export function CompositionDetails({ snapshot, toolSources, showStages = false }: {
  snapshot: CompositionSnapshot; // 配置页为宿主组合，运行页为落盘的当轮组合。
  toolSources?: Record<string, string>; // 键为已开放的工具，值为贡献插件 ID。
  showStages?: boolean; // 运行诊断同时列出组合登记的组件，供与实际进入的阶段比较。
}) {
  const owners = new Map(snapshot.stages.map(/* 按组件 ID 查找固定来源。 */ (item) => [item.id, item.plugin]));
  return (
    <details className="diagnostic-section">
      <summary>插件组合 · {snapshot.profile}</summary>
      <dl className="compact-dl">
        <div><dt>组合指纹</dt><dd><code>{snapshot.fingerprint}</code></dd></div>
        {snapshot.services['workspace.search'] && <div>
          <dt>代码检索</dt>
          <dd>{snapshot.services['workspace.search'] === 'search.python' ? 'Python 符号与文本'
            : snapshot.services['workspace.search'] === 'search.text' ? '文本检索' : snapshot.services['workspace.search']}</dd>
        </div>}
        <div><dt>已装配插件</dt><dd><ul>
          {snapshot.plugins.map((plugin) => (
            <li key={plugin.id}><code>{plugin.id}</code> · {plugin.version}</li>
          ))}
        </ul></dd></div>
        {toolSources && <div><dt>启动时开放的工具</dt><dd><ul>
          {Object.entries(toolSources).map(([tool, plugin]) => (
            <li key={tool}><code>{tool}</code> · {plugin}</li>
          ))}
        </ul></dd></div>}
        {showStages && snapshot.stages.length > 0 && <div>
          <dt>已装配组件</dt>
          <dd>{Object.entries(snapshot.roles).map(/* 按角色独立展开，顺序源自同一次装配。 */ ([role, stages]) => (
            <details key={role}>
              <summary>{roleLabels[role] || role}</summary>
              <dl>{Object.entries(stages).map(/* 该角色在每个阶段的注册表由宿主校验。 */ ([stage, components]) => (
                <div key={stage}>
                  <dt>{lifecycleStages[stage as keyof typeof lifecycleStages] || stage}</dt>
                  <dd><ol>{components.map(/* 保留执行器编译后的顺序。 */ (id) => (
                    <li key={id}><code>{id}</code> · {owners.get(id)}</li>
                  ))}</ol></dd>
                </div>
              ))}</dl>
            </details>
          ))}</dd>
        </div>}
      </dl>
    </details>
  );
}
