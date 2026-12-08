export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

let bearer = '';
let csrf = '';

export function setSessionToken(token: string) { bearer = token.trim(); csrf = ''; }
export function clearSession() { bearer = ''; csrf = ''; }
export function setCsrf(token: string) { csrf = token; }

export function usesOidc() {
  return document.querySelector<HTMLMetaElement>('meta[name="stock-auth-mode"]')?.content === 'oidc';
}

export function sessionExpiredMessage() {
  return usesOidc() ? '登录已失效，请通过 Casdoor 重新登录。' : '连接已失效，请重新输入访问令牌。';
}

/** Credentials live only in this page's memory; all requests stay on this origin. */
type RequestOptions = { body?: unknown; signal?: AbortSignal; idempotencyKey?: string; timeoutMs?: number };
export function request<T>(path: string, options: RequestOptions = {}): Promise<T> { return perform<T>(path, options, false); }
export function requestBlob(path: string, options: Pick<RequestOptions, 'signal' | 'timeoutMs'> = {}): Promise<Blob> { return perform<Blob>(path, options, true); }

async function perform<T>(path: string, options: RequestOptions, blob: boolean): Promise<T> {
  if (!path.startsWith('/api/v1/') || path.includes('\\')) throw new Error('无效的请求地址');
  const controller = new AbortController();
  const abort = () => controller.abort();
  options.signal?.addEventListener('abort', abort, { once: true });
  if (options.signal?.aborted) controller.abort();
  const mutation = options.body !== undefined;
  const uploading = mutation && (path === '/api/v1/snapshots' || path === '/api/v1/market-data');
  const maxTimeout = uploading ? 120_000 : 15_000;
  const timer = setTimeout(abort, Math.min(maxTimeout, options.timeoutMs ?? maxTimeout));
  try {
    const headers: Record<string, string> = { Accept: blob ? 'application/json, application/octet-stream' : 'application/json' };
    if (bearer && !usesOidc()) headers.Authorization = `Bearer ${bearer}`;
    if (mutation) {
      if (!csrf) throw new ApiError(403, '登录状态需要刷新，请重新连接后再操作。');
      headers['Content-Type'] = 'application/json';
      headers['X-CSRF-Token'] = csrf;
      headers['Idempotency-Key'] = options.idempotencyKey ?? crypto.randomUUID();
    }
    const response = await fetch(path, {
      method: mutation ? 'POST' : 'GET', credentials: 'same-origin', redirect: 'error', headers,
      body: mutation ? JSON.stringify(options.body) : undefined, signal: controller.signal,
    });
    if (response.status === 401) {
      clearSession();
      throw new ApiError(401, sessionExpiredMessage());
    }
    if (response.ok && blob) return await response.blob() as T;
    const data: unknown = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = data && typeof data === 'object' ? (data as Record<string, unknown>).detail : null;
      const structuredMessage = detail && typeof detail === 'object' ? (detail as Record<string, unknown>).message : null;
      const message = typeof detail === 'string' ? detail : typeof structuredMessage === 'string' ? structuredMessage : response.status === 403
        ? '当前身份无权执行此操作，请重新连接后再试。'
        : `请求未完成（${response.status}），请检查数据或稍后重试。`;
      throw new ApiError(response.status, message);
    }
    return data as T;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (controller.signal.aborted) throw new Error('请求已取消或等待超时，请重试。');
    throw new Error('暂时无法连接工作台，请确认服务已启动后重试。');
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener('abort', abort);
  }
}

export function messageOf(error: unknown) {
  return error instanceof Error ? error.message : '操作未完成，请重试。';
}
