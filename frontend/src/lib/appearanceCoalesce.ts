export interface PatchCoalescer<T extends Record<string, unknown>> {
  /** 合并待提交补丁，延迟窗口结束后统一提交 */
  push(patch: T): void;
  /** 立即提交当前待提交补丁，并等待提交完成 */
  flushNow(): Promise<void>;
  /** 清理定时器与待提交内容，之后不再提交 */
  dispose(): void;
}

export interface PatchCoalescerOptions {
  /** 尾随防抖延迟，默认 120ms */
  delayMs?: number;
  /** 提交失败时的回调，避免产生未处理的 Promise 拒绝 */
  onError?: (error: unknown) => void;
}

/**
 * 高频补丁合并器：把连续的浅合并补丁收敛为一次提交，
 * 避免滑块拖动等场景对 IPC 造成压力。
 */
export function createPatchCoalescer<T extends Record<string, unknown>>(
  submit: (patch: T) => Promise<unknown> | unknown,
  options: PatchCoalescerOptions = {},
): PatchCoalescer<T> {
  const delayMs = options.delayMs ?? 120;
  const onError = options.onError;
  let pending: T | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let disposed = false;
  // 串行提交链，保证提交按顺序执行且 flushNow 可等待
  let chain: Promise<void> = Promise.resolve();

  function clearTimer(): void {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function takePending(): T | null {
    const patch = pending;
    pending = null;
    clearTimer();
    return patch;
  }

  function enqueue(): Promise<void> {
    const patch = takePending();
    if (!patch) return chain;
    chain = chain.then(async () => {
      try {
        await submit(patch);
      } catch (reason) {
        onError?.(reason);
      }
    });
    return chain;
  }

  function push(patch: T): void {
    if (disposed) return;
    pending = pending ? { ...pending, ...patch } : { ...patch };
    clearTimer();
    timer = setTimeout(() => {
      timer = null;
      void enqueue();
    }, delayMs);
  }

  function flushNow(): Promise<void> {
    if (disposed) return Promise.resolve();
    return enqueue();
  }

  function dispose(): void {
    disposed = true;
    clearTimer();
    pending = null;
  }

  return { push, flushNow, dispose };
}
