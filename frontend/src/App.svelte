<script lang="ts">
  import { onMount } from 'svelte';
  import { get } from 'svelte/store';
  import ChatPanel from './lib/ChatPanel.svelte';
  import HistoryPanel from './lib/HistoryPanel.svelte';
  import AlignmentSetupStatus from './lib/AlignmentSetupStatus.svelte';
  import ComputeDeviceSlider from './lib/ComputeDeviceSlider.svelte';
  import DesktopLyricsToggle from './lib/DesktopLyricsToggle.svelte';
  import LibraryList from './lib/LibraryList.svelte';
  import LyricsPanel from './lib/LyricsPanel.svelte';
  import ModelDownloadStatus from './lib/ModelDownloadStatus.svelte';
  import PlayerControls from './lib/PlayerControls.svelte';
  import SystemMonitor from './lib/SystemMonitor.svelte';
  import HelpDialog from './lib/HelpDialog.svelte';
  import ServiceSettingsDialog from './lib/ServiceSettingsDialog.svelte';
  import UpdateDialog from './lib/UpdateDialog.svelte';
  import { getDesktopLyricsBridge, syncDesktopLyrics } from './lib/desktopLyrics.ts';
  import { getBackendUrl, JSON_HEADERS, responseError } from './lib/playerApi.ts';
  import {
    ACCENT_THEMES,
    applyAccentTheme,
    readStoredAccentTheme,
    type AccentThemeId,
  } from './lib/accentTheme.ts';
  import {
    currentSong,
    getLivePlaybackPosition,
    handleAssistantEvent,
    lyricsState,
    playback,
    positionSeconds,
    seek,
    songs,
    startLibrarySync,
    togglePlayback,
  } from './lib/playerStore.ts';
  import type { HealthResponse, LyricsState, PlaybackState, UpdateState } from './lib/types';

  let serviceState: 'connecting' | 'online' | 'offline' = 'connecting';
  let backendOfflineMessage = '';
  let settingsOpen = false;
  let helpOpen = false;
  let updateDialogOpen = false;
  let updateState: UpdateState | null = null;
  let themeMenuOpen = false;
  let accentTheme: AccentThemeId = readStoredAccentTheme();
  let localEngineRunning = false;
  let releasingVram = false;
  let vramNotice = '';
  let vramNoticeTimer: ReturnType<typeof setTimeout> | null = null;

  async function checkLocalEngine(): Promise<void> {
    try {
      const response = await fetch(`${await getBackendUrl()}/api/generation/engine`);
      if (!response.ok) return;
      const state = (await response.json()) as { local?: { running?: boolean } };
      localEngineRunning = Boolean(state.local?.running);
    } catch {
      // 引擎状态读取失败不影响主界面，下一轮轮询会重试
    }
  }

  async function releaseVram(): Promise<void> {
    if (releasingVram) return;
    releasingVram = true;
    vramNotice = '';
    try {
      const response = await fetch(
        `${await getBackendUrl()}/api/generation/engine/release`,
        { method: 'POST', headers: JSON_HEADERS, body: '{}' },
      );
      if (!response.ok) throw await responseError(response, '释放显存失败');
      const result = (await response.json()) as { released: boolean; busy: boolean };
      vramNotice = result.released
        ? '显存已释放'
        : result.busy
          ? '生成中，结束后释放'
          : '当前未占用显存';
      if (result.released) localEngineRunning = false;
    } catch (error) {
      vramNotice = error instanceof Error ? error.message : '释放显存失败';
    } finally {
      releasingVram = false;
      if (vramNoticeTimer) clearTimeout(vramNoticeTimer);
      vramNoticeTimer = setTimeout(() => {
        vramNotice = '';
      }, 4000);
    }
  }

  function chooseAccentTheme(id: AccentThemeId): void {
    accentTheme = applyAccentTheme(id);
    themeMenuOpen = false;
  }
  let desktopSyncActive = false;
  let desktopSyncRevision = 0;
  let desktopSyncQueue: Promise<void> = Promise.resolve();
  let currentConversationId: string | null = null;
  let chatPanel: { insertContext: (text: string) => void } | null = null;
  // 递增后通知历史列表重新拉取，保证新会话与消息条数及时出现
  let historyRevision = 0;

  const emptyPlayback: PlaybackState = {
    song_id: null,
    playing: false,
    position_seconds: 0,
    duration_seconds: 0,
    volume: 1,
    muted: false,
    mode: 'sequential',
  };
  const emptyLyrics: LyricsState = {
    song_id: '',
    status: 'missing',
    lines: [],
    low_confidence_line_indexes: [],
    error: null,
    updated_at: null,
  };

  function queueDesktopSync(playbackState: PlaybackState, currentLyrics: LyricsState): void {
    const revision = ++desktopSyncRevision;
    desktopSyncQueue = desktopSyncQueue.then(async () => {
      if (!desktopSyncActive || revision !== desktopSyncRevision) return;
      try {
        await syncDesktopLyrics(playbackState, currentLyrics);
      } catch {
        // 桌面歌词 IPC 失败不能影响主窗口音频播放。
      }
    });
  }

  function liveDesktopPlayback(): PlaybackState {
    const base = get(playback);
    const position = getLivePlaybackPosition();
    if (position === null || !base.song_id) return base;
    return { ...base, position_seconds: position };
  }

  $: if (desktopSyncActive) queueDesktopSync($playback, $lyricsState);

  onMount(() => {
    let active = true;
    let checking = false;
    const desktopBridge = getDesktopLyricsBridge();
    desktopSyncActive = Boolean(desktopBridge);
    // 自动更新：主进程负责检查/下载，渲染层只展示状态并触发操作
    const updateBridge = window.karaoke?.update;
    let stopUpdateStatus = () => {};
    if (updateBridge) {
      stopUpdateStatus = updateBridge.onStatus((next) => { updateState = next; });
      void updateBridge.getState()
        .then((next) => {
          if (active) updateState = next;
        })
        .catch(() => {
          // 更新状态读取失败不影响主界面
        });
    }
    let lyricsTicker: ReturnType<typeof setInterval> | null = null;
    let desktopVisible = false;
    let desktopVisibilityKnown = false;

    function startLyricsTicker(): void {
      // 没有桌面歌词桥接或窗口已隐藏时不启动 80ms 同步
      if (!desktopBridge || lyricsTicker) return;
      if (desktopVisibilityKnown && !desktopVisible) return;
      lyricsTicker = setInterval(() => {
        if (!desktopSyncActive) return;
        queueDesktopSync(liveDesktopPlayback(), get(lyricsState));
      }, 80);
    }

    function stopLyricsTicker(): void {
      if (!lyricsTicker) return;
      clearInterval(lyricsTicker);
      lyricsTicker = null;
    }

    function applyDesktopVisibility(snapshot: { visible: boolean }): void {
      desktopVisible = Boolean(snapshot.visible);
      desktopVisibilityKnown = true;
      if (desktopVisible) startLyricsTicker();
      else stopLyricsTicker();
    }

    let stopDesktopSettings = () => {};
    if (desktopBridge) {
      stopDesktopSettings = desktopBridge.onSettingsChanged((snapshot) => applyDesktopVisibility(snapshot));
      void desktopBridge.getSnapshot()
        .then((snapshot) => {
          if (active) applyDesktopVisibility(snapshot);
        })
        .catch(() => {
          // 读取失败时保持桥存在即同步的策略，避免桌面歌词停更
        });
      // 快照返回前只要存在桥接就先启动，窗口隐藏后由设置变更回调停止
      startLyricsTicker();
    }
    // 桌面歌词圆点单击 → 切换播放/暂停
    const stopDesktopToggle = window.karaoke?.desktopLyrics.onTogglePlayback(() => {
      void togglePlayback();
    });
    // 主进程 sidecar 崩溃/重启结果：断开时顶部告警，恢复后自动移除。
    const stopBackendStatus = window.karaoke?.onBackendStatus?.((status) => {
      if (!status) return;
      if (status.online) {
        backendOfflineMessage = '';
        return;
      }
      backendOfflineMessage = status.message || '本地服务已停止，请重启应用';
      serviceState = 'offline';
    });
    const stopLibrarySync = startLibrarySync();

    async function checkHealth() {
      if (checking) return;
      checking = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 2500);
      try {
        const fallbackUrl = import.meta.env.VITE_BACKEND_URL || 'http://127.0.0.1:8765';
        const backendUrl = window.karaoke
          ? (await window.karaoke.getRuntimeInfo()).backend_url
          : fallbackUrl;
        const response = await fetch(`${backendUrl}/api/health`, {
          signal: controller.signal,
        });
        if (!response.ok) throw new Error('Backend unavailable');
        const health = (await response.json()) as HealthResponse;
        if (active) {
          const nextState = health.status === 'ok' ? 'online' : 'offline';
          // 服务从离线恢复时重试历史列表，避免启动早期的 Failed to fetch 一直停留
          if (nextState === 'online' && serviceState !== 'online') historyRevision += 1;
          serviceState = nextState;
        }
      } catch {
        if (active) serviceState = 'offline';
      } finally {
        clearTimeout(timeout);
        checking = false;
      }
    }

    void checkHealth();
    void checkLocalEngine();
    const interval = setInterval(() => void checkHealth(), 4000);
    const engineInterval = setInterval(() => void checkLocalEngine(), 5000);
    return () => {
      active = false;
      desktopSyncActive = false;
      desktopSyncRevision += 1;
      clearInterval(interval);
      clearInterval(engineInterval);
      if (vramNoticeTimer) clearTimeout(vramNoticeTimer);
      stopLyricsTicker();
      stopDesktopSettings();
      stopLibrarySync();
      stopUpdateStatus();
      stopDesktopToggle?.();
      stopBackendStatus?.();
      desktopSyncQueue = desktopSyncQueue.then(async () => {
        try {
          await syncDesktopLyrics(emptyPlayback, emptyLyrics);
        } catch {
          // 卸载清理失败无需阻断应用退出。
        }
      });
    };
  });
