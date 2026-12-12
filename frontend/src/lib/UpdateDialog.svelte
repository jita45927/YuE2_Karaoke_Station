<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';
  import type { UpdateState } from './types.ts';

  export let state: UpdateState | null = null;

  const dispatch = createEventDispatcher<{ close: void }>();
  let dialogElement: HTMLDivElement;
  let busy = false;
  let actionError = '';

  onMount(() => {
    dialogElement?.focus();
  });

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      dispatch('close');
    }
  }

  function formatBytes(bytes: number): string {
    if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB'];
    let index = 0;
    let size = bytes;
    while (size >= 1024 && index < units.length - 1) {
      size /= 1024;
      index += 1;
    }
    return `${size >= 100 || index === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[index]}`;
  }

  async function run(action: 'check' | 'download' | 'install'): Promise<void> {
    const bridge = window.karaoke?.update;
    if (!bridge || busy) return;
    busy = true;
    actionError = '';
    try {
      if (action === 'check') await bridge.check();
      else if (action === 'download') await bridge.download();
      else await bridge.install();
    } catch (error) {
      actionError = error instanceof Error ? error.message : '操作失败，请重试';
    } finally {
      busy = false;
    }
  }

  $: status = state?.status ?? 'idle';
  $: percent = state?.progress?.percent ?? null;
  $: progressText = state
    ? state.progress.total > 0
      ? `${formatBytes(state.progress.received)} / ${formatBytes(state.progress.total)}`
      : formatBytes(state.progress.received)
    : '';
  $: title =
    status === 'available'
      ? '发现新版本'
      : status === 'downloading'
        ? '正在下载更新'
        : status === 'ready'
          ? '更新已就绪'
          : status === 'installing'
            ? '正在安装更新'
            : status === 'up-to-date'
              ? '已是最新版本'
              : status === 'checking'
                ? '正在检查更新'
                : '检查更新';
</script>

<svelte:window on:keydown={handleKeydown} />

