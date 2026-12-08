const DEFAULT_BACKEND_URL = 'http://127.0.0.1:8765';

interface RuntimeInfo {
  backendUrl: string;
  token: string;
}

let runtimeInfoPromise: Promise<RuntimeInfo> | null = null;
let fetchInstalled = false;

function fallbackBackendUrl(): string {
  return import.meta.env?.VITE_BACKEND_URL || DEFAULT_BACKEND_URL;
}

/** 打包态从 Electron bridge 读取一次性令牌；网页版无 bridge 时返回空串。 */
function loadRuntimeInfo(): Promise<RuntimeInfo> {
  if (runtimeInfoPromise) return runtimeInfoPromise;
  if (typeof window === 'undefined' || !window.karaoke) {
    return Promise.resolve({ backendUrl: fallbackBackendUrl(), token: '' });
  }
  runtimeInfoPromise = (async () => {
    try {
      const info = await window.karaoke!.getRuntimeInfo();
      return {
        backendUrl: info.backend_url || fallbackBackendUrl(),
        token: (info.api_token || '').trim(),
      };
    } catch {
      return { backendUrl: fallbackBackendUrl(), token: '' };
    }
  })();
  return runtimeInfoPromise;
}

export async function getApiToken(): Promise<string> {
  return (await loadRuntimeInfo()).token;
}

/** 媒体/资源 URL 无法携带请求头，改用查询参数传递令牌。 */
export async function withApiToken(url: string): Promise<string> {
  const token = await getApiToken();
  if (!token) return url;
  const separator = url.includes('?') ? '&' : '?';
  return `${url}${separator}token=${encodeURIComponent(token)}`;
}

function isBackendRequest(url: string, backendUrl: string): boolean {
  try {
    return new URL(url).origin === new URL(backendUrl).origin;
  } catch {
    return false;
  }
}

/** 只包装一次全局 fetch，仅对后端同源请求补 X-Karaoke-Token。 */
export function installApiTokenFetch(): void {
  if (fetchInstalled || typeof globalThis.fetch !== 'function') return;
  fetchInstalled = true;
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async (
    input: RequestInfo | URL,
    init?: RequestInit,
  ): Promise<Response> => {
    const { backendUrl, token } = await loadRuntimeInfo();
    if (!token) return originalFetch(input, init);
    let request: Request;
    try {
      request = new Request(input, init);
    } catch {
      return originalFetch(input, init);
    }
    if (!isBackendRequest(request.url, backendUrl)) return originalFetch(input, init);
    if (request.headers.has('X-Karaoke-Token')) return originalFetch(input, init);
    const headers = new Headers(request.headers);
    headers.set('X-Karaoke-Token', token);
    return originalFetch(request, { headers });
  }) as typeof fetch;
}
