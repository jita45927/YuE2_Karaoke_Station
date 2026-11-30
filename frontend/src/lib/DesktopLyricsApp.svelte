<script lang="ts">
  import { onMount } from 'svelte';
  import type { DesktopLyricsSnapshot, LyricsStatus } from './types';

  const defaultAppearance = {
    fontSize: 42,
    color: '#ffffff',
    opacity: 0.92,
    strokeWidth: 2,
    strokeColor: '#101014',
    shadow: true,
    shadowBlur: 12,
  };

  const emptyMessages: Record<LyricsStatus, string> = {
    missing: '暂无同步歌词',
    pending: '等待歌词对齐',
    processing: '正在识别歌词，音频可正常播放',
    ready: '暂无同步歌词',
    estimated: '暂无估算歌词',
    instrumental: '纯音乐',
    failed: '歌词暂不可用，不影响音频播放',
  };

  let snapshot: DesktopLyricsSnapshot | null = null;
  let loadError: string | null = null;

  $: appearance = snapshot?.appearance ?? defaultAppearance;
  $: state = snapshot?.state ?? null;
  $: currentLine = state?.current_line ?? null;
  $: nextLine = state?.next_line ?? null;
  $: hasLines = Boolean(currentLine || nextLine);
  $: emptyMessage = !state?.song_id ? '选择歌曲后显示桌面歌词' : emptyMessages[state.status];
  $: visualStyle = [
    `--lyrics-size:${appearance.fontSize}px`,
    `--lyrics-color:${appearance.color}`,
    `--lyrics-opacity:${appearance.opacity}`,
    `--lyrics-stroke:${appearance.strokeWidth}px`,
    `--lyrics-stroke-color:${appearance.strokeColor}`,
    `--lyrics-shadow:${appearance.shadow ? `0 2px ${appearance.shadowBlur}px rgba(0,0,0,.9)` : 'none'}`,
  ].join(';');

  onMount(() => {
    let active = true;
    const bridge = window.desktopLyrics;
    if (!bridge) {
      loadError = '桌面歌词需要在 YuE2 桌面应用中运行';
      return;
    }
    const unsubscribe = bridge.onUpdate((nextSnapshot) => {
      if (active) snapshot = nextSnapshot;
    });
    void bridge.getSnapshot()
      .then((initialSnapshot) => {
        if (active) snapshot = initialSnapshot;
      })
      .catch((error: unknown) => {
        if (active) loadError = error instanceof Error ? error.message : '桌面歌词状态读取失败';
      });
    return () => {
      active = false;
      unsubscribe();
    };
  });
</script>

<main
  class:locked={snapshot?.locked ?? false}
  style={visualStyle}
  data-playing={state?.playing ?? false}
  data-testid="desktop-lyrics-window"
>
  <div class="lock-indicator" aria-hidden={!snapshot?.locked}>{snapshot?.locked ? '已锁定' : ''}</div>
  {#if loadError}
    <p class="empty" role="status">{loadError}</p>
  {:else if hasLines}
    <div class="lyrics-copy" aria-live="polite" aria-atomic="true">
      <p class="current" class:waiting={!currentLine} data-testid="current-line">
        {currentLine?.text || '…'}
      </p>
      {#if nextLine}
        <p class="next" data-testid="next-line">{nextLine.text || '♪'}</p>
      {/if}
    </div>
    {#if state && !state.playing}<span class="playback-state">已暂停</span>{/if}
  {:else}
    <p class="empty" data-testid="empty-state" aria-live="polite">
      {snapshot ? emptyMessage : '正在连接桌面歌词…'}
    </p>
  {/if}
</main>

<style>
  :global(html), :global(body) { width: 100%; height: 100%; margin: 0; overflow: hidden; background: transparent; }
  :global(body) { font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif; }
  main {
    position: relative;
    box-sizing: border-box;
    width: 100%;
    height: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 28px 42px 24px;
    background: transparent;
    cursor: move;
    user-select: none;
    -webkit-user-select: none;
    -webkit-app-region: drag;
  }
  .lyrics-copy { width: 100%; color: var(--lyrics-color); opacity: var(--lyrics-opacity); text-align: center; }
  p { margin: 0; overflow-wrap: anywhere; }
  .current, .next, .empty {
    -webkit-text-stroke: var(--lyrics-stroke) var(--lyrics-stroke-color);
    paint-order: stroke fill;
    text-shadow: var(--lyrics-shadow);
  }
  .current { font-size: var(--lyrics-size); font-weight: 700; line-height: 1.3; letter-spacing: .04em; }
  .current.waiting { opacity: .55; }
  .next { margin-top: 9px; font-size: calc(var(--lyrics-size) * .58); font-weight: 500; line-height: 1.35; opacity: .72; }
  .empty { max-width: 100%; color: var(--lyrics-color); opacity: var(--lyrics-opacity); font-size: calc(var(--lyrics-size) * .58); line-height: 1.6; text-align: center; }
  .playback-state { position: absolute; right: 14px; bottom: 8px; color: rgba(255,255,255,.65); font-size: 10px; text-shadow: 0 1px 3px #000; }
  .lock-indicator { position: absolute; top: 7px; right: 12px; color: rgba(255,255,255,.55); font-size: 10px; text-shadow: 0 1px 3px #000; }
  @media (prefers-reduced-motion: reduce) { main { scroll-behavior: auto; } }
</style>
