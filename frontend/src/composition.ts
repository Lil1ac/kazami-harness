/** 展示宿主或某次运行已经固定的插件目录，不根据当前用户设置重算历史。 */
export interface CompositionSnapshot {
  profile: string; // 宿主选用的命名组合。
  fingerprint: string; // 组合和影响执行配置的稳定摘要。
  plugins: { id: string; version: string }[]; // 按实际装配顺序列出插件。
  services: Record<string, string>; // 稳定服务接口与实际提供插件，替换实现仍保留 UI 能力。
  stages: { id: string; plugin: string }[]; // 本组合登记的生命周期组件及其来源。
  roles: Record<string, Record<string, string[]>>; // 每个角色按阶段列出已编译的组件顺序。
}

/** 从宿主或运行快照检查服务 key；尚未取得快照时不提供该能力的操作。 */
export function hasService(snapshot: CompositionSnapshot | undefined, key: string): boolean {
  return Boolean(snapshot && Object.hasOwn(snapshot.services, key));
}
