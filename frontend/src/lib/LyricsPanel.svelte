<script lang="ts">
  import { tick } from 'svelte';
  import { findLyricLineIndex } from './lrc';
  import { alignmentSetup } from './alignmentSetupStore.ts';
  import { retrySongLyrics } from './playerApi';
  import type { LyricsState, LyricsStatus } from './types';

  export let songId: string | null = null;
  export let currentTime = 0;
  export let state: LyricsState | null = null;
  export let status: LyricsStatus = 'missing';
  export let refreshToken: string | number = 0;
  export let onSeek: ((seconds: number) => void) | undefined = undefined;

  const labels: Record<LyricsStatus, string> = {
    missing: '暂无歌词',
    pending: '等待歌词对齐',
    processing: '正在识别歌词',
    ready: '真实同步歌词',
    estimated: '估算歌词',
    instrumental: '纯音乐',
    failed: '歌词处理失败',
  };

  let viewport: HTMLElement;
  let retrying = false;
  let retryError = '';

  $: details = state?.song_id === songId ? state : null;
  $: lines = details?.lines ?? [];
  $: viewStatus = details?.status ?? status;
  $: currentIndex = findLyricLineIndex(lines, currentTime);
  $: lowConfidence = new Set(details?.low_confidence_line_indexes ?? []);
  $: scrollKey = `${currentIndex}|${refreshToken}`;
  $: if (viewport && scrollKey) void scrollToLine(currentIndex);
  $: downloadingModel =
    $alignmentSetup?.status === 'running' &&
    ($alignmentSetup.phase === 'downloading_demucs' || $alignmentSetup.phase === 'downloading_whisper');
  $: downloadPercent = $alignmentSetup?.percent ?? null;

  async function scrollToLine(index: number) {
    if (index < 0) return;
    await tick();
    const active = viewport?.querySelector(`[data-line-index="${index}"]`);
    active?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  async function retry(): Promise<void> {
    if (!songId || retrying) return;
    retrying = true;
    retryError = '';
    try {
      await retrySongLyrics(songId);
    } catch (error) {
      retryError = error instanceof Error ? error.message : '歌词重试失败';
    } finally {
      retrying = false;
    }
  }
</script>

<section class="lyrics-panel" aria-label="同步歌词">
  <header>
    <span>歌词</span>
    <span class:ready={viewStatus === 'ready'} class="state">{labels[viewStatus]}</span>
  </header>

  {#if details?.stats && Number.isFinite(details.stats.coverage)}
    <div class="coverage">
      对齐覆盖率 {(details.stats.coverage * 100).toFixed(1)}%
      {#if details.backend?.device}· {details.backend.device}/{details.backend.compute_type || 'int8'}{/if}
    </div>
  {/if}

  {#if viewStatus === 'estimated'}
    <p class="notice">当前为估算时间，不是真实语音识别对齐。</p>
  {:else if viewStatus === 'failed'}
    <p class="notice error">{details?.error || '歌词处理失败，音频仍可正常播放。'}</p>
  {:else if details?.error}
    <p class="notice">{details.error}</p>
  {/if}

  <div class="lyrics-viewport" bind:this={viewport} aria-live="polite">
    {#if !songId}
      <p class="empty">选择歌曲后，歌词会在这里显示</p>
    {:else if lines.length > 0}
      <ol>
        {#each lines as line, index (`${index}-${line.start_seconds}-${line.text}`)}
          <li>
            <button
              type="button"
              data-line-index={index}
              class:active={index === currentIndex}
              class:low-confidence={lowConfidence.has(index)}
              aria-current={index === currentIndex ? 'true' : undefined}
              on:click={() => onSeek?.(line.start_seconds)}
            >
              <span>{line.text || '♪'}</span>
              {#if lowConfidence.has(index)}<small>低置信</small>{/if}
            </button>
          </li>
        {/each}
      </ol>
    {:else if viewStatus === 'pending' || viewStatus === 'processing'}
      <div class="empty processing">
        <span class="spinner" aria-hidden="true"></span>
        {#if downloadingModel}
          <p>{$alignmentSetup?.message || '正在下载歌词模型'}</p>
          {#if downloadPercent !== null}
            <div
              class="download-bar"
              role="progressbar"
              aria-label={$alignmentSetup?.message || '正在下载歌词模型'}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(downloadPercent)}
            >
              <span style:width={`${Math.min(100, Math.max(0, downloadPercent))}%`}></span>
            </div>
          {/if}
        {:else}
          <p>{viewStatus === 'processing' ? '正在本机分离人声并识别词级时间…' : '歌词已排队，音频无需等待即可播放'}</p>
          {#if $alignmentSetup?.status === 'running'}<p class="hint">{$alignmentSetup.message}</p>{/if}
        {/if}
      </div>
    {:else if viewStatus === 'failed'}
      <p class="empty">歌词未生成，不影响音频播放</p>
      <div class="retry-row">
        <button type="button" on:click={() => void retry()} disabled={retrying}>
          {retrying ? '正在重新排队…' : '重试歌词对齐'}
        </button>
        {#if retryError}<span class="retry-error">{retryError}</span>{/if}
      </div>
    {:else if viewStatus === 'missing'}
      <p class="empty">暂无同步歌词</p>
    {:else}
      <p class="empty">正在载入歌词…</p>
    {/if}
  </div>
</section>

<style>
  .lyrics-panel { min-width: 0; min-height: 0; height: 100%; display: flex; flex-direction: column; color: #b8b8c2; }
  header { display: flex; align-items: center; justify-content: space-between; padding: 0 3px 11px; border-bottom: 1px solid rgba(255,255,255,.075); color: #858590; font-size: 11px; }
  .state { color: #6f6f79; font-size: 9px; }
  .state.ready { color: var(--accent-soft); }
  .coverage { padding: 9px 4px 0; color: #62626c; font-size: 9px; }
  .notice { margin: 10px 3px 0; padding: 8px 10px; border-radius: 7px; color: #b7a36d; background: rgba(196,152,87,.08); font-size: 10px; line-height: 1.6; }
  .notice.error { color: #d99595; background: rgba(200,90,90,.08); }
  .lyrics-viewport { flex: 1; min-height: 160px; overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: #34343d transparent; }
  ol { display: flex; flex-direction: column; gap: 5px; margin: 0; padding: 18px 4px 45%; list-style: none; }
  li { margin: 0; }
  button { width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 10px; border: 0; border-radius: 7px; color: #777781; background: transparent; text-align: left; font-size: 12px; line-height: 1.65; cursor: pointer; transition: color .18s, background .18s; }
  button:hover { color: #c9c9d1; background: rgba(255,255,255,.025); }
  button.active { color: var(--accent); background: rgba(var(--accent-rgb), .055); }
  button.low-confidence:not(.active) { color: #9b8969; }
  small { flex: 0 0 auto; color: #9b795c; font-size: 8px; }
  .empty { margin: 0; min-height: 180px; height: 100%; display: flex; align-items: center; justify-content: center; padding: 24px; color: #55555f; text-align: center; font-size: 11px; line-height: 1.8; }
  .processing { flex-direction: column; gap: 12px; }
  .processing p { margin: 0; }
  .processing .hint { color: #6d6d78; font-size: 10px; }
  .download-bar { width: min(240px, 70%); height: 4px; overflow: hidden; border-radius: 2px; background: #2b2b33; }
  .download-bar span { display: block; height: 100%; border-radius: 2px; background: var(--accent); transition: width .3s ease; }
  .retry-row { display: flex; flex-direction: column; align-items: center; gap: 6px; padding-bottom: 18px; }
  .retry-row button { padding: 5px 12px; border: 1px solid #4a4a55; border-radius: 6px; color: #b8b8c2; font-size: 10px; background: transparent; cursor: pointer; }
  .retry-row button:hover:not(:disabled) { color: var(--accent); border-color: rgba(var(--accent-rgb), .35); }
  .retry-row button:disabled { opacity: .5; cursor: default; }
  .retry-error { color: #bc8188; font-size: 9px; }
  .spinner { width: 20px; height: 20px; border: 2px solid #34343d; border-top-color: var(--accent); border-radius: 50%; animation: spin .9s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { button { transition: none; } .spinner { animation: none; } }
</style>