<div class="update-backdrop">
  <div
    class="update-dialog"
    role="dialog"
    aria-modal="true"
    aria-labelledby="update-title"
    tabindex="-1"
    bind:this={dialogElement}
  >
    <header class="update-heading">
      <div>
        <span class="eyebrow">UPDATE</span>
        <h2 id="update-title">{title}</h2>
        <p>
          当前版本 <b>{state?.current_version ?? '—'}</b>
          {#if state?.latest_version && status !== 'up-to-date'}
            <span class="arrow">→</span> 最新版本 <b>{state.latest_version}</b>
          {/if}
        </p>
      </div>
      <button type="button" class="close-button" aria-label="关闭更新窗口" on:click={() => dispatch('close')}>×</button>
    </header>

    <div class="update-body">
      {#if status === 'checking'}
        <p class="hint">正在从更新服务器获取最新版本信息…</p>
      {:else if status === 'available'}
        {#if state?.notes}
          <div class="notes">
            <span class="notes-label">更新内容</span>
            <pre>{state.notes}</pre>
          </div>
        {/if}
        {#if state?.installer_size}
          <p class="hint">安装包大小约 {formatBytes(state.installer_size)}，下载完成后将自动安装并重启。</p>
        {:else}
          <p class="hint">下载完成后将自动安装并重启。</p>
        {/if}
      {:else if status === 'downloading'}
        <div class="progress-row">
          <div class="progress-track">
            <div class="progress-fill" style="width: {percent ?? 0}%"></div>
          </div>
          <span class="progress-text">{percent === null ? progressText : `${percent}%`}（{progressText}）</span>
        </div>
        <p class="hint">请保持网络连接，下载完成后会自动安装并重启应用。</p>
      {:else if status === 'ready'}
        <p class="hint">安装包已下载并通过校验，点击「立即安装」将关闭应用、静默安装并自动重启。</p>
      {:else if status === 'installing'}
        <p class="hint">正在启动安装程序，应用即将退出，安装完成后会自动启动新版本。</p>
      {:else if status === 'up-to-date'}
        <p class="hint">当前已是最新版本（{state?.current_version ?? '—'}）。</p>
      {:else if status === 'unsupported'}
        <p class="hint">当前为开发模式，不检查更新。打包后的正式版本会自动检查更新。</p>
      {:else if status === 'error'}
        <p class="error-text">{state?.error || '检查更新失败，请稍后重试'}</p>
      {:else}
        <p class="hint">启动时会自动检查更新，也可以点击下方按钮手动检查。</p>
      {/if}

      {#if actionError}
        <p class="error-text">{actionError}</p>
      {/if}
    </div>

    <footer class="update-footer">
      <button
        type="button"
        class="ghost-button"
        disabled={busy || status === 'downloading' || status === 'installing'}
        on:click={() => void run('check')}
      >手动检查</button>
      <div class="footer-actions">
        {#if status === 'available'}
          <button type="button" class="primary-button" disabled={busy} on:click={() => void run('download')}>
            {busy ? '准备下载…' : '立即更新'}
          </button>
        {:else if status === 'ready'}
          <button type="button" class="primary-button" disabled={busy} on:click={() => void run('install')}>
            立即安装并重启
          </button>
        {:else if status === 'error'}
          <button type="button" class="primary-button" disabled={busy} on:click={() => void run('check')}>重试</button>
        {:else if status === 'downloading'}
          <button type="button" class="ghost-button" on:click={() => dispatch('close')}>后台下载</button>
        {:else if status === 'installing'}
          <button type="button" class="primary-button" disabled>安装中…</button>
        {/if}
      </div>
    </footer>
  </div>
</div>

<style>
  .update-backdrop {
    position: fixed;
    inset: 0;
    z-index: 130;
    display: grid;
    place-items: center;
    padding: 28px;
    background: rgba(5, 5, 8, 0.76);
    backdrop-filter: blur(8px);
  }

  .update-dialog {
    width: min(560px, 100%);
    max-height: calc(100vh - 56px);
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border: 1px solid #32323b;
    border-radius: 16px;
    background: #15151b;
    box-shadow: 0 28px 90px rgba(0, 0, 0, 0.5);
  }

  .update-dialog:focus {
    outline: none;
  }

  .update-heading {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 20px;
    padding: 24px 26px 19px;
    border-bottom: 1px solid var(--line);
  }

  .eyebrow {
    color: var(--accent);
    font-size: 9px;
    font-weight: 650;
    letter-spacing: 1.8px;
  }

  .update-heading h2 {
    margin: 6px 0 0;
    font-size: 22px;
  }

  .update-heading p {
    margin: 8px 0 0;
    color: #777781;
    font-size: 10px;
    line-height: 1.6;
  }

  .update-heading b {
    color: #d6d6de;
    font-weight: 600;
  }

  .arrow {
    margin: 0 5px;
    color: #55555f;
  }

  .close-button {
    width: 30px;
    height: 30px;
    flex: 0 0 auto;
    padding: 0;
    border: 1px solid var(--line);
    border-radius: 7px;
    color: #9999a3;
    background: transparent;
    font-size: 22px;
    line-height: 1;
    cursor: pointer;
  }

  .update-body {
    min-height: 0;
    overflow-y: auto;
    padding: 20px 26px;
    scrollbar-width: thin;
    scrollbar-color: #383842 transparent;
  }

  .notes {
    display: grid;
    gap: 7px;
    margin-bottom: 14px;
    padding: 13px 14px;
    border: 1px solid rgba(255, 255, 255, 0.075);
    border-radius: 10px;
    background: rgba(255, 255, 255, 0.02);
  }

  .notes-label {
    color: var(--accent-soft);
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.6px;
  }

  .notes pre {
    margin: 0;
    max-height: 220px;
    overflow-y: auto;
    color: #a9a9b3;
    font-family: inherit;
    font-size: 11px;
    line-height: 1.7;
    white-space: pre-wrap;
    word-break: break-word;
  }

  .hint {
    margin: 0;
    color: #8a8a94;
    font-size: 11px;
    line-height: 1.7;
  }

  .error-text {
    margin: 8px 0 0;
    color: #e3b1b1;
    font-size: 11px;
    line-height: 1.7;
  }

  .progress-row {
    display: grid;
    gap: 8px;
    margin-bottom: 12px;
  }

  .progress-track {
    height: 7px;
    overflow: hidden;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.08);
  }

  .progress-fill {
    height: 100%;
    border-radius: 999px;
    background: var(--accent);
    transition: width 0.2s ease;
  }

  .progress-text {
    color: #8a8a94;
    font-size: 10px;
  }

  .update-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 26px 20px;
    border-top: 1px solid var(--line);
  }

  .footer-actions {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .ghost-button,
  .primary-button {
    padding: 9px 16px;
    border-radius: 7px;
    font-size: 10px;
    font-weight: 600;
    cursor: pointer;
  }

  .ghost-button {
    border: 1px solid var(--line);
    color: #9a9aa4;
    background: transparent;
  }

  .ghost-button:hover:not(:disabled) {
    color: var(--accent);
    border-color: rgba(var(--accent-rgb), 0.5);
  }

  .primary-button {
    border: 0;
    color: var(--accent-contrast);
    background: var(--accent);
  }

  button:disabled {
    opacity: 0.55;
    cursor: default;
  }

  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
</style>