</script>

<svelte:head>
  <title>YuE2 · 音乐点歌台</title>
</svelte:head>

<svelte:window
  on:click={() => { themeMenuOpen = false; }}
  on:keydown={(event) => { if (event.key === 'Escape') themeMenuOpen = false; }}
/>

<div class="app-shell">
  {#if backendOfflineMessage}
    <div class="backend-alert" role="alert">
      <span>{backendOfflineMessage}</span>
      <button
        type="button"
        class="backend-alert-close"
        aria-label="关闭提示"
        on:click={() => { backendOfflineMessage = ''; }}
      >×</button>
    </div>
  {/if}
  <header class="topbar">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true">
        <span></span><span></span><span></span><span></span>
      </div>
      <div>
        <div class="brand-name">YuE2 <span>STATION</span></div>
        <p>让灵感，成为下一首歌</p>
      </div>
      <button type="button" class="help-button" on:click={() => { helpOpen = true; }}>使用说明</button>
    </div>
    <div class="topbar-right">
      {#if localEngineRunning}
        <button
          type="button"
          class="vram-release-button"
          disabled={releasingVram}
          title="立即停止本地 YuE2 引擎并释放显存；下次生成会自动重启"
          on:click={() => void releaseVram()}
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
            <rect x="7" y="7" width="10" height="10" rx="2" />
            <path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3" />
          </svg>
          {releasingVram ? '释放中…' : '释放显存'}
        </button>
      {/if}
      {#if vramNotice}
        <span class="vram-notice" role="status">{vramNotice}</span>
      {/if}
      <ModelDownloadStatus on:open={() => { settingsOpen = true; }} />
      <ComputeDeviceSlider />
      <AlignmentSetupStatus />
      <div class="service-status" class:online={serviceState === 'online'}>
        <span class="status-dot"></span>
        {serviceState === 'online' ? '本机服务已连接' : serviceState === 'offline' ? '本机服务未连接' : '正在连接本机服务'}
      </div>
      <DesktopLyricsToggle />
      {#if updateState?.supported}
        {#if updateState.status === 'available' || updateState.status === 'downloading' || updateState.status === 'ready'}
          <button
            type="button"
            class="update-badge"
            title="查看更新详情"
            on:click={() => { updateDialogOpen = true; }}
          >
            <span class="update-dot" aria-hidden="true"></span>
            {#if updateState.status === 'downloading'}
              {updateState.progress.percent === null ? '下载中…' : `下载中 ${updateState.progress.percent}%`}
            {:else if updateState.status === 'ready'}
              更新可安装
            {:else}
              发现新版本 {updateState.latest_version}
            {/if}
          </button>
        {/if}
        <button
          type="button"
          class="settings-button update-check-button"
          aria-label="检查更新"
          title="检查更新"
          on:click={() => { updateDialogOpen = true; void window.karaoke?.update?.check(); }}
        >
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M20 12a8 8 0 1 1-2.34-5.66" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            <path d="M20 4v6h-6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>
      {/if}
      <div class="accent-picker">
        <button
          type="button"
          class="settings-button accent-button"
          aria-label="界面配色"
          title="界面配色"
          aria-expanded={themeMenuOpen}
          on:click|stopPropagation={() => { themeMenuOpen = !themeMenuOpen; }}
        >
          <span class="accent-swatch" aria-hidden="true"></span>
        </button>
        {#if themeMenuOpen}
          <div class="accent-popover" role="menu" aria-label="界面配色方案">
            <span class="accent-popover-label">界面配色</span>
            <div class="accent-options">
              {#each ACCENT_THEMES as theme (theme.id)}
                <button
                  type="button"
                  role="menuitemradio"
                  aria-checked={accentTheme === theme.id}
                  class:active={accentTheme === theme.id}
                  title={theme.label}
                  on:click={() => chooseAccentTheme(theme.id)}
                >
                  <span class="accent-dot" style="background: {theme.accent}"></span>
                  {theme.label}
                </button>
              {/each}
            </div>
          </div>
        {/if}
      </div>
      <button type="button" class="settings-button" aria-label="应用设置" title="应用设置" on:click={() => { settingsOpen = true; }}>
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.88l.06.06-2.83 2.83-.06-.06a1.7 1.7 0 0 0-1.88-.34 1.7 1.7 0 0 0-1.03 1.56V21h-4v-.08A1.7 1.7 0 0 0 8.96 19.4a1.7 1.7 0 0 0-1.88.34l-.06.06-2.83-2.83.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.56-1.03H3v-4h.08A1.7 1.7 0 0 0 4.6 8.96a1.7 1.7 0 0 0-.34-1.88l-.06-.06 2.83-2.83.06.06A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1.03-1.56V3h4v.08A1.7 1.7 0 0 0 15.04 4.6a1.7 1.7 0 0 0 1.88-.34l.06-.06 2.83 2.83-.06.06A1.7 1.7 0 0 0 19.4 9c.25.6.84.98 1.48 1H21v4h-.08c-.64.02-1.23.4-1.52 1Z" /></svg>
      </button>
      <div class="avatar" aria-label="本地工作区">Y</div>
    </div>
  </header>

  <main class="workspace">
    <aside class="assistant-panel">
      <HistoryPanel
        currentId={currentConversationId}
        revision={historyRevision}
        onSelect={(id) => { currentConversationId = id; }}
        onCreate={(id) => { currentConversationId = id; historyRevision += 1; }}
        onChange={() => { /* 列表自身已同步 */ }}
      />
      <ChatPanel
        bind:this={chatPanel}
        syncConversationId={currentConversationId}
        serviceOnline={serviceState === 'online'}
        onConversationChanged={(id) => { currentConversationId = id; historyRevision += 1; }}
        onAssistantEvent={async (event) => {
          // 必须等待处理完成：generation.updated 会刷新曲库，若与播放事件并发会互相覆盖
          await handleAssistantEvent(event);
          // 一轮回答落盘后刷新历史，更新标题与消息条数
          if (event.type === 'message.complete') historyRevision += 1;
        }}
      />
    </aside>

    <section class="music-panel">
      <div class="music-heading">
        <div>
          <span class="eyebrow">YOUR MUSIC</span>
          <h2>我的音乐 <span>{$songs.length}</span></h2>
        </div>
        <div class="music-heading-aside">
          <SystemMonitor />
          <span class="library-label">本地曲库</span>
        </div>
      </div>

      <div class="music-content">
        <div class="music-left">
          <PlayerControls />
          <LibraryList onQuote={(text) => chatPanel?.insertContext(text)} />
        </div>

        <div class="lyrics" data-lyrics-panel>
          <LyricsPanel
            songId={$currentSong?.id ?? null}
            currentTime={$positionSeconds}
            state={$lyricsState}
            status={$lyricsState.status}
            refreshToken={$lyricsState.updated_at ?? $currentSong?.lyrics_url ?? 0}
            onSeek={seek}
          />
        </div>
      </div>
    </section>
  </main>
</div>

{#if settingsOpen}
  <ServiceSettingsDialog on:close={() => { settingsOpen = false; }} />
{/if}

{#if helpOpen}
  <HelpDialog on:close={() => { helpOpen = false; }} />
{/if}

{#if updateDialogOpen}
  <UpdateDialog state={updateState} on:close={() => { updateDialogOpen = false; }} />
{/if}

<style>
  .backend-alert {    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 9px 28px;
    color: #e3b1b1;
    background: rgba(224, 113, 113, 0.12);
    border-bottom: 1px solid rgba(224, 113, 113, 0.28);
    font-size: 12px;
  }
  .backend-alert-close {
    width: 22px;
    height: 22px;
    display: grid;
    place-items: center;
    padding: 0;
    border: 1px solid rgba(224, 113, 113, 0.3);
    border-radius: 6px;
    color: inherit;
    background: transparent;
    font-size: 14px;
    line-height: 1;
    cursor: pointer;
  }
  .backend-alert-close:hover {
    background: rgba(224, 113, 113, 0.16);
  }
  .help-button {
    margin-left: 6px;
    padding: 5px 11px;
    border: 1px solid var(--line);
    border-radius: 999px;
    color: #9a9aa4;
    background: transparent;
    font-size: 10px;
    cursor: pointer;
    transition: color .15s ease, border-color .15s ease, background .15s ease;
  }
  .help-button:hover {
    color: var(--accent);
    border-color: rgba(var(--accent-rgb), .5);
    background: rgba(var(--accent-rgb), .08);
  }
  .help-button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .update-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border: 1px solid rgba(var(--accent-rgb), .45);
    border-radius: 999px;
    color: var(--accent);
    background: rgba(var(--accent-rgb), .1);
    font-size: 10px;
    font-weight: 600;
    cursor: pointer;
  }
  .update-badge:hover {
    background: rgba(var(--accent-rgb), .18);
  }
  .update-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
    box-shadow: 0 0 0 2px rgba(var(--accent-rgb), .25);
  }
  .update-check-button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
</style>
