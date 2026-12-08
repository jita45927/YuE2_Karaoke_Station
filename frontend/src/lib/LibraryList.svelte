<script lang="ts">
  import { onMount } from 'svelte';
  import { isPlayableSong } from './playbackModes.ts';
  import {
    deleteSong,
    exportSongs,
    importSong,
    openSongsFolder,
    purgeFailedJobs,
    regenerateSong,
    retryDownload,
    retrySongLyrics,
  } from './playerApi.ts';
  import {
    currentSong,
    libraryError,
    libraryLoading,
    playback,
    refreshLibrary,
    songs,
    toggleSongById,
  } from './playerStore.ts';
  import type { Song } from './types.ts';

  export let onQuote: (text: string) => void = () => {};

  let audioInput: HTMLInputElement;
  let lrcInput: HTMLInputElement;
  let failedCount = 0;
  let actionBusy = false;
  let actionMessage: string | null = null;
  let menu: { x: number; y: number; song: Song } | null = null;

  $: failedCount = $songs.filter((s) => s.status === 'failed').length;

  function statusLabel(song: Song, current: boolean, playing: boolean): string {
    if (song.status === 'generating') {
      const percent = typeof song.progress === 'number' ? ` ${Math.round(song.progress)}%` : '';
      return `生成中${percent}`;
    }
    if (song.status === 'unknown') return '提交待核对';
    if (song.status === 'failed') return song.can_retry_download ? '下载失败' : '生成失败';
    // 歌词排队/对齐优先于播放状态，重新计算后能立即看到进度反馈
    if (song.lyrics_status === 'processing') return '歌词处理中';
    if (song.lyrics_status === 'pending') return '歌词排队中';
    if (current) return playing ? '播放中' : '已暂停';
    if (song.lyrics_status === 'failed') return '歌词不可用';
    return '';
  }

  // 生成中与歌词排队/处理中需要呼吸提示；播放/暂停等静态状态不闪烁
  function statusPulsing(song: Song): boolean {
    if (song.status === 'generating') return true;
    return song.lyrics_status === 'pending' || song.lyrics_status === 'processing';
  }

  function notify(message: string): void {
    actionMessage = message;
    setTimeout(() => (actionMessage = null), 2500);
  }

  function openMenu(event: MouseEvent, song: Song): void {
    event.preventDefault();
    const width = 160;
    const height = 170;
    const x = Math.max(8, Math.min(event.clientX, window.innerWidth - width - 8));
    const y = Math.max(8, Math.min(event.clientY, window.innerHeight - height - 8));
    menu = { x, y, song };
  }

  function closeMenu(): void {
    menu = null;
  }

  onMount(() => {
    function handlePointer(event: MouseEvent): void {
      if (!menu) return;
      if ((event.target as HTMLElement | null)?.closest('.song-context-menu')) return;
      menu = null;
    }
    function handleKey(event: KeyboardEvent): void {
      if (event.key === 'Escape') menu = null;
    }
    window.addEventListener('pointerdown', handlePointer, true);
    window.addEventListener('keydown', handleKey);
    window.addEventListener('resize', closeMenu);
    window.addEventListener('scroll', closeMenu, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointer, true);
      window.removeEventListener('keydown', handleKey);
      window.removeEventListener('resize', closeMenu);
      window.removeEventListener('scroll', closeMenu, true);
    };
  });

  function quoteSong(song: Song): void {
    closeMenu();
    onQuote(`《${song.title}》（歌曲 ID：${song.id}）`);
  }

  async function handleRegenerate(song: Song): Promise<void> {
    closeMenu();
    if (!confirm(`用相同参数、换新种子重新生成《${song.title}》？新版本会自动在歌名后加编号，旧版本保留。这会向当前选择的生成引擎提交一次新任务，云端模式可能产生费用。`)) return;
    actionBusy = true;
    try {
      const job = await regenerateSong(song.id);
      await refreshLibrary();
      notify(`已重新提交《${job.request.title}》，旧版本保留，新版本生成中`);
    } catch (err) {
      notify(err instanceof Error ? err.message : '重新生成失败');
    } finally {
      actionBusy = false;
    }
  }

  async function handleRetryDownload(song: Song): Promise<void> {
    closeMenu();
    actionBusy = true;
    try {
      await retryDownload(song.id);
      await refreshLibrary();
      notify(`正在重新下载《${song.title}》的音频`);
    } catch (err) {
      notify(err instanceof Error ? err.message : '重试下载失败');
    } finally {
      actionBusy = false;
    }
  }

  async function handleRetryLyrics(song: Song): Promise<void> {
    closeMenu();
    actionBusy = true;
    try {
      await retrySongLyrics(song.id);
      await refreshLibrary();
      notify(`已重新排队对齐《${song.title}》的歌词`);
    } catch (err) {
      notify(err instanceof Error ? err.message : '歌词重新对齐失败');
    } finally {
      actionBusy = false;
    }
  }

  async function handleDelete(songId: string, title: string): Promise<void> {
    closeMenu();
    if (!confirm(`确定删除《${title}》？此操作无法撤销。`)) return;
    actionBusy = true;
    try {
      await deleteSong(songId);
      await refreshLibrary();
    } catch (err) {
      actionMessage = err instanceof Error ? err.message : '删除失败';
      setTimeout(() => (actionMessage = null), 2500);
    } finally {
      actionBusy = false;
    }
  }

  async function handlePurgeFailed(): Promise<void> {
    if (failedCount === 0) return;
    if (!confirm(`清理 ${failedCount} 首生成失败的歌曲？此操作无法撤销。`)) return;
    actionBusy = true;
    try {
      const result = await purgeFailedJobs();
      await refreshLibrary();
      actionMessage = `已清理 ${result.removed_jobs} 条失败记录`;
      setTimeout(() => (actionMessage = null), 2500);
    } catch (err) {
      actionMessage = err instanceof Error ? err.message : '清理失败';
      setTimeout(() => (actionMessage = null), 2500);
    } finally {
      actionBusy = false;
    }
  }

  async function handleImport(): Promise<void> {
    const audioFile = audioInput?.files?.[0];
    if (!audioFile) return;
    const lrcFile = lrcInput?.files?.[0] ?? null;
    actionBusy = true;
    actionMessage = `导入中：${audioFile.name}`;
    try {
      await importSong(audioFile.name.replace(/\.[^.]+$/, ''), audioFile, lrcFile);
      audioInput.value = '';
      if (lrcInput) lrcInput.value = '';
      await refreshLibrary();
      actionMessage = `导入成功：${audioFile.name}`;
    } catch (err) {
      // 失败时也要清空文件输入，否则无法重新选择同一个文件重试
      audioInput.value = '';
      if (lrcInput) lrcInput.value = '';
      actionMessage = err instanceof Error ? err.message : '导入失败';
    } finally {
      actionBusy = false;
      setTimeout(() => (actionMessage = null), 2500);
    }
  }
