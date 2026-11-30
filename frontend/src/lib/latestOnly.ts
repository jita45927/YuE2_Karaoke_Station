export interface LatestOnlyGate {
  next(): number;
  isLatest(token: number): boolean;
}

/**
 * 为并发请求分配递增令牌，只有最后一次请求的令牌有效，
 * 用于丢弃逆序返回的过期响应。
 */
export function createLatestOnly(): LatestOnlyGate {
  let latest = 0;
  return {
    next(): number {
      latest += 1;
      return latest;
    },
    isLatest(token: number): boolean {
      return token === latest;
    },
  };
}
