import { get, writable } from 'svelte/store';
import { fetchAlignmentSetup } from './alignmentSetupApi.ts';
import type { AlignmentSetupState } from './types.ts';

export const alignmentSetup = writable<AlignmentSetupState | null>(null);

let subscribers = 0;
let active = false;
let timer: ReturnType<typeof setTimeout> | null = null;
let controller: AbortController | null = null;

async function poll(): Promise<void> {
  if (!active) return;
  controller = new AbortController();
  const timeout = setTimeout(() => controller?.abort(), 2500);
  try {
    alignmentSetup.set(await fetchAlignmentSetup(controller.signal));
  } catch {
    // 保留上一次状态；本机服务恢复后继续同步。
  } finally {
    clearTimeout(timeout);
    if (active) {
      const running = get(alignmentSetup)?.status === 'running';
      timer = setTimeout(() => void poll(), running ? 1000 : 4000);
    }
  }
}

export function ensureAlignmentSetupSync(): () => void {
  subscribers += 1;
  if (!active) {
    active = true;
    void poll();
  }
  let released = false;
  return () => {
    if (released) return;
    released = true;
    subscribers -= 1;
    if (subscribers > 0) return;
    active = false;
    if (timer) clearTimeout(timer);
    timer = null;
    controller?.abort();
    controller = null;
  };
}

export function setAlignmentSetup(state: AlignmentSetupState | null): void {
  alignmentSetup.set(state);
}
