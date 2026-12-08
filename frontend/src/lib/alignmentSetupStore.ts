import { get, writable } from 'svelte/store';
import { fetchAlignmentSetup } from './alignmentSetupApi.ts';
import type { AlignmentSetupState } from './types.ts';

export const alignmentSetup = writable<AlignmentSetupState | null>(null);

/** 百分比统一夹取到 0-100；null/NaN/非法字符串按 0 处理。 */
export function clampPercent(value: unknown): number {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return 0;
  return Math.min(100, Math.max(0, numeric));
}

export interface AlignmentPollerOptions {
  fetchState: (signal: AbortSignal) => Promise<AlignmentSetupState>;
  applyState: (state: AlignmentSetupState) => void;
  nextDelayMs: () => number;
  requestTimeoutMs?: number;
}

export interface AlignmentPoller {
  ensure(): () => void;
  stop(): void;
}

/**
 * 轮询链由递增的链号标识：退订/重订后旧链的 finally 不能再续排定时器，
 * 否则同一时刻会出现两条并行轮询。
 */
export function createAlignmentPoller(options: AlignmentPollerOptions): AlignmentPoller {
  const requestTimeoutMs = options.requestTimeoutMs ?? 2500;
  let subscribers = 0;
  let active = false;
  let generation = 0;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;

  function stopTimer(): void {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  async function poll(chain: number): Promise<void> {
    if (!active || chain !== generation) return;
    const own = new AbortController();
    controller = own;
    const timeout = setTimeout(() => own.abort(), requestTimeoutMs);
    try {
      const next = await options.fetchState(own.signal);
      if (active && chain === generation) options.applyState(next);
    } catch {
      // 保留上一次状态；本机服务恢复后继续同步。
    } finally {
      clearTimeout(timeout);
      // 被新链接管或已停止：旧链不得清理、也不得续排
      if (controller !== own) return;
      controller = null;
      if (!active || chain !== generation) return;
      timer = setTimeout(() => void poll(chain), options.nextDelayMs());
    }
  }

  function cancelChain(): void {
    generation += 1;
    stopTimer();
    controller?.abort();
    controller = null;
  }

  return {
    ensure(): () => void {
      subscribers += 1;
      if (!active) {
        active = true;
        generation += 1;
        const chain = generation;
        void poll(chain);
      }
      let released = false;
      return () => {
        if (released) return;
        released = true;
        subscribers -= 1;
        if (subscribers > 0) return;
        active = false;
        cancelChain();
      };
    },
    stop(): void {
      subscribers = 0;
      active = false;
      cancelChain();
    },
  };
}

const poller = createAlignmentPoller({
  fetchState: fetchAlignmentSetup,
  applyState: (state) => alignmentSetup.set(state),
  nextDelayMs: () => (get(alignmentSetup)?.status === 'running' ? 1000 : 4000),
});

export function ensureAlignmentSetupSync(): () => void {
  return poller.ensure();
}

export function setAlignmentSetup(state: AlignmentSetupState | null): void {
  alignmentSetup.set(state);
}
