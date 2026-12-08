<script lang="ts">
  import { tick } from 'svelte';
  import { findLyricLineIndex } from './lrc';
  import { alignmentSetup } from './alignmentSetupStore.ts';
  import {
    deleteLyricLine,
    insertLyricLine,
    retrySongLyrics,
    updateLyricText,
    updateLyricTiming,
  } from './playerApi';
  import { reloadLyrics, createLyricTimingSaveQueue } from './playerStore.ts';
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
  let saving = false;
  let saveError = '';
  // 黄色提示可手动关闭；换歌或提示内容变化后重新显示
  let dismissedNoticeKey = '';
  let lastSavedSongId: string | null = null;
  // 按 songId + 行号去重、防抖并串行提交，避免在途请求与 flush 并发写同一行
  const timingSaveQueue = createLyricTimingSaveQueue({
    save: async (item) => {
      lastSavedSongId = item.songId;
      await updateLyricTiming(item.songId, item.index, item.seconds);
    },
    onSettled: async (result) => {
      saving = false;
      if (result.failed.length > 0) {
        saveError = '歌词时间保存失败，未提交的改动已保留，可稍后重试';
      }
      const savedSong = lastSavedSongId;
      lastSavedSongId = null;
      // 无论成功与否都重新读取，保证界面与服务端一致
      if (savedSong && songId === savedSong) await reloadLyrics();
    },
  });
  let editing: number | null = null;
  let editValue = '';
  let editInput: HTMLInputElement | null = null;
  let editingText: number | null = null;
  let textValue = '';
  let textInput: HTMLInputElement | null = null;
  let savingText = false;
  let inserting: number | null = null;
  let insertValue = '';
  let insertInput: HTMLInputElement | null = null;
  let mutating = false;
  // 双击时间值进入编辑后，滚轮按 0.3 秒步进调节
  const WHEEL_STEP = 0.3;
  // 相邻歌词行之间至少保留 0.5 秒，太短实际没法看清/唱
  const MIN_GAP = 0.5;

  $: details = state?.song_id === songId ? state : null;
  $: lines = details?.lines ?? [];
  // 本地副本用于点击后立即反馈；服务器重新读取后再覆盖
  $: if (lines !== sourceLines) {
    sourceLines = lines;
    displayLines = normalizeOrder(lines);
  }
  $: viewStatus = details?.status ?? status;
  $: noticeText =
    viewStatus === 'estimated'
      ? '当前为估算时间，不是真实语音识别对齐。'
      : viewStatus === 'failed'
        ? details?.error || '歌词处理失败，音频仍可正常播放。'
        : details?.error || '';
  $: noticeKey = noticeText ? `${songId ?? ''}:${viewStatus}:${noticeText}` : '';
  $: showNotice = Boolean(noticeText) && noticeKey !== dismissedNoticeKey;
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

  /** 结束时间由下一行开始时间自然决定，不单独编辑。 */
  function roundTiming(seconds: number): number {
    return Math.round(seconds * 100) / 100;
  }

  function snapTime(seconds: number): number {
    return Math.max(0, Math.round(seconds * 10) / 10);
  }

  /** 兜底修正倒序时间，保证界面不会出现“开始晚于结束”。 */
  function normalizeOrder(lines: LyricsLine[]): LyricsLine[] {
    const next = lines.map((line) => ({ ...line }));
    for (let index = 1; index < next.length; index += 1) {
      if (next[index].start_seconds < next[index - 1].start_seconds) {
        next[index].start_seconds = roundTiming(next[index - 1].start_seconds + MIN_GAP);
      }
    }
    return next;
  }

  /** 设置某行开始时间；只向后级联，保证每行至少 MIN_GAP 秒，前面的行不动。 */
  function cascadeStart(lines: LyricsLine[], index: number, value: number): LyricsLine[] {
    const next = lines.map((line) => ({ ...line }));
    next[index].start_seconds = roundTiming(value);
    for (let i = index; i < next.length - 1; i += 1) {
      if (next[i + 1].start_seconds >= next[i].start_seconds + MIN_GAP) break;
      next[i + 1].start_seconds = roundTiming(next[i].start_seconds + MIN_GAP);
    }
    return next;
  }

  /** 应用级联结果；从后往前保存，避免后端逐行校验时先被后面的旧值挡住。 */
  function commitCascade(next: LyricsLine[], fromIndex: number): void {
    const changed: number[] = [];
    next.forEach((line, index) => {
      if (index >= fromIndex && line.start_seconds !== displayLines[index]?.start_seconds) {
        changed.push(index);
      }
    });
    if (!changed.length) return;
    displayLines = next;
    for (let i = changed.length - 1; i >= 0; i -= 1) {
      const index = changed[i];
      queueTimingSave(index, next[index].start_seconds);
    }
  }

  /** 统一入口：打点、手动输入、滚轮、箭头都走这里；只向后级联。 */
  function setStart(index: number, seconds: number): void {
    if (!songId) return;
    const lower = index > 0 ? roundTiming(displayLines[index - 1].start_seconds + MIN_GAP) : 0;
    const target = Math.max(roundTiming(seconds), lower);
    commitCascade(cascadeStart(displayLines, index, target), index);
  }

  /** 点“始”：把当前播放头写为本行开始时间。 */
  function tapStart(index: number): void {
    setStart(index, snapTime(currentTime));
  }

  function queueTimingSave(index: number, seconds: number): void {
    const activeSong = songId;
    if (!activeSong) return;
    saveError = '';
    saving = true;
    timingSaveQueue.queue({ songId: activeSong, index, seconds });
  }

  function nudge(index: number, direction: number, event: MouseEvent): void {
    if (!songId) return;
    const current = displayLines[index].start_seconds;
    const step = event.shiftKey ? 1 : 0.1;
    setStart(index, current + direction * step);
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

  async function startEditing(index: number): Promise<void> {
    if (!songId) return;
    editing = index;
    editValue = formatTime(displayLines[index].start_seconds);
    await tick();
    editInput?.focus();
    editInput?.select();
  }

  function cancelEditing(): void {
    editing = null;
    editValue = '';
  }

  /** Enter/失焦提交输入；越界不报错，自动夹到上一句之后并顺延后续行。 */
  function commitEditing(): void {
    if (editing === null) return;
    const index = editing;
    const parsed = parseTimeInput(editValue);
    if (parsed === null) {
      saveError = '时间格式应为 分:秒（如 1:23.4），也可直接输入秒数';
      cancelEditing();
      return;
    }
    cancelEditing();
    setStart(index, parsed);
  }

  /** 编辑态滚轮调整：上滚延后、下滚提前，每次 0.3 秒。 */
  function handleWheel(event: WheelEvent): void {
    if (editing === null) return;
    event.preventDefault();
    event.stopPropagation();
    const index = editing;
    const lower = index > 0 ? roundTiming(displayLines[index - 1].start_seconds + MIN_GAP) : 0;
    const direction = event.deltaY < 0 ? 1 : -1;
    const current = parseTimeInput(editValue) ?? displayLines[index].start_seconds;
    const target = Math.max(lower, roundTiming(current + direction * WHEEL_STEP));
    editValue = formatTime(target);
    setStart(index, target);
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

  function handleValueKeydown(event: KeyboardEvent, index: number): void {
    if (event.key !== 'Enter') return;
    event.preventDefault();
    void startEditing(index);
  }

  async function flushSaves(): Promise<boolean> {
    if (!songId) return true;
    saving = true;
    // flush 内部会先清除挂起的防抖定时器，并复用正在执行的批次（串行写入）
    const result = await timingSaveQueue.flush();
    // 期间若又产生新改动，取消其定时器并以最终队列状态判断是否安全
    timingSaveQueue.cancelTimer();
    saving = false;
    return result.failed.length === 0 && timingSaveQueue.pendingCount === 0;
  }

  async function startTextEditing(index: number): Promise<void> {
    if (!songId) return;
    editingText = index;
    textValue = displayLines[index].text;
    await tick();
    textInput?.focus();
    textInput?.select();
  }

  function cancelTextEditing(): void {
    editingText = null;
    textValue = '';
  }

  /** 双击歌词进入编辑；Enter/失焦保存，Esc 取消。 */
  async function commitTextEditing(): Promise<void> {
    if (editingText === null) return;
    const index = editingText;
    const original = displayLines[index]?.text ?? '';
    const value = textValue.trim();
    cancelTextEditing();
    if (!songId || value === original) return;
    displayLines = displayLines.map((line, lineIndex) =>
      lineIndex === index ? { ...line, text: value } : line,
    );
    savingText = true;
    saveError = '';
    try {
      await updateLyricText(songId, index, value);
      await reloadLyrics();
    } catch (error) {
      saveError = error instanceof Error ? error.message : '歌词修改保存失败';
      displayLines = displayLines.map((line, lineIndex) =>
        lineIndex === index ? { ...line, text: original } : line,
      );
      await reloadLyrics();
    } finally {
      savingText = false;
    }
  }

  function handleTextKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      void commitTextEditing();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      cancelTextEditing();
    }
  }

  /** 打开行内插入框：afterIndex=-1 表示插到第一句之前。 */
  async function startInsert(afterIndex: number): Promise<void> {
    if (!songId || mutating || inserting !== null) return;
    inserting = afterIndex;
    insertValue = '';
    await tick();
    insertInput?.focus();
  }

  function cancelInsert(): void {
    inserting = null;
    insertValue = '';
  }

  /** 插入/删除只写当前 .lrc，原始歌词数据不变；重新自动对齐会按原始歌词恢复。 */
  async function commitInsert(): Promise<void> {
    if (inserting === null || !songId) return;
    const activeSong = songId;
    const afterIndex = inserting;
    const value = insertValue.trim();
    cancelInsert();
    if (!value) return;
    mutating = true;
    saveError = '';
    try {
      // 结构变化前先提交所有挂起的按索引写入，否则插入后行号位移会把旧值写到新行
      if (!(await flushSaves()) || timingSaveQueue.pendingCount > 0) {
        if (!saveError) saveError = '歌词时间保存失败，请稍后重试';
        return;
      }
      // flush 期间可能已切歌，旧行号不能作用到新歌曲
      if (songId !== activeSong) return;
      await insertLyricLine(activeSong, afterIndex, value);
      await reloadLyrics();
    } catch (error) {
      saveError = error instanceof Error ? error.message : '歌词行插入失败';
      await reloadLyrics();
    } finally {
      mutating = false;
    }
  }

  function handleInsertKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      void commitInsert();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      cancelInsert();
    }
  }

  async function removeLine(index: number): Promise<void> {
    if (!songId || mutating || inserting !== null) return;
    const activeSong = songId;
    const text = displayLines[index]?.text || '';
    const label = text ? `《${text}》` : `第 ${index + 1} 行`;
    if (
      !confirm(`确定删除${label}？\n删除只影响当前歌词显示，原始歌词不变；之后重新自动对齐会按原始歌词恢复。`)
    )
      return;
    mutating = true;
    saveError = '';
    try {
      // 先提交挂起的时间修改，避免删除/插入导致行号位移后写到相邻行
      if (!(await flushSaves()) || timingSaveQueue.pendingCount > 0) {
        if (!saveError) saveError = '歌词时间保存失败，请稍后重试';
        return;
      }
      // flush 期间可能已切歌，旧行号不能作用到新歌曲
      if (songId !== activeSong) return;
      await deleteLyricLine(activeSong, index);
      await reloadLyrics();
    } catch (error) {
      saveError = error instanceof Error ? error.message : '歌词行删除失败';
      await reloadLyrics();
    } finally {
      mutating = false;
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
      {#if saving || savingText || mutating}<span class="saving">保存中…</span>{/if}
      {#if songId && viewStatus !== 'instrumental'}
        <button
          type="button"
          class="insert-top"
          title="在歌词开头插入一句"
          on:click={() => void startInsert(-1)}
          disabled={mutating || inserting !== null}
        >＋句</button>
      {/if}
      <span class:ready={viewStatus === 'ready'} class="state">{labels[viewStatus]}</span>
    </div>
  </header>

  {#if details?.stats && Number.isFinite(details.stats.coverage)}
    <div class="coverage">
      对齐覆盖率 {(details.stats.coverage * 100).toFixed(1)}%
      {#if details.backend?.device}· {details.backend.device}/{details.backend.compute_type || 'int8'}{/if}
    </div>
  {/if}

  {#if showNotice}
    <div class="notice-wrap">
      <p class:error={viewStatus === 'failed'} class="notice">{noticeText}</p>
      <button
        type="button"
        class="dismiss"
        aria-label="关闭提示"
        title="关闭提示"
        on:click={() => (dismissedNoticeKey = noticeKey)}
      >×</button>
    </div>
  {/if}
  {#if saveError}
    <div class="timing-error-wrap">
      <p class="timing-error">{saveError}</p>
      <button
        type="button"
        class="dismiss"
        aria-label="关闭提示"
        title="关闭提示"
        on:click={() => (saveError = '')}
      >×</button>
    </div>
  {/if}

  {#if (displayLines.length > 0 || inserting !== null) && viewStatus !== 'instrumental'}
    <p class="timing-hint">点“始”或手动输入时间，都会把后面的歌词依次往后推，每句至少保留 0.5 秒；双击歌词改文字；行尾“插”在此句后插入、“删”删除本句；手动增删只改当前歌词，原始歌词不变</p>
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
    {:else if lines.length > 0 || inserting !== null}
      <ol>
        {#if inserting === -1}
          <li class="insert-row">
            <input
              class="insert-input"
              bind:this={insertInput}
              bind:value={insertValue}
              maxlength="1000"
              placeholder="输入新歌词，Enter 保存，Esc 取消"
              aria-label="在歌词开头插入一句"
              on:keydown={handleInsertKeydown}
              on:blur={() => void commitInsert()}
            />
          </li>
        {/if}
        {#each displayLines as line, index (index)}
          <li class:row-active={index === currentIndex}>
            {#if editingText === index}
              <div
                class="lyric-main editing"
                class:active={index === currentIndex}
                data-line-index={index}
              >
                <input
                  class="lyric-input"
                  bind:this={textInput}
                  bind:value={textValue}
                  maxlength="1000"
                  aria-label={`修改第 ${index + 1} 行歌词`}
                  title="Enter 保存，Esc 取消"
                  on:keydown={handleTextKeydown}
                  on:blur={() => void commitTextEditing()}
                />
                {#if lowConfidence.has(index)}<small>低置信</small>{/if}
              </div>
            {:else}
              <button
                type="button"
                class="lyric-main"
                data-line-index={index}
                class:active={index === currentIndex}
                class:low-confidence={lowConfidence.has(index)}
                aria-current={index === currentIndex ? 'true' : undefined}
                title="双击修改歌词"
                on:click={() => onSeek?.(line.start_seconds)}
                on:dblclick|stopPropagation={() => void startTextEditing(index)}
              >
                <span class="lyric-text">{line.text || '♪'}</span>
                {#if lowConfidence.has(index)}<small>低置信</small>{/if}
              </button>
            {/if}
            {#if viewStatus !== 'instrumental'}
              <div class="timing-tools" role="group" aria-label={`调整第 ${index + 1} 行歌词开始时间`}>
                <div class="timing-row">
                  <button
                    type="button"
                    class="timing-label timing-label-button"
                    title="点击：用当前播放头作为本行开始时间"
                    on:click|stopPropagation={() => tapStart(index)}
                  >始</button>
                  <button
                    type="button"
                    aria-label="本行开始时间提前"
                    title="开始时间提前，Shift+点击一次 1 秒"
                    on:click|stopPropagation={(event) => nudge(index, -1, event)}
                  >‹</button>
                  {#if editing === index}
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
                      on:dblclick|stopPropagation={() => void startEditing(index)}
                      on:keydown={(event) => handleValueKeydown(event, index)}
                    >{formatTime(line.start_seconds)}</span>
                  {/if}
                  <button
                    type="button"
                    aria-label="本行开始时间延后"
                    title="开始时间延后，Shift+点击一次 1 秒"
                    on:click|stopPropagation={(event) => nudge(index, 1, event)}
                  >›</button>
                </div>
                <div class="row-actions">
                  <button
                    type="button"
                    class="row-action insert"
                    title="在此句后插入一句"
                    on:click|stopPropagation={() => void startInsert(index)}
                    disabled={mutating || inserting !== null}
                  >插</button>
                  <button
                    type="button"
                    class="row-action delete"
                    title="删除本句（仅改当前歌词，原始歌词不变）"
                    on:click|stopPropagation={() => void removeLine(index)}
                    disabled={mutating || inserting !== null}
                  >删</button>
                </div>
              </div>
            {/if}
          </li>
          {#if inserting === index}
            <li class="insert-row">
              <input
                class="insert-input"
                bind:this={insertInput}
                bind:value={insertValue}
                maxlength="1000"
                placeholder="输入新歌词，Enter 保存，Esc 取消"
                aria-label={`在第 ${index + 1} 行后插入一句`}
                on:keydown={handleInsertKeydown}
                on:blur={() => void commitInsert()}
              />
            </li>
          {/if}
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
  .notice-wrap { display: flex; align-items: flex-start; gap: 4px; margin: 10px 3px 0; }
  .notice { flex: 1; margin: 0; padding: 8px 10px; border-radius: 7px; color: #b7a36d; background: rgba(196,152,87,.08); font-size: 10px; line-height: 1.6; }
  .notice.error { color: #d99595; background: rgba(200,90,90,.08); }
  .dismiss { flex: 0 0 auto; width: 16px; height: 16px; margin-top: 4px; padding: 0; border: 0; border-radius: 4px; color: #858590; background: transparent; font-size: 13px; line-height: 1; cursor: pointer; }
  .dismiss:hover { color: #d6d6de; background: rgba(255,255,255,.06); }
  .lyrics-viewport { flex: 1; min-height: 160px; overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: #34343d transparent; }
  ol { display: flex; flex-direction: column; gap: 5px; margin: 0; padding: 18px 4px 45%; list-style: none; }
  li { position: relative; margin: 0; }
  .lyric-main { width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 10px; border: 0; border-radius: 7px; color: #777781; background: transparent; text-align: left; font-size: 12px; line-height: 1.65; cursor: pointer; transition: color .18s, background .18s; }
  .lyric-main:hover { color: #c9c9d1; background: rgba(255,255,255,.025); }
  .lyric-main.active { color: var(--accent); background: rgba(var(--accent-rgb), .055); }
  .lyric-main.low-confidence:not(.active) { color: #9b8969; }
  .lyric-main.editing { cursor: default; background: rgba(255,255,255,.04); }
  .lyric-input { width: 100%; min-width: 0; padding: 0; border: 0; border-bottom: 1px solid rgba(var(--accent-rgb), .55); color: #e6e6ec; background: transparent; font: inherit; line-height: inherit; outline: none; }
  .lyric-input:focus { border-bottom-color: var(--accent); }
  small { flex: 0 0 auto; color: #9b795c; font-size: 8px; }
  .timing-tools { position: absolute; right: 6px; top: 50%; z-index: 2; display: grid; gap: 2px; padding: 3px 4px; border: 1px solid rgba(255,255,255,.09); border-radius: 6px; background: rgba(20,20,25,.94); box-shadow: 0 4px 14px rgba(0,0,0,.35); opacity: 0; pointer-events: none; transform: translateY(-50%); transition: opacity .14s; }
  li:hover .timing-tools, li:focus-within .timing-tools { opacity: 1; pointer-events: auto; }
  .timing-row { display: flex; align-items: center; gap: 4px; }
  .timing-label { width: 10px; color: #6f6f79; font-size: 9px; }
  .timing-label-button { padding: 0; border: 0; background: transparent; font-family: inherit; line-height: 1; text-align: left; cursor: pointer; }
  .timing-label-button:hover:not(:disabled) { color: var(--accent-soft); }
  .timing-label-button:disabled { cursor: default; opacity: .45; }
  .timing-value { min-width: 42px; color: #b8b8c2; font-size: 9px; font-variant-numeric: tabular-nums; text-align: center; cursor: text; }
  .timing-value:hover { color: var(--accent-soft); }
  .timing-input { width: 48px; padding: 0 2px; border: 1px solid rgba(var(--accent-rgb), .5); border-radius: 4px; color: #e6e6ec; background: #15151b; font-size: 9px; font-variant-numeric: tabular-nums; text-align: center; outline: none; }
  .timing-input:focus { border-color: var(--accent); }
  .timing-tools button { width: 16px; height: 16px; padding: 0; border: 0; border-radius: 4px; color: #c9c9d1; background: rgba(255,255,255,.06); font-size: 12px; line-height: 1; cursor: pointer; }
  .timing-tools button:hover:not(:disabled) { color: var(--accent); background: rgba(var(--accent-rgb), .18); }
  .timing-tools button:disabled { opacity: .35; cursor: default; }
  .insert-top { margin-right: 4px; padding: 1px 6px; border: 1px solid rgba(255,255,255,.12); border-radius: 5px; color: #9a9aa5; background: transparent; font-size: 9px; line-height: 1.4; cursor: pointer; }
  .insert-top:hover:not(:disabled) { color: var(--accent-soft); border-color: rgba(var(--accent-rgb), .4); }
  .insert-top:disabled { opacity: .4; cursor: default; }
  .row-actions { display: flex; justify-content: flex-end; gap: 3px; }
  .row-action { width: 16px; height: 15px; padding: 0; border: 0; border-radius: 3px; color: #c9c9d1; background: rgba(255,255,255,.05); font-size: 9px; line-height: 1; cursor: pointer; }
  .row-action:hover:not(:disabled) { color: var(--accent); background: rgba(var(--accent-rgb), .18); }
  .row-action.delete:hover:not(:disabled) { color: #e0a0a0; background: rgba(200,90,90,.18); }
  .row-action:disabled { opacity: .35; cursor: default; }
  .insert-row { display: flex; }
  .insert-input { width: 100%; padding: 7px 10px; border: 1px dashed rgba(var(--accent-rgb), .45); border-radius: 7px; color: #e6e6ec; background: rgba(255,255,255,.03); font: inherit; font-size: 12px; outline: none; }
  .insert-input:focus { border-style: solid; border-color: var(--accent); }
  .timing-error-wrap { display: flex; align-items: flex-start; gap: 4px; margin: 8px 3px 0; }
  .timing-error { flex: 1; margin: 0; color: #d99595; font-size: 9px; }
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
