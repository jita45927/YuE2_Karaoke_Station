export interface StreamGuard {
  begin(): number;
  cancel(): void;
  isCurrent(token: number): boolean;
}

/**
 * 为会话流式请求分配递增令牌。切换或清空会话时调用 cancel，
 * 旧令牌立即失效，迟到的 SSE 事件不会再写入当前消息。
 */
export function createStreamGuard(): StreamGuard {
  let current = 0;
  return {
    begin(): number {
      current += 1;
      return current;
    },
    cancel(): void {
      current += 1;
    },
    isCurrent(token: number): boolean {
      return token === current;
    },
  };
}
