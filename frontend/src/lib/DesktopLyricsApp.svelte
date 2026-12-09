<script lang="ts">
  import { onMount } from 'svelte';
  import { karaokeLineSpanSeconds } from './desktopLyrics.ts';
  import type {
    DesktopLyricsAppearance,
    DesktopLyricsPlaybackState,
    DesktopLyricsSnapshot,
    LyricsStatus,
  } from './types';

  const defaultAppearance: DesktopLyricsAppearance = {
    fontSize: 42,
    color: '#ffffff',
    opacity: 0.92,
    strokeWidth: 2,
    strokeColor: '#101014',
    shadow: true,
    shadowBlur: 12,
    windowWidth: 700,
    alignment: 'center',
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
  let currentEl: HTMLElement | null = null;
  let handleEl: HTMLElement | null = null;
  let dragging = false;
  // 调整歌词框宽度期间显示辅助边框，松开后隐藏
  let showGuide = false;
  // 窗口默认穿透，只有光标靠近上边框圆点时临时接收鼠标事件
  let interactive = false;
  let suppressUntil = 0;
  // 切歌冷却：换歌后短暂留白，避免歌词加载提示一闪而过
  let settlingSongId: string | null = null;
  let settling = false;
  let settleTimer: ReturnType<typeof setTimeout> | undefined;
  // 圆点显示 10px，热区扩大到直径 32px，便于点中
  const HANDLE_HIT_RADIUS = 16;

  function noteSongChange(songId: string | null): void {
    if (songId === settlingSongId) return;
    settlingSongId = songId;
    clearTimeout(settleTimer);
    if (!songId) {
      settling = false;
      return;
    }
    settling = true;
    settleTimer = setTimeout(() => { settling = false; }, 800);
  }

  function setInteractive(next: boolean): void {
    if (interactive === next) return;
    interactive = next;
    void window.desktopLyrics?.setPassthrough(!next);
  }

  function isNearHandle(event: MouseEvent): boolean {
    const rect = handleEl?.getBoundingClientRect();
    if (!rect) return false;
    const distance = Math.hypot(
      event.clientX - (rect.left + rect.width / 2),
      event.clientY - (rect.top + rect.height / 2),
    );
    return distance <= HANDLE_HIT_RADIUS;
  }

  let pressed = false;
  let pressStart = { x: 0, y: 0 };

  function settleAfterPointer(): void {
    // 松开后恢复穿透，短暂抑制避免同一位置的 mousemove 立刻切回交互
    suppressUntil = performance.now() + 200;
    setInteractive(false);
  }

  function finishDragging(): void {
    if (!dragging) return;
    dragging = false;
    void window.desktopLyrics?.endDrag();
    settleAfterPointer();
  }

  function handleMouseMove(event: MouseEvent): void {
    if (pressed && !dragging) {
      if (event.buttons === 0) {
        pressed = false;
        settleAfterPointer();
        return;
      }
      // 位移超过 3px 才视为拖动，否则保持待定以便识别单击
      if (!snapshot?.locked
        && Math.hypot(event.clientX - pressStart.x, event.clientY - pressStart.y) >= 3) {
        dragging = true;
        void window.desktopLyrics?.startDrag();
      }
      return;
    }
    if (dragging) {
      if (event.buttons === 0) finishDragging();
      return;
    }
    if (performance.now() < suppressUntil) return;
    setInteractive(isNearHandle(event));
  }

  function handleMouseLeave(): void {
    if (dragging) return;
    pressed = false;
    setInteractive(false);
  }

  // 热区内任意位置按下都进入待定：拖动则移动字幕，单击则切换播放/暂停
  function handleMouseDown(event: MouseEvent): void {
    if (event.button !== 0 || dragging || pressed) return;
    if (!isNearHandle(event)) return;
    event.preventDefault();
    pressed = true;
    pressStart = { x: event.clientX, y: event.clientY };
  }

  function handleMouseUp(): void {
    if (dragging) {
      finishDragging();
      return;
    }
    if (!pressed) return;
    pressed = false;
    // 未发生位移的单击 → 切换播放/暂停
    void window.desktopLyrics?.requestTogglePlayback();
    settleAfterPointer();
  }

  // 扫色基准：收到快照时记录位置与本地时间，之后由 rAF 外推，避免等下一次快照
  interface SweepAnchor {
    position: number;
    at: number;
    start: number;
    span: number;
    playing: boolean;
  }

  let anchor: SweepAnchor = { position: 0, at: 0, start: 0, span: 1, playing: false };
  let anchorLineKey = '';

  function syncAnchor(current: DesktopLyricsPlaybackState | null): void {
    const now = performance.now();
    if (!current?.current_line) {
      anchorLineKey = '';
      anchor = { position: 0, at: now, start: 0, span: 1, playing: false };
      return;
    }
    const start = current.current_line.start_seconds;
    const span = karaokeLineSpanSeconds(
      start,
      current.current_line.text,
      current.next_line?.start_seconds,
    );
    const lineKey = `${current.current_line.start_seconds}:${current.current_line.text}`;

    if (lineKey !== anchorLineKey) {
      // 换行：直接以快照位置为新基准
      anchorLineKey = lineKey;
      anchor = { position: current.position_seconds, at: now, start, span, playing: current.playing };
      return;
    }

    // 同一行：位置偏差小时沿用外推值，避免每 250ms 快照回跳；偏差大时才硬校正
    const projected = anchor.position + (anchor.playing ? (now - anchor.at) / 1000 : 0);
    const drift = current.position_seconds - projected;
    anchor = {
      position: Math.abs(drift) > 0.45 ? current.position_seconds : projected,
      at: now,
      start,
      span,
      playing: current.playing,
    };
  }

  $: appearance = snapshot?.appearance ?? defaultAppearance;
  $: state = snapshot?.state ?? null;
  $: currentLine = state?.current_line ?? null;
  $: nextLine = state?.next_line ?? null;
  $: hasLines = Boolean(currentLine || nextLine);
  $: emptyMessage = !state?.song_id ? '选择歌曲后显示桌面歌词' : emptyMessages[state.status];
  $: syncAnchor(state);
  $: noteSongChange(state?.song_id ?? null);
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
    let frame = 0;

    window.addEventListener('mousemove', handleMouseMove);
    window.addEventListener('mousedown', handleMouseDown);
    window.addEventListener('mouseup', handleMouseUp);
    window.addEventListener('mouseleave', handleMouseLeave);

    // 每帧根据本地时钟外推扫色进度，直接写样式，不经过 Svelte 更新
    const tick = (now: number) => {
      if (currentEl) {
        const elapsed = anchor.playing ? (now - anchor.at) / 1000 : 0;
        const ratio = (anchor.position + elapsed - anchor.start) / anchor.span;
        const percent = Math.min(1, Math.max(0, ratio)) * 100;
        currentEl.style.setProperty('--progress', `${percent.toFixed(2)}%`);
      }
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);

    const bridge = window.desktopLyrics;
    if (!bridge) {
      loadError = '桌面歌词需要在 YuE2 桌面应用中运行';
      return () => {
        finishDragging();
        clearTimeout(settleTimer);
        cancelAnimationFrame(frame);
        window.removeEventListener('mousemove', handleMouseMove);
        window.removeEventListener('mousedown', handleMouseDown);
        window.removeEventListener('mouseup', handleMouseUp);
        window.removeEventListener('mouseleave', handleMouseLeave);
      };
    }
    const unsubscribe = bridge.onUpdate((nextSnapshot) => {
      if (active) snapshot = nextSnapshot;
    });
    const offGuide = bridge.onBoundsGuide((visible) => {
      if (active) showGuide = visible;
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
      finishDragging();
      clearTimeout(settleTimer);
      cancelAnimationFrame(frame);
      window.removeEventListener('mousemove', handleMouseMove);
      window.removeEventListener('mousedown', handleMouseDown);
      window.removeEventListener('mouseup', handleMouseUp);
      window.removeEventListener('mouseleave', handleMouseLeave);
      unsubscribe();
      offGuide();
    };
  });
