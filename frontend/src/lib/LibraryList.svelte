<script lang="ts">
  import { isPlayableSong } from './playbackModes.ts';
  import {
    currentSong,
    libraryError,
    libraryLoading,
    playback,
    playSongById,
    refreshLibrary,
    songs,
  } from './playerStore.ts';
  import type { Song } from './types.ts';

  function statusLabel(song: Song, current: boolean, playing: boolean): string {
    if (song.status === 'generating') return '生成中';
    if (song.status === 'failed') return '生成失败';
    if (current) return playing ? '播放中' : '已暂停';
    if (song.lyrics_status === 'processing') return '歌词处理中';
    if (song.lyrics_status === 'pending') return '等待歌词';
    if (song.lyrics_status === 'failed') return '歌词不可用';
    return '';
  }
</script>

<section class="library" aria-label="歌曲列表">
  <div class="section-label">
    <span>歌曲</span>
    <span class="status-heading">
      状态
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
        <button
          type="button"
          class="song-row"
          class:current
          disabled={!isPlayableSong(song)}
          aria-current={current ? 'true' : undefined}
          title={song.error || song.title}
          on:click={() => void playSongById(song.id)}
        >
          <span class="song-title">{song.title}</span>
          <span
            class="song-status"
            class:failed={song.status === 'failed'}
            class:active={current && $playback.playing}
          >{statusLabel(song, current, $playback.playing)}</span>
        </button>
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
    </div>
  {/if}
</section>

<style>
  .library {
    overflow: hidden;
  }

  .status-heading {
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }

  .status-heading button {
    display: grid;
    place-items: center;
    width: 20px;
    height: 20px;
    margin: -5px -4px -5px 0;
    padding: 0;
    border: 0;
    border-radius: 5px;
    color: #686872;
    background: transparent;
    cursor: pointer;
  }

  .status-heading button:hover {
    color: var(--accent);
    background: rgba(255, 255, 255, 0.04);
  }

  .status-heading svg {
    width: 13px;
    height: 13px;
  }

  .refreshing svg {
    animation: spin 0.9s linear infinite;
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

  .song-row {
    position: relative;
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 10px;
    width: 100%;
    min-height: 42px;
    padding: 10px 10px 10px 12px;
    border: 0;
    border-radius: 8px;
    color: #aaaab3;
    text-align: left;
    background: transparent;
    cursor: pointer;
    transition: color 150ms ease, background 150ms ease;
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

  .song-row:hover:not(:disabled) {
    color: #ececf1;
    background: rgba(255, 255, 255, 0.035);
  }

  .song-row.current {
    color: var(--accent);
    background: rgba(232, 255, 101, 0.065);
  }

  .song-row.current::before {
    background: var(--accent);
  }

  .song-row:disabled {
    color: #5e5e68;
    cursor: default;
  }

  .song-title {
    min-width: 0;
    overflow: hidden;
    font-size: 12px;
    font-weight: 500;
    white-space: nowrap;
    text-overflow: ellipsis;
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
  .retry-button {
    padding: 5px 9px;
    border: 1px solid #414149;
    border-radius: 6px;
    color: #b7b7bf;
    background: #222228;
    cursor: pointer;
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
