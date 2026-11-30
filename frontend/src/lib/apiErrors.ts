export const LOCAL_SERVICE_UNREACHABLE_MESSAGE = '无法连接本机服务，请确认服务已启动后重试';

const NETWORK_ERROR_PATTERN = /failed to fetch|networkerror|load failed|fetch failed|err_connection/i;

export function isAbortError(error: unknown): boolean {
  return (
    typeof error === 'object' &&
    error !== null &&
    (error as { name?: unknown }).name === 'AbortError'
  );
}

export function isNetworkError(error: unknown): boolean {
  if (isAbortError(error)) return false;
  if (error instanceof TypeError) return true;
  return error instanceof Error && NETWORK_ERROR_PATTERN.test(error.message);
}

/**
 * 把浏览器 fetch 的网络失败（Failed to fetch / fetch failed 等）统一成中文提示，
 * 保留后端返回的业务错误与中止错误。
 */
export function normalizeNetworkError(error: unknown): Error {
  if (isNetworkError(error)) return new Error(LOCAL_SERVICE_UNREACHABLE_MESSAGE);
  if (error instanceof Error) return error;
  return new Error(LOCAL_SERVICE_UNREACHABLE_MESSAGE);
}
