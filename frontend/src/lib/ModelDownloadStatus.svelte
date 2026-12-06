<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';
  import { getBackendUrl } from './playerApi.ts';
  import type { GenerationEngineState, LocalEngineDownload } from './types';

  const dispatch = createEventDispatcher<{ open: void }>();

  let download: LocalEngineDownload | null = null;
  let timer: ReturnType<typeof setInterval> | null = null;

  async function load(): Promise<void> {
    try {
      const base = (await getBackendUrl()).replace(/\/$/, '');
      const response = await fetch(`${base}/api/generation/engine`);
      if (!response.ok) return;
      const state = (await response.json()) as GenerationEngineState;
      download = state.local?.download ?? null;
    } catch {
      // 主界面的辅助状态，读取失败时不打扰用户
    }
  }

  onMount(() => {
    void load();
    timer = setInterval(() => void load(), 3000);
    return () => {
      if (timer) clearInterval(timer);
    };
  });

  $: percent = download ? Math.max(0, Math.min(100, Number(download.percent) || 0)) : 0;
  $: totalGb = download ? (download.total_bytes / 1073741824).toFixed(2) : '0';
  $: downloadedGb = download ? (download.downloaded_bytes / 1073741824).toFixed(2) : '0';
  $: detail = download
    ? `${download.message}（${downloadedGb} / ${totalGb} GB）`
    : '';
  $: active = download?.state === 'downloading';
  $: failed = download?.state === 'failed';
</script>

{#if active || failed}
  <button
    type="button"
    class="model-download"
    class:failed
    title={`${detail || '本地模型下载失败'}，点击打开设置`}
    aria-label={active ? `本地模型下载中 ${percent.toFixed(0)}%，点击查看` : '本地模型下载失败，点击查看'}
    on:click={() => dispatch('open')}
  >
    {#if active}
      <span class="spinner" aria-hidden="true"></span>
      <span class="label">本地模型 {percent > 0 ? `${percent.toFixed(0)}%` : '准备中'}</span>
      <span class="bar" aria-hidden="true"><i style={`width:${percent}%`}></i></span>
    {:else}
      <span class="dot" aria-hidden="true"></span>
      <span class="label">模型下载失败</span>
    {/if}
  </button>
{/if}

<style>
  .model-download {
    display: flex;
    align-items: center;
    gap: 7px;
    padding: 5px 10px;
    border: 1px solid var(--line);
    border-radius: 999px;
    color: #9999a3;
    background: rgba(255, 255, 255, 0.02);
    font-size: 9px;
    cursor: pointer;
    transition: border-color 0.15s ease, color 0.15s ease;
  }
  .model-download:hover {
    color: #c9c9d2;
    border-color: rgba(var(--accent-rgb), 0.45);
  }
  .model-download.failed {
    color: #d99595;
    border-color: rgba(217, 149, 149, 0.35);
  }
  .label {
    white-space: nowrap;
  }
  .bar {
    width: 64px;
    height: 3px;
    overflow: hidden;
    border-radius: 999px;
    background: #2a2a32;
  }
  .bar i {
    display: block;
    height: 100%;
    border-radius: inherit;
    background: var(--accent);
    transition: width 0.6s ease;
  }
  .spinner {
    width: 8px;
    height: 8px;
    border: 1px solid rgba(var(--accent-rgb), 0.3);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }
  .dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: #d99595;
  }
  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .spinner {
      animation: none;
    }
  }
</style>