</script>

<main
  class:locked={snapshot?.locked ?? false}
  class:guide={showGuide}
  style={visualStyle}
  data-playing={state?.playing ?? false}
  data-align={appearance.alignment}
  data-testid="desktop-lyrics-window"
>
  <button
    class="drag-handle"
    class:dragging
    type="button"
    tabindex="-1"
    aria-label="拖动桌面歌词"
    bind:this={handleEl}
  ></button>
  <div class="lock-indicator" aria-hidden={!snapshot?.locked}>{snapshot?.locked ? '已锁定' : ''}</div>
  {#if loadError}
    <p class="empty" role="status">{loadError}</p>
  {:else if hasLines}
    <div class="lyrics-copy" aria-live="polite" aria-atomic="true">
      <p
        class="current"
        class:waiting={!currentLine}
        class:karaoke={Boolean(currentLine)}
        bind:this={currentEl}
        data-testid="current-line"
        data-text={currentLine?.text || '…'}
      >{currentLine?.text || '…'}</p>
      {#if nextLine}
        <p class="next" data-testid="next-line">{nextLine.text || '♪'}</p>
      {/if}
    </div>
    {#if state && !state.playing}<span class="playback-state">已暂停</span>{/if}
  {:else if state?.lyrics_pending || settling}
    <!-- 切歌过渡期：新歌歌词尚未就绪，保持空白避免闪现提示文案 -->
    <p class="empty" aria-hidden="true"></p>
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
    padding: 8px 18px;
    background: transparent;
    user-select: none;
    -webkit-user-select: none;
  }
  /* 调整歌词框宽度期间显示的辅助边框，松开滑块后隐藏 */
  main.guide { box-shadow: inset 0 0 0 1px #ff3b30; }
  .lyrics-copy { width: 100%; color: var(--lyrics-color); opacity: var(--lyrics-opacity); text-align: center; }
  main[data-align='left'] .lyrics-copy { text-align: left; }
  main[data-align='right'] .lyrics-copy { text-align: right; }
  p { margin: 0; overflow-wrap: anywhere; }
  .current, .next, .empty {
    -webkit-text-stroke: var(--lyrics-stroke) var(--lyrics-stroke-color);
    paint-order: stroke fill;
    text-shadow: var(--lyrics-shadow);
  }
  .current { position: relative; font-size: var(--lyrics-size); font-weight: 700; line-height: 1.3; letter-spacing: .04em; }
  .current.waiting { opacity: .55; }
  /* 随唱扫色：强调色图层按已演唱比例从左到右裁切显示 */
  .current.karaoke::after {
    content: attr(data-text);
    position: absolute;
    inset: 0;
    color: var(--accent, #e8ff65);
    clip-path: inset(0 calc(100% - var(--progress, 0%)) 0 0);
    pointer-events: none;
  }
  .next { margin-top: 9px; font-size: calc(var(--lyrics-size) * .58); font-weight: 500; line-height: 1.35; opacity: .72; }
  .empty { max-width: 100%; color: var(--lyrics-color); opacity: var(--lyrics-opacity); font-size: calc(var(--lyrics-size) * .58); line-height: 1.6; text-align: center; }
  .playback-state { position: absolute; right: 14px; bottom: 8px; color: rgba(255,255,255,.65); font-size: 10px; text-shadow: 0 1px 3px #000; }
  .lock-indicator { position: absolute; top: 7px; right: 12px; color: rgba(255,255,255,.55); font-size: 10px; text-shadow: 0 1px 3px #000; }
  /* 上边框正中的强调色拖动圆点：光标靠近时窗口才临时接收鼠标事件 */
  .drag-handle {
    position: absolute;
    top: 2px;
    left: 50%;
    width: 10px;
    height: 10px;
    padding: 0;
    border: 0;
    border-radius: 50%;
    background: var(--accent, #e8ff65);
    box-shadow: 0 0 6px rgba(var(--accent-rgb, 232, 255, 101), .8);
    transform: translateX(-50%);
    opacity: .9;
    cursor: grab;
  }
  .drag-handle.dragging { cursor: grabbing; opacity: 1; }
  /* 播放中圆点呼吸闪烁 */
  @keyframes handle-breathe {
    0%, 100% { opacity: .55; transform: translateX(-50%) scale(.86); box-shadow: 0 0 4px rgba(var(--accent-rgb, 232, 255, 101), .45); }
    50% { opacity: 1; transform: translateX(-50%) scale(1.15); box-shadow: 0 0 10px rgba(var(--accent-rgb, 232, 255, 101), .95); }
  }
  main[data-playing='true'] .drag-handle { animation: handle-breathe 1.8s ease-in-out infinite; }
  @media (prefers-reduced-motion: reduce) { main { scroll-behavior: auto; } }
</style>
