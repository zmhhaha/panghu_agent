import { beforeEach, expect, it, vi } from 'vitest';
import { clearSession, request, requestBlob, setCsrf, setSessionToken } from './api';

beforeEach(() => { clearSession(); vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { headers: { 'content-type': 'application/json' } }))); });

it('requires a real CSRF token before writes and rejects foreign API targets', async () => {
  await expect(request('/api/v1/snapshots', { body: {} })).rejects.toThrow('登录状态需要刷新');
  await expect(request('https://other.example/api/v1/me')).rejects.toThrow('无效的请求地址');
  expect(fetch).not.toHaveBeenCalled();
});

it('downloads authenticated source blobs only from the same API and refuses redirects', async () => {
  setSessionToken('private-download-token');
  const body = '{"source_id":"source-a","records":[]}';
  vi.mocked(fetch).mockResolvedValueOnce(new Response(body, { headers: { 'content-type': 'application/json' } }));
  const blob = await requestBlob('/api/v1/stocks/600001.SH/sources/source-a');
  const content = await new Promise(resolve => { const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.readAsText(blob); });
  expect(content).toBe(body);
  expect(vi.mocked(fetch).mock.calls[0][1]).toMatchObject({ method: 'GET', credentials: 'same-origin', redirect: 'error', headers: { Authorization: 'Bearer private-download-token' } });
  await expect(requestBlob('https://external.example/raw.json')).rejects.toThrow('无效的请求地址');
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('keeps mutations idempotently identified and clears credentials after unauthorized', async () => {
  setSessionToken('private'); setCsrf('csrf');
  await request('/api/v1/snapshots', { body: { stocks: [] } });
  await request('/api/v1/market-data', { body: { calendar: [], bars: [] } });
  const calls = vi.mocked(fetch).mock.calls;
  const first = calls[0][1]!.headers as Record<string, string>;
  const second = calls[1][1]!.headers as Record<string, string>;
  expect(first.Authorization).toBe('Bearer private');
  expect(first['Idempotency-Key']).not.toBe(second['Idempotency-Key']);
  vi.mocked(fetch).mockResolvedValueOnce(new Response('{}', { status: 401 }));
  await expect(request('/api/v1/me')).rejects.toThrow('连接已失效');
  await request('/api/v1/me');
  expect(vi.mocked(fetch).mock.calls.at(-1)![1]!.headers).not.toHaveProperty('Authorization');
});