</script>

<section class="library" aria-label="歌曲列表">
  <div class="section-label">
    <span>歌曲</span>
    <span class="status-heading">
      <button
        type="button"
        class="export-btn"
        disabled={actionBusy}
        title="导出所有歌曲（弹出文件夹选择对话框）"
        on:click={async () => {
          actionBusy = true;
          actionMessage = '请在弹出的对话框中选择目标文件夹...';
          try {
            const result = await exportSongs();
            if (result.cancelled) {
              actionMessage = '已取消导出';
              setTimeout(() => (actionMessage = null), 2500);
              return;
            }
            const mb = (result.total_bytes / 1048576).toFixed(1);
            actionMessage = result.errors.length
              ? `✅ 导出 ${result.exported} 首 (${mb}MB)，${result.errors.length} 首失败`
              : `✅ 已导出 ${result.exported} 首歌曲（${mb}MB）`;
            setTimeout(() => (actionMessage = null), 4000);
          } catch (err) {
            actionMessage = err instanceof Error ? err.message : '导出失败';
            setTimeout(() => (actionMessage = null), 3000);
          } finally {
            actionBusy = false;
          }
        }}
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 3v12m0 0 4-4m-4 4-4-4M5 21h14" /></svg>
        <span>导出</span>
      </button>
      <button
        type="button"
        class="folder-btn"
        disabled={actionBusy}
        title="打开音乐文件夹"
        on:click={async () => {
          try { await openSongsFolder(); } catch (err) {
            actionMessage = err instanceof Error ? err.message : '无法打开文件夹';
            setTimeout(() => (actionMessage = null), 2500);
          }
        }}
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z" /></svg>
        <span>打开文件夹</span>
      </button>
      <button
        type="button"
        class="import-btn"
        disabled={actionBusy}
        title="导入 MP3 歌曲（可选 LRC 歌词）"
        on:click={() => audioInput?.click()}
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
        <span>导入</span>
      </button>
      {#if failedCount > 0}
        <button
          type="button"
          class="purge-btn"
          disabled={actionBusy}
          title="清理所有生成失败的歌曲"
          on:click={handlePurgeFailed}
        >清理失败({failedCount})</button>
      {/if}
      <button
        type="button"
        class:refreshing={$libraryLoading}
        aria-label="刷新曲库"
        title="刷新曲库"
        on:click={() => void refreshLibrary()}
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M20 6v5h-5M4 18v-5h5" />
          <path d="M6.1 8a7 7 0 0 1 11.8-2L20 8M4 16l2.1 2a7 7 0 0 0 11.8-2" />
        </svg>
      </button>
    </span>
  </div>

  {#if actionMessage}
    <div class="library-notice" role="status">{actionMessage}</div>
  {/if}

  {#if $libraryError && $songs.length > 0}
    <div class="library-warning" role="status">
      <span>{$libraryError}</span>
      <button type="button" on:click={() => void refreshLibrary()}>重试</button>
    </div>
  {/if}

  {#if $songs.length > 0}
    <div class="song-list" aria-busy={$libraryLoading}>
      {#each $songs as song (song.id)}
        {@const current = $currentSong?.id === song.id}
        <div class="song-row" class:current role="row">
          <button
            type="button"
            class="song-main"
            disabled={!isPlayableSong(song)}
            aria-current={current ? 'true' : undefined}
            title={song.error || song.title}
            on:click={() => void toggleSongById(song.id)}
            on:contextmenu={(event) => openMenu(event, song)}
          >
            <span class="song-main-text">
              <span class="song-title">{song.title}</span>
              {#if song.status === 'generating' && typeof song.progress === 'number'}
                <span class="song-progress" aria-hidden="true">
                  <span style={`width:${Math.max(2, Math.min(100, song.progress))}%`}></span>
                </span>
              {/if}
            </span>
            <span
              class="song-status"
              class:failed={song.status === 'failed'}
              class:unknown={song.status === 'unknown'}
              class:active={current && $playback.playing}
              class:pulsing={statusPulsing(song)}
              title={song.status === 'generating'
                ? (song.status_message ?? '本地生成中')
                : song.status === 'unknown'
                  ? (song.error ?? '提交结果未知，请核对任务状态')
                  : undefined}
            >{statusLabel(song, current, $playback.playing)}</span>
          </button>
          {#if song.can_retry_download}
            <button
              type="button"
              class="song-retry-download"
              title="已生成，仅重新取回音频，不会重新生成"
              on:click={(e) => { e.stopPropagation(); void handleRetryDownload(song); }}
            >重试下载</button>
          {/if}
          <button
            type="button"
            class="song-delete"
            aria-label={`删除《${song.title}》`}
            title="删除"
            on:click={(e) => { e.stopPropagation(); void handleDelete(song.id, song.title); }}
          >
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14M10 11v6M14 11v6" />
            </svg>
          </button>
        </div>
      {/each}
    </div>
  {:else if $libraryLoading}
    <div class="empty-library" aria-live="polite">
      <div class="loading-ring" aria-hidden="true"></div>
      <h3>正在读取本地曲库</h3>
      <p>歌曲与生成状态即将显示</p>
    </div>
  {:else if $libraryError}
    <div class="empty-library" aria-live="polite">
      <div class="empty-icon" aria-hidden="true">!</div>
      <h3>暂时无法读取曲库</h3>
      <p>{$libraryError}</p>
      <button type="button" class="retry-button" on:click={() => void refreshLibrary()}>重新连接</button>
    </div>
  {:else}
    <div class="empty-library">
      <div class="vinyl" aria-hidden="true"><div></div></div>
      <h3>你的第一首歌，值得期待</h3>
      <p>完成创作后，歌曲会自动收藏到这里</p>
      <button type="button" class="import-hint" on:click={() => audioInput?.click()}>导入外部歌曲</button>
    </div>
  {/if}

  {#if menu}
    {@const selected = menu}
    <div
      class="song-context-menu"
      role="menu"
      aria-label={`《${selected.song.title}》操作`}
      style="left: {selected.x}px; top: {selected.y}px;"
    >
      <button type="button" role="menuitem" on:click={() => quoteSong(selected.song)}>引用</button>
      {#if selected.song.can_retry_download}
        <button
          type="button"
          role="menuitem"
          on:click={() => void handleRetryDownload(selected.song)}
        >重试下载</button>
      {/if}
      <button
        type="button"
        role="menuitem"
        on:click={() => void handleRegenerate(selected.song)}
      >重新生成</button>
      <button
        type="button"
        role="menuitem"
        on:click={() => void handleRetryLyrics(selected.song)}
      >重新计算歌词</button>
      <button
        type="button"
        role="menuitem"
        class="danger"
        on:click={() => void handleDelete(selected.song.id, selected.song.title)}
      >删除</button>
    </div>
  {/if}

  <input
    bind:this={audioInput}
    type="file"
    accept="audio/mpeg,audio/mp3,.mp3"
    hidden
    on:change={handleImport}
  />
  <input
    bind:this={lrcInput}
    type="file"
    accept=".lrc,text/plain"
    hidden
  />
</section>

<style>
  .library {
    overflow: hidden;
  }

  .status-heading {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }

  .status-heading button {
    display: grid;
    place-items: center;
    padding: 0;
    border: 0;
    border-radius: 5px;
    color: #686872;
    background: transparent;
    cursor: pointer;
    transition: color 150ms ease, background 150ms ease;
  }

  .status-heading button:hover:not(:disabled) {
    color: var(--accent);
    background: rgba(255, 255, 255, 0.05);
  }

  .status-heading button:disabled {
    opacity: 0.5;
    cursor: wait;
  }

  .export-btn {
    display: inline-flex !important;
    align-items: center;
    gap: 3px;
    height: 22px;
    padding: 0 7px !important;
    border: 1px solid #3a3a42 !important;
    border-radius: 6px;
    color: #a0a0a9 !important;
    font-size: 10px;
    letter-spacing: 0;
    background: #1e1e24 !important;
  }

  .export-btn svg {
    width: 11px;
    height: 11px;
  }

  .export-btn:hover:not(:disabled) {
    color: var(--accent) !important;
    border-color: var(--accent) !important;
    background: rgba(var(--accent-rgb), 0.06) !important;
  }

  .folder-btn {
    display: inline-flex !important;
    align-items: center;
    gap: 3px;
    height: 22px;
    padding: 0 7px !important;
    border: 1px solid #3a3a42 !important;
    border-radius: 6px;
    color: #a0a0a9 !important;
    font-size: 10px;
    letter-spacing: 0;
    background: #1e1e24 !important;
  }

  .folder-btn svg {
    width: 11px;
    height: 11px;
  }

  .folder-btn:hover:not(:disabled) {
    color: var(--accent) !important;
    border-color: var(--accent) !important;
    background: rgba(var(--accent-rgb), 0.06) !important;
  }

  .import-btn {
    display: inline-flex !important;
    align-items: center;
    gap: 3px;
    height: 22px;
    padding: 0 7px !important;
    border: 1px solid #3a3a42 !important;
    border-radius: 6px;
    color: #a0a0a9 !important;
    font-size: 10px;
    letter-spacing: 0;
    background: #1e1e24 !important;
  }

  .import-btn svg {
    width: 11px;
    height: 11px;
  }

  .purge-btn {
    display: inline-flex !important;
    align-items: center;
    justify-content: center;
    height: 22px;
    padding: 0 8px !important;
    border: 1px solid #5a3a3a !important;
    border-radius: 6px;
    color: #c48a8f !important;
    font-size: 10px;
    letter-spacing: 0;
    background: rgba(180, 90, 90, 0.12) !important;
  }

  .purge-btn:hover:not(:disabled) {
    color: #e89a9f !important;
    background: rgba(200, 100, 100, 0.18) !important;
  }

  .status-heading > button:last-child {
    width: 20px;
    height: 20px;
    margin: -5px -4px -5px 0;
  }

  .status-heading > button:last-child svg {
    width: 13px;
    height: 13px;
  }

  .refreshing svg {
    animation: spin 0.9s linear infinite;
  }

  .library-notice {
    margin: 7px 2px 0;
    padding: 6px 10px;
    border-radius: 6px;
    color: var(--accent-soft);
    font-size: 10px;
    background: rgba(var(--accent-rgb), 0.1);
  }

  .song-list {
    flex: 1;
    min-height: 0;
    overflow-x: hidden;
    overflow-y: auto;
    padding: 7px 2px 7px 0;
    scrollbar-width: thin;
    scrollbar-color: #34343d transparent;
  }

  .song-context-menu {
    position: fixed;
    z-index: 60;
    display: flex;
    flex-direction: column;
    min-width: 150px;
    padding: 4px;
    border: 1px solid #34343d;
    border-radius: 8px;
    background: #1c1c22;
    box-shadow: 0 12px 28px rgba(0, 0, 0, 0.45);
  }

  .song-context-menu button {
    padding: 7px 10px;
    border: 0;
    border-radius: 5px;
    color: #b7b7bf;
    font-size: 11px;
    text-align: left;
    background: transparent;
    cursor: pointer;
    transition: color 150ms ease, background 150ms ease;
  }

  .song-context-menu button:hover {
    color: var(--accent);
    background: rgba(255, 255, 255, 0.05);
  }

  .song-context-menu button.danger {
    color: #c48a8f;
  }

  .song-context-menu button.danger:hover {
    color: #e89a9f;
    background: rgba(200, 80, 80, 0.12);
  }

  .song-row {
    position: relative;
    display: flex;
    align-items: stretch;
    width: 100%;
    border-radius: 8px;
    transition: background 150ms ease;
  }

  .song-row::before {
    content: '';
    position: absolute;
    top: 10px;
    bottom: 10px;
    left: 0;
    width: 2px;
    border-radius: 2px;
    background: transparent;
  }

  .song-row:hover {
    background: rgba(255, 255, 255, 0.035);
  }

  .song-row.current {
    background: rgba(var(--accent-rgb), 0.065);
  }

  .song-row.current::before {
    background: var(--accent);
  }

  .song-main {
    flex: 1;
    min-width: 0;
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 10px;
    min-height: 42px;
    padding: 10px 10px 10px 12px;
    border: 0;
    color: #aaaab3;
    text-align: left;
    background: transparent;
    cursor: pointer;
    transition: color 150ms ease;
  }

  .song-row:hover .song-delete {
    opacity: 1;
    pointer-events: auto;
  }

  .song-row:hover .song-delete:focus-visible {
    opacity: 1;
  }

  .song-delete {
    display: grid;
    place-items: center;
    width: 28px;
    height: 28px;
    margin: auto 4px auto 0;
    border: 0;
    border-radius: 6px;
    color: #5e5e68;
    background: transparent;
    cursor: pointer;
    opacity: 0;
    pointer-events: none;
    transition: opacity 150ms ease, color 150ms ease, background 150ms ease;
  }

  .song-delete svg {
    width: 13px;
    height: 13px;
  }

  .song-delete:hover {
    color: #e08085;
    background: rgba(200, 80, 80, 0.12);
  }

  .song-retry-download {
    flex-shrink: 0;
    padding: 2px 6px;
    border: 1px solid rgba(201, 161, 95, 0.4);
    border-radius: 5px;
    background: rgba(201, 161, 95, 0.08);
    color: #c9a15f;
    font-size: 9px;
    cursor: pointer;
  }

  .song-retry-download:hover {
    background: rgba(201, 161, 95, 0.18);
  }

  .song-main:disabled {
    color: #5e5e68;
    cursor: default;
  }

  .song-main-text {
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .song-title {
    min-width: 0;
    overflow: hidden;
    font-size: 12px;
    font-weight: 500;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .song-progress {
    display: block;
    width: 100%;
    height: 2px;
    overflow: hidden;
    border-radius: 2px;
    background: rgba(255, 255, 255, 0.08);
  }

  .song-progress > span {
    display: block;
    height: 100%;
    border-radius: inherit;
    background: var(--accent);
    transition: width 300ms ease;
  }

  .song-status {
    color: #666670;
    font-size: 9px;
    white-space: nowrap;
  }

  .song-status.active {
    color: var(--accent);
  }

  .song-status.failed {
    color: #ad7379;
  }

  .song-status.unknown {
    color: #c9a15f;
    cursor: help;
  }

  /* 生成中 / 歌词处理中：灰 ⇄ 黄呼吸，兼顾可感知性与视觉克制 */
  .song-status.pulsing {
    animation: status-breath 1.8s ease-in-out infinite;
  }

  @keyframes status-breath {
    0%, 100% { color: #666670; opacity: 0.75; }
    50% { color: var(--accent); opacity: 1; text-shadow: 0 0 6px rgba(var(--accent-rgb), 0.35); }
  }

  @media (prefers-reduced-motion: reduce) {
    .song-status.pulsing { animation: none; color: var(--accent-soft); opacity: 1; }
  }

  .library-warning {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: 7px;
    padding: 7px 9px;
    border-radius: 7px;
    color: #b58b78;
    font-size: 9px;
    background: rgba(181, 139, 120, 0.07);
  }

  .library-warning button,
  .retry-button,
  .import-hint {
    padding: 5px 9px;
    border: 1px solid #414149;
    border-radius: 6px;
    color: #b7b7bf;
    background: #222228;
    cursor: pointer;
  }

  .import-hint {
    margin-top: 10px;
    font-size: 11px;
  }

  .empty-library .empty-icon,
  .loading-ring {
    width: 42px;
    height: 42px;
    margin-bottom: 17px;
  }

  .empty-icon {
    display: grid;
    place-items: center;
    border: 1px solid #3b3434;
    border-radius: 50%;
    color: #b58b78;
    font-size: 17px;
  }

  .loading-ring {
    border: 2px solid #2d2d35;
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
  }

  .retry-button {
    margin-top: 8px;
    font-size: 10px;
  }

  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }
</style>
