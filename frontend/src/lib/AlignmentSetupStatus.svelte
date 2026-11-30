<script lang="ts">
  import { onMount } from 'svelte';
  import { retryAlignmentSetup } from './alignmentSetupApi.ts';
  import {
    alignmentSetup,
    ensureAlignmentSetupSync,
    setAlignmentSetup,
  } from './alignmentSetupStore.ts';

  const phaseLabels: Record<string, string> = {
    checking: '正在检查歌词环境',
    installing_python: '正在安装 Python 3.11',
    creating_environment: '正在创建独立环境',
    installing_dependencies: '正在安装歌词处理依赖',
    downloading_demucs: '正在下载 htdemucs 人声分离模型',
    downloading_whisper: '正在下载 faster-whisper 歌词识别模型',
    validating: '正在验证环境与模型',
  };

  let retrying = false;
  let retryError = '';

  $: percent = $alignmentSetup?.percent == null
    ? null
    : Math.min(100, Math.max(0, $alignmentSetup.percent));
  $: message = $alignmentSetup
    ? $alignmentSetup.message || phaseLabels[$alignmentSetup.phase] || '正在准备歌词环境'
    : '';

  onMount(() => ensureAlignmentSetupSync());

  async function retry() {
    retrying = true;
    retryError = '';
    try {
      setAlignmentSetup(await retryAlignmentSetup());
    } catch (error) {
      retryError = error instanceof Error ? error.message : '重试失败，请检查本机服务';
    } finally {
      retrying = false;
    }
  }
</script>

{#if $alignmentSetup && ($alignmentSetup.status === 'running' || $alignmentSetup.status === 'error')}
  <div class="alignment-setup" class:error={$alignmentSetup.status === 'error'} role="status" aria-live="polite">
    <div class="setup-heading">
      <span class="setup-label">{$alignmentSetup.status === 'error' ? '歌词环境准备失败' : message}</span>
      {#if percent !== null}<span class="setup-percent">{Math.round(percent)}%</span>{/if}
    </div>
    {#if $alignmentSetup.status === 'running'}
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
      {#if $alignmentSetup.detail}<span class="setup-detail" title={$alignmentSetup.detail}>{$alignmentSetup.detail}</span>{/if}
    {:else}
      <span class="setup-detail" title={$alignmentSetup.error || retryError || ''}>{retryError || $alignmentSetup.error || '请检查网络后重试'}</span>
      <button type="button" class="setup-retry" disabled={retrying} on:click={retry}>
        {retrying ? '重试中…' : '重试'}
      </button>
    {/if}
  </div>
{/if}
