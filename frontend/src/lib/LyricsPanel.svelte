<script lang="ts">
  import { tick } from 'svelte';
  import { findLyricLineIndex } from './lrc';
  import { alignmentSetup } from './alignmentSetupStore.ts';
  import { retrySongLyrics, updateLyricTiming } from './playerApi';
  import { reloadLyrics } from './playerStore.ts';
  import type { LyricsLine, LyricsState, LyricsStatus } from './types';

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
  let displayLines: LyricsLine[] = [];
  let sourceLines: LyricsLine[] | null = null;
  let saveError = '';
  let saving = false;
  let saveTimer: ReturnType<typeof setTimeout> | null = null;
  let pendingSaves = new Map<string, { index: number; edge: 'start' | 'end'; seconds: number }>();
  let editing: { index: number; edge: 'start' | 'end' } | null = null;
  let editValue = '';
  let editInput: HTMLInputElement | null = null;
  // 双击时间值进入编辑后，滚轮按 0.3 秒步进调节
  const WHEEL_STEP = 0.3;

  $: details = state?.song_id === songId ? state : null;
  $: lines = details?.lines ?? [];
  // 本地副本用于点击后立即反馈；服务器重新读取后再覆盖
  $: if (lines !== sourceLines) {
    sourceLines = lines;
    displayLines = lines.map((line) => ({ ...line }));
  }
  $: viewStatus = details?.status ?? status;
  $: currentIndex = findLyricLineIndex(displayLines, currentTime);
  $: lowConfidence = new Set(details?.low_confidence_line_indexes ?? []);
  $: scrollKey = `${currentIndex}|${refreshToken}`;
  $: if (viewport && scrollKey) void scrollToLine(currentIndex);
  $: downloadingModel =
    $alignmentSetup?.status === 'running' &&
    ($alignmentSetup.phase === 'downloading_demucs' || $alignmentSetup.phase === 'downloading_whisper');
  $: waitingForModel = downloadingModel && (viewStatus === 'pending' || viewStatus === 'processing');
  $: downloadPercent = $alignmentSetup?.percent ?? null;

  async function scrollToLine(index: number) {
    if (index < 0) return;
    await tick();
    const active = viewport?.querySelector(`[data-line-index="${index}"]`);
    active?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  function formatTime(seconds: number): string {
    const safe = Math.max(0, seconds);
    const minutes = Math.floor(safe / 60);
    const rest = safe - minutes * 60;
    return `${minutes}:${rest.toFixed(1).padStart(4, '0')}`;
  }

  /** 结束时间由下一行开始时间决定，末行没有可调整的结束时间。 */
  function endSeconds(index: number): number | null {
    return index + 1 < displayLines.length ? displayLines[index + 1].start_seconds : null;
  }

  function endLabel(index: number): string {
    const end = endSeconds(index);
    return end === null ? '—' : formatTime(end);
  }

  function roundTiming(seconds: number): number {
    return Math.round(seconds * 100) / 100;
  }

  /** 时间可调范围：开始不能越过相邻行，结束等于下一行开始。 */
  function timingBounds(index: number, edge: 'start' | 'end'): { lower: number; upper: number } | null {
    if (edge === 'start') {
      return {
        lower: index > 0 ? displayLines[index - 1].start_seconds + 0.01 : 0,
        upper: index + 1 < displayLines.length ? displayLines[index + 1].start_seconds - 0.01 : Infinity,
      };
    }
    if (endSeconds(index) === null) return null;
    return {
      lower: displayLines[index].start_seconds + 0.01,
      upper: index + 2 < displayLines.length ? displayLines[index + 2].start_seconds - 0.01 : Infinity,
    };
  }

  function queueTimingSave(index: number, edge: 'start' | 'end', seconds: number): void {
    saveError = '';
    pendingSaves.set(`${index}:${edge}`, { index, edge, seconds });
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      void flushSaves();
    }, 250);
  }

  /** 应用已校验的时间值到界面并排队保存；结束时间写入下一行的开始时间。 */
  function applyTiming(index: number, edge: 'start' | 'end', seconds: number): void {
    const target = roundTiming(seconds);
    displayLines = displayLines.map((line, lineIndex) => {
      if (edge === 'start' && lineIndex === index) return { ...line, start_seconds: target };
      if (edge === 'end' && lineIndex === index + 1) return { ...line, start_seconds: target };
      return line;
    });
    queueTimingSave(index, edge, target);
  }

  function nudge(index: number, edge: 'start' | 'end', direction: number, event: MouseEvent): void {
    if (!songId) return;
    const bounds = timingBounds(index, edge);
    if (!bounds) return;
    const current = edge === 'start' ? displayLines[index].start_seconds : endSeconds(index);
    if (current === null) return;
    const step = event.shiftKey ? 1 : 0.1;
    const target = Math.round(Math.min(bounds.upper, Math.max(bounds.lower, current + direction * step)) * 100) / 100;
    if (Math.abs(target - current) < 0.005) return;
    applyTiming(index, edge, target);
  }

  function parseTimeInput(text: string): number | null {
    const trimmed = text.trim();
    if (!trimmed) return null;
    const match = trimmed.match(/^(\d+):(\d{1,2}(?:\.\d+)?)$/);
    if (match) {
      const seconds = Number(match[1]) * 60 + Number(match[2]);
      return Number.isFinite(seconds) ? seconds : null;
    }
    const raw = Number(trimmed);
    return Number.isFinite(raw) && raw >= 0 ? raw : null;
  }

  async function startEditing(index: number, edge: 'start' | 'end'): Promise<void> {
    if (!songId) return;
    const current = edge === 'start' ? displayLines[index].start_seconds : endSeconds(index);
    if (current === null) return;
    editing = { index, edge };
    editValue = formatTime(current);
    await tick();
    editInput?.focus();
    editInput?.select();
  }

  function cancelEditing(): void {
    editing = null;
    editValue = '';
  }

  /** Enter/失焦提交输入；格式或范围不合法时保留提示并退出编辑。 */
  function commitEditing(): void {
    if (!editing) return;
    const { index, edge } = editing;
    const parsed = parseTimeInput(editValue);
    if (parsed === null) {
      saveError = '时间格式应为 分:秒（如 1:23.4），也可直接输入秒数';
      cancelEditing();
      return;
    }
    const bounds = timingBounds(index, edge);
    if (!bounds || parsed < bounds.lower || parsed > bounds.upper) {
      const label = edge === 'start' ? '开始时间' : '结束时间';
      saveError = `${label}需在 ${formatTime(bounds?.lower ?? 0)} ~ ${bounds?.upper === Infinity ? '—' : formatTime(bounds?.upper ?? 0)} 之间`;
      cancelEditing();
      return;
    }
    cancelEditing();
    applyTiming(index, edge, parsed);
  }

  /** 编辑态滚轮调整：上滚延后、下滚提前，每次 0.3 秒。 */
  function handleWheel(event: WheelEvent): void {
    if (!editing) return;
    event.preventDefault();
    event.stopPropagation();
    const { index, edge } = editing;
    const bounds = timingBounds(index, edge);
    if (!bounds) return;
    const direction = event.deltaY < 0 ? 1 : -1;
    const current = parseTimeInput(editValue)
      ?? (edge === 'start' ? displayLines[index].start_seconds : endSeconds(index))
      ?? 0;
    const target = roundTiming(Math.min(bounds.upper, Math.max(bounds.lower, current + direction * WHEEL_STEP)));
    editValue = formatTime(target);
    applyTiming(index, edge, target);
  }

  function handleEditKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter') {
      event.preventDefault();
      commitEditing();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      cancelEditing();
    }
  }

  function handleValueKeydown(event: KeyboardEvent, index: number, edge: 'start' | 'end'): void {
    if (event.key !== 'Enter') return;
    event.preventDefault();
    void startEditing(index, edge);
  }

  async function flushSaves(): Promise<void> {
    const activeSong = songId;
    if (!activeSong || pendingSaves.size === 0) return;
    const batch = [...pendingSaves.values()];
    pendingSaves.clear();
    saving = true;
    try {
      for (const item of batch) {
        await updateLyricTiming(activeSong, item.index, item.edge, item.seconds);
      }
      if (!pendingSaves.size && songId === activeSong) await reloadLyrics();
    } catch (error) {
      saveError = error instanceof Error ? error.message : '歌词时间保存失败';
      if (!pendingSaves.size && songId === activeSong) await reloadLyrics();
    } finally {
      saving = false;
    }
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
    <div class="header-right">
      {#if saving}<span class="saving">保存中…</span>{/if}
      <span class:ready={viewStatus === 'ready'} class="state">{labels[viewStatus]}</span>
    </div>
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
  {#if saveError}
    <p class="timing-error">{saveError}</p>
  {/if}

  {#if displayLines.length > 0 && viewStatus !== 'instrumental'}
    <p class="timing-hint">双击时间可手动输入；编辑时滚轮每格调节 0.3 秒，悬停也可用 ‹ ›（Shift 一次 1 秒）</p>
  {/if}

  {#if waitingForModel && displayLines.length > 0}
    <div class="download-inline" role="status" aria-live="polite">
      <span>{$alignmentSetup?.message || '正在下载所选歌词识别模型'}，完成后会自动用该模型重新对齐</span>
      {#if downloadPercent !== null}
        <div
          class="download-bar"
          role="progressbar"
          aria-label={$alignmentSetup?.message || '正在下载所选歌词识别模型'}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(downloadPercent)}
        >
          <span style:width={`${Math.min(100, Math.max(0, downloadPercent))}%`}></span>
        </div>
      {/if}
    </div>
  {/if}

  <div class="lyrics-viewport" bind:this={viewport} aria-live="polite">
    {#if !songId}
      <p class="empty">选择歌曲后，歌词会在这里显示</p>
    {:else if lines.length > 0}
      <ol>
        {#each displayLines as line, index (index)}
          <li class:row-active={index === currentIndex}>
            <button
              type="button"
              class="lyric-main"
              data-line-index={index}
              class:active={index === currentIndex}
              class:low-confidence={lowConfidence.has(index)}
              aria-current={index === currentIndex ? 'true' : undefined}
              on:click={() => onSeek?.(line.start_seconds)}
            >
              <span class="lyric-text">{line.text || '♪'}</span>
              {#if lowConfidence.has(index)}<small>低置信</small>{/if}
            </button>
            {#if viewStatus !== 'instrumental'}
              <div class="timing-tools" role="group" aria-label={`调整第 ${index + 1} 行歌词时间`}>
                <div class="timing-row">
                  <span class="timing-label">始</span>
                  <button
                    type="button"
                    aria-label="本行开始时间提前"
                    title="开始时间提前，Shift+点击一次 1 秒"
                    on:click|stopPropagation={(event) => nudge(index, 'start', -1, event)}
                  >‹</button>
                  {#if editing && editing.index === index && editing.edge === 'start'}
                    <input
                      class="timing-input"
                      bind:this={editInput}
                      bind:value={editValue}
                      aria-label="输入本行开始时间"
                      title="输入 分:秒（如 1:23.4），滚轮每格 0.3 秒"
                      on:keydown={handleEditKeydown}
                      on:blur={commitEditing}
                      on:wheel|preventDefault={handleWheel}
                    />
                  {:else}
                    <span
                      class="timing-value"
                      role="button"
                      tabindex="0"
                      title="双击手动输入，滚轮每格 0.3 秒"
                      on:dblclick|stopPropagation={() => void startEditing(index, 'start')}
                      on:keydown={(event) => handleValueKeydown(event, index, 'start')}
                    >{formatTime(line.start_seconds)}</span>
                  {/if}
                  <button
                    type="button"
                    aria-label="本行开始时间延后"
                    title="开始时间延后，Shift+点击一次 1 秒"
                    on:click|stopPropagation={(event) => nudge(index, 'start', 1, event)}
                  >›</button>
                </div>
                <div class="timing-row">
                  <span class="timing-label" title="结束时间等于下一行的开始时间">止</span>
                  <button
                    type="button"
                    aria-label="本行结束时间提前"
                    title="结束时间提前，Shift+点击一次 1 秒"
                    disabled={endSeconds(index) === null}
                    on:click|stopPropagation={(event) => nudge(index, 'end', -1, event)}
                  >‹</button>
                  {#if editing && editing.index === index && editing.edge === 'end'}
                    <input
                      class="timing-input"
                      bind:this={editInput}
                      bind:value={editValue}
                      aria-label="输入本行结束时间"
                      title="输入 分:秒（如 1:23.4），滚轮每格 0.3 秒"
                      on:keydown={handleEditKeydown}
                      on:blur={commitEditing}
                      on:wheel|preventDefault={handleWheel}
                    />
                  {:else if endSeconds(index) !== null}
                    <span
                      class="timing-value"
                      role="button"
                      tabindex="0"
                      title="双击手动输入，滚轮每格 0.3 秒"
                      on:dblclick|stopPropagation={() => void startEditing(index, 'end')}
                      on:keydown={(event) => handleValueKeydown(event, index, 'end')}
                    >{endLabel(index)}</span>
                  {:else}
                    <span class="timing-value" title="本行结束时间">{endLabel(index)}</span>
                  {/if}
                  <button
                    type="button"
                    aria-label="本行结束时间延后"
                    title="结束时间延后，Shift+点击一次 1 秒"
                    disabled={endSeconds(index) === null}
                    on:click|stopPropagation={(event) => nudge(index, 'end', 1, event)}
                  >›</button>
                </div>
              </div>
            {/if}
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
  .header-right { display: flex; align-items: center; gap: 6px; }
  .state { color: #6f6f79; font-size: 9px; }
  .saving { color: #6f6f79; font-size: 9px; }
  .state.ready { color: var(--accent-soft); }
  .coverage { padding: 9px 4px 0; color: #62626c; font-size: 9px; }
  .timing-hint { margin: 8px 3px 0; color: #62626c; font-size: 9px; line-height: 1.6; }
  .notice { margin: 10px 3px 0; padding: 8px 10px; border-radius: 7px; color: #b7a36d; background: rgba(196,152,87,.08); font-size: 10px; line-height: 1.6; }
  .notice.error { color: #d99595; background: rgba(200,90,90,.08); }
  .lyrics-viewport { flex: 1; min-height: 160px; overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: #34343d transparent; }
  ol { display: flex; flex-direction: column; gap: 5px; margin: 0; padding: 18px 4px 45%; list-style: none; }
  li { position: relative; margin: 0; }
  .lyric-main { width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 10px; border: 0; border-radius: 7px; color: #777781; background: transparent; text-align: left; font-size: 12px; line-height: 1.65; cursor: pointer; transition: color .18s, background .18s; }
  .lyric-main:hover { color: #c9c9d1; background: rgba(255,255,255,.025); }
  .lyric-main.active { color: var(--accent); background: rgba(var(--accent-rgb), .055); }
  .lyric-main.low-confidence:not(.active) { color: #9b8969; }
  small { flex: 0 0 auto; color: #9b795c; font-size: 8px; }
  .timing-tools { position: absolute; right: 6px; top: 50%; z-index: 2; display: grid; gap: 2px; padding: 3px 4px; border: 1px solid rgba(255,255,255,.09); border-radius: 6px; background: rgba(20,20,25,.94); box-shadow: 0 4px 14px rgba(0,0,0,.35); opacity: 0; pointer-events: none; transform: translateY(-50%); transition: opacity .14s; }
  li:hover .timing-tools, li:focus-within .timing-tools { opacity: 1; pointer-events: auto; }
  .timing-row { display: flex; align-items: center; gap: 4px; }
  .timing-label { width: 10px; color: #6f6f79; font-size: 9px; }
  .timing-value { min-width: 42px; color: #b8b8c2; font-size: 9px; font-variant-numeric: tabular-nums; text-align: center; cursor: text; }
  .timing-value:hover { color: var(--accent-soft); }
  .timing-input { width: 48px; padding: 0 2px; border: 1px solid rgba(var(--accent-rgb), .5); border-radius: 4px; color: #e6e6ec; background: #15151b; font-size: 9px; font-variant-numeric: tabular-nums; text-align: center; outline: none; }
  .timing-input:focus { border-color: var(--accent); }
  .timing-tools button { width: 16px; height: 16px; padding: 0; border: 0; border-radius: 4px; color: #c9c9d1; background: rgba(255,255,255,.06); font-size: 12px; line-height: 1; cursor: pointer; }
  .timing-tools button:hover:not(:disabled) { color: var(--accent); background: rgba(var(--accent-rgb), .18); }
  .timing-tools button:disabled { opacity: .35; cursor: default; }
  .timing-error { margin: 8px 3px 0; color: #d99595; font-size: 9px; }
  .empty { margin: 0; min-height: 180px; height: 100%; display: flex; align-items: center; justify-content: center; padding: 24px; color: #55555f; text-align: center; font-size: 11px; line-height: 1.8; }
  .processing { flex-direction: column; gap: 12px; }
  .processing p { margin: 0; }
  .processing .hint { color: #6d6d78; font-size: 10px; }
  .download-bar { width: min(240px, 70%); height: 4px; overflow: hidden; border-radius: 2px; background: #2b2b33; }
  .download-bar span { display: block; height: 100%; border-radius: 2px; background: var(--accent); transition: width .3s ease; }
  .download-inline { display: flex; flex-direction: column; gap: 6px; margin: 8px 3px 0; color: #b7a36d; font-size: 10px; line-height: 1.6; }
  .download-inline .download-bar { width: 100%; }
  .retry-row { display: flex; flex-direction: column; align-items: center; gap: 6px; padding-bottom: 18px; }
  .retry-row button { padding: 5px 12px; border: 1px solid #4a4a55; border-radius: 6px; color: #b8b8c2; font-size: 10px; background: transparent; cursor: pointer; }
  .retry-row button:hover:not(:disabled) { color: var(--accent); border-color: rgba(var(--accent-rgb), .35); }
  .retry-row button:disabled { opacity: .5; cursor: default; }
  .retry-error { color: #bc8188; font-size: 9px; }
  .spinner { width: 20px; height: 20px; border: 2px solid #34343d; border-top-color: var(--accent); border-radius: 50%; animation: spin .9s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .lyric-main, .timing-tools { transition: none; } .spinner { animation: none; } }
</style>
