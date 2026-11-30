<script lang="ts">
  import { onMount } from 'svelte';
  import { fetchAlignmentSetup, retryAlignmentSetup } from './alignmentSetupApi.ts';
  import type { AlignmentSetupState } from './types.ts';

  const phaseLabels: Record<string, string> = {
    checking: '正在检查歌词环境',
    installing_python: '正在安装 Python 3.11',
    creating_environment: '正在创建独立环境',
    installing_dependencies: '正在安装歌词处理依赖',
    downloading_demucs: '正在准备人声分离模型',
    downloading_whisper: '正在准备歌词识别模型',
    validating: '正在验证环境与模型',
  };

  let state: AlignmentSetupState | null = null;
  let retrying = false;
  let retryError = '';

  $: percent = state?.percent == null
    ? null
    : Math.min(100, Math.max(0, state.percent));
  $: message = state
    ? state.message || phaseLabels[state.phase] || '正在准备歌词环境'
    : '';

  onMount(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let controller: AbortController | null = null;

    async function refresh() {
      if (!active) return;
      controller = new AbortController();
      const timeout = setTimeout(() => controller?.abort(), 2500);
      try {
        const next = await fetchAlignmentSetup(controller.signal);
        if (active) state = next;
      } catch {
        // 顶栏服务状态负责提示离线；恢复后按低频继续检查。
      } finally {
        clearTimeout(timeout);
        if (active) {
          timer = setTimeout(refresh, state?.status === 'running' ? 1000 : 4000);
        }
      }
    }

    void refresh();
    return () => {
      active = false;
      if (timer) clearTimeout(timer);
      controller?.abort();
    };
  });

  async function retry() {
    retrying = true;
    retryError = '';
    try {
      state = await retryAlignmentSetup();
    } catch (error) {
      retryError = error instanceof Error ? error.message : '重试失败，请检查本机服务';
    } finally {
      retrying = false;
    }
  }
</script>

{#if state && (state.status === 'running' || state.status === 'error')}
  <div class="alignment-setup" class:error={state.status === 'error'} role="status" aria-live="polite">
    <div class="setup-heading">
      <span class="setup-label">{state.status === 'error' ? '歌词环境准备失败' : message}</span>
      {#if percent !== null}<span class="setup-percent">{Math.round(percent)}%</span>{/if}
    </div>
    {#if state.status === 'running'}
      <div
        class="setup-progress"
        class:indeterminate={percent === null}
        role="progressbar"
        aria-label={message}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent ?? undefined}
      >
        <span class="setup-progress-fill" style:width={percent === null ? '40%' : `${percent}%`}></span>
      </div>
      {#if state.detail}<span class="setup-detail" title={state.detail}>{state.detail}</span>{/if}
    {:else}
      <span class="setup-detail" title={state.error || retryError || ''}>{retryError || state.error || '请检查网络后重试'}</span>
      <button type="button" class="setup-retry" disabled={retrying} on:click={retry}>
        {retrying ? '重试中…' : '重试'}
      </button>
    {/if}
  </div>
{/if}
