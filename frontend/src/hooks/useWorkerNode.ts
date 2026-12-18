import { useCallback, useSyncExternalStore } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { OptionsResponse } from '../types';

/** 跟随工作台已读取的宿主选项变化。未接入托管节点时返回 undefined，不增加连接请求。 */
export function useWorkerNode() {
  const client = useQueryClient();
  // 仅订阅已有缓存，不注册第二个 queryFn，避免刷新配置时覆盖工作台的读取函数。
  const subscribe = useCallback(/* 只在节点信息可能变化时通知 React，返回退订函数。 */ (notify: () => void) =>
    client.getQueryCache().subscribe(/* 过滤事件、消息等无关变动。 */ event => {
      if (event.query.queryKey[0] === 'options') notify();
    }), [client]);
  return useSyncExternalStore(subscribe, /* 引用不变时不重绘。 */ () =>
    client.getQueryData<OptionsResponse>(['options'])?.node);
}
