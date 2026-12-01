<script lang="ts">
  import { onMount } from 'svelte';
  import { getDesktopLyricsBridge } from './desktopLyrics.ts';
  import type { DesktopLyricsBridge, DesktopLyricsSnapshot } from './types.ts';

  let bridge: DesktopLyricsBridge | null = null;
  let snapshot: DesktopLyricsSnapshot | null = null;
  let busy = false;

  onMount(() => {
    bridge = getDesktopLyricsBridge();
    if (!bridge) return;
    const current = bridge;
    const unsubscribe = current.onSettingsChanged((next) => {
      snapshot = next;
    });
    void current.getSnapshot()
      .then((next) => { snapshot = next; })
      .catch(() => {
        // 读取失败时保持按钮可用，点击仍会尝试切换
      });
    return () => {
      unsubscribe();
    };
  });

  async function toggle(): Promise<void> {
    if (!bridge || busy) return;
    busy = true;
    try {
      snapshot = snapshot?.visible ? await bridge.hide() : await bridge.show();
    } catch {
      // 主界面切换失败不打断播放，保持原状态
    } finally {
      busy = false;
    }
  }
</script>

{#if bridge}
  <button
    type="button"
    class="settings-button lyrics-button"
    class:visible={snapshot?.visible}
    aria-label={snapshot?.visible ? '隐藏桌面歌词' : '显示桌面歌词'}
    aria-pressed={snapshot?.visible ?? false}
    title={snapshot?.visible ? '隐藏桌面歌词' : '显示桌面歌词'}
    disabled={busy}
    on:click={toggle}
  >
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <rect x="3" y="6" width="18" height="12" rx="2" />
      <path d="M6.5 10.5h6M6.5 13.5h11M15.5 10.5h2" />
    </svg>
  </button>
{/if}

<style>
  .lyrics-button.visible {
    color: var(--accent, #e8ff65);
    border-color: rgba(var(--accent-rgb, 232, 255, 101), 0.35);
    background: rgba(var(--accent-rgb, 232, 255, 101), 0.06);
  }

  .lyrics-button:disabled {
    opacity: 0.55;
    cursor: default;
  }
</style>
