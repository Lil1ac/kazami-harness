import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { discoverModels, probeModelProvider, saveCustomProvider } from '../api';
import { options } from '../test/fixtures';
import type { CustomProviderSettings, OptionsResponse } from '../types';
import { ModelServices } from './ModelServices';

vi.mock('../api', async (original) => ({
  ...(await original<typeof import('../api')>()),
  probeModelProvider: vi.fn(),
  discoverModels: vi.fn(),
  saveCustomProvider: vi.fn(),
}));

it('从空目录一次保存连接、密钥和两个模型，再按当前版本测试', async () => {
  // 模拟认证桌面返回的公开目录，核对密钥只在提交时发送。
  const cache = new QueryClient();
  const desktop: OptionsResponse = { ...options, model_providers: {}, desktop: {
    downloads_directory: 'D:/Downloads', data_directory: 'D:/Harness', credential_source: 'electron_safe_storage',
  } };
  const definition: CustomProviderSettings = {
    name: '测试网关', base_url: 'https://gateway.test/v1', default_model: 'fast', models: ['quality'], model_kinds: { fast: 'chat', quality: 'chat' }, auth: 'bearer', enabled: true,
  };
  const version = 'b'.repeat(64);
  const updated: OptionsResponse = { ...desktop, model_providers: {
    'custom-gateway': { ...definition, version, api_key_env: null, key_configured: true },
  } };
  vi.mocked(saveCustomProvider).mockResolvedValue({ provider: 'custom-gateway', options: updated });
  vi.mocked(probeModelProvider).mockResolvedValue({ connection: 'passed', authentication: 'passed', stream: 'passed', tools: 'passed', error_code: null });
  const view = render(<QueryClientProvider client={cache}><ModelServices options={desktop} /></QueryClientProvider>);
  expect(screen.queryByRole('listitem')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '添加服务商' }));
  const drawer = await screen.findByRole('dialog', { name: '添加服务商' });
  fireEvent.change(within(drawer).getByLabelText('名称'), { target: { value: definition.name } });
  fireEvent.change(within(drawer).getByLabelText('Base URL'), { target: { value: definition.base_url } });
  fireEvent.change(within(drawer).getByLabelText('API Key'), { target: { value: 'offline-test-secret' } });
  fireEvent.change(within(drawer).getByLabelText('默认模型 ID'), { target: { value: definition.default_model } });
  fireEvent.click(within(drawer).getByRole('button', { name: '添加模型' }));
  fireEvent.change(await within(drawer).findByLabelText('模型 ID 2'), { target: { value: 'quality' } });
  fireEvent.click(within(drawer).getByRole('button', { name: /^保\s*存$/ }));
  await vi.waitFor(() => expect(cache.getQueryData(['options'])).toEqual(updated));
  expect(saveCustomProvider).toHaveBeenCalledWith(definition, 'offline-test-secret', undefined);
  expect(JSON.stringify(cache.getQueryData(['options']))).not.toContain('offline-test-secret');
  view.rerender(<QueryClientProvider client={cache}><ModelServices options={updated} /></QueryClientProvider>);
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '测试网关 测试模型' }));
  fireEvent.click(await screen.findByRole('option', { name: 'quality' }));
  fireEvent.click(within(screen.getByRole('listitem')).getByRole('button', { name: '测试连接' }));
  expect(await screen.findByRole('status')).toHaveTextContent('流式输出和工具调用可用');
  expect(probeModelProvider).toHaveBeenCalledWith('custom-gateway', version, 'quality');
});

it('导入远端目录在保存后生效，可为待分类模型指定用途', async () => {
  // 使用固定远端响应，验证发现、导入、人工分类、保存和目录版本对应同一连接。
  const item = options.model_providers['custom-fixture'];
  const desktop: OptionsResponse = { ...options, model_providers: { 'custom-fixture': item }, desktop: {
    downloads_directory: 'D:/Downloads', data_directory: 'D:/Harness', credential_source: 'electron_safe_storage',
  } };
  vi.mocked(discoverModels).mockResolvedValue({ models: [{ id: 'fixture-model', kind: 'chat' }, { id: 'new-id', kind: 'unknown' }] });
  const cache = new QueryClient();
  render(<QueryClientProvider client={cache}><ModelServices options={desktop} /></QueryClientProvider>);
  const savesBefore = vi.mocked(saveCustomProvider).mock.calls.length;
  fireEvent.click(screen.getByRole('button', { name: '刷新目录' }));
  const picker = await screen.findByRole('combobox', { name: '选择待导入模型' });
  expect(discoverModels).toHaveBeenCalledWith('custom-fixture', item.version);
  fireEvent.mouseDown(picker);
  fireEvent.click(await screen.findByRole('option', { name: 'new-id' }));
  fireEvent.click(screen.getByRole('button', { name: '导入所选' }));
  const editor = await screen.findByRole('dialog');
  expect(within(editor).getByLabelText('模型 ID 3')).toHaveValue('new-id');
  expect(saveCustomProvider).toHaveBeenCalledTimes(savesBefore);
  fireEvent.mouseDown(within(editor).getByRole('combobox', { name: '模型用途 3' }));
  fireEvent.click(await screen.findByRole('option', { name: '向量' }));
  vi.mocked(saveCustomProvider).mockResolvedValue({ provider: 'custom-fixture', options: desktop });
  fireEvent.click(within(editor).getByRole('button', { name: /^保\s*存$/ }));
  await vi.waitFor(/* 核对持久化时保留手工旧条目，同时记录所选新条目的用途。 */ () => expect(saveCustomProvider).toHaveBeenLastCalledWith(
    expect.objectContaining({ models: ['offline-custom', 'new-id'], model_kinds: expect.objectContaining({ 'new-id': 'embedding' }) }),
    undefined, { provider: 'custom-fixture', version: item.version },
  ));
});
