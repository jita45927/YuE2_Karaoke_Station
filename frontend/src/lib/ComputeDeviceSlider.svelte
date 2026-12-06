<script lang="ts">
  import { onMount } from 'svelte';
  import { alignmentSetup } from './alignmentSetupStore.ts';
  import { getBackendUrl, responseError } from './playerApi.ts';
  import type { AlignmentDeviceState } from './types.ts';

  let state: AlignmentDeviceState | null = null;
  let loading = true;
  let saving = false;
  let errorMessage = '';
  let slider = 0;
  let readySynced = false;

  $: if (state) slider = state.device === 'cuda' ? 1 : 0;
  $: cudaDisabled = !state?.cuda_available;
  $: disabled = loading || saving || cudaDisabled;

  async function load(): Promise<void> {
    loading = true;
    try {
      const base = (await getBackendUrl()).replace(/\/$/, '');
      const response = await fetch(`${base}/api/alignment/device`);
      if (!response.ok) throw await responseError(response, '算力模式读取失败');
      state = (await response.json()) as AlignmentDeviceState;
      errorMessage = '';
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : '算力模式读取失败';
    } finally {
      loading = false;
    }
  }

  async function commit(): Promise<void> {
    if (!state || saving) return;
    const device = slider === 1 ? 'cuda' : 'cpu';
    if (device === state.device) return;
    saving = true;
    errorMessage = '';
    try {
      const base = (await getBackendUrl()).replace(/\/$/, '');
      const response = await fetch(`${base}/api/alignment/device`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ device }),
      });
      if (!response.ok) throw await responseError(response, '算力模式切换失败');
      state = (await response.json()) as AlignmentDeviceState;
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : '算力模式切换失败';
      if (state) slider = state.device === 'cuda' ? 1 : 0;
    } finally {
      saving = false;
    }
  }

  onMount(() => {
    void load();
    return alignmentSetup.subscribe((value) => {
      // 对齐环境就绪后重新探测，避免首次检查时环境尚未安装而误判
      if (value?.status === 'ready' && !readySynced) {
        readySynced = true;
        void load();
      }
    });
  });
</script>

<div
  class="compute-device"
  title={cudaDisabled
    ? '当前环境未检测到可用 CUDA，仅能使用 CPU'
    : '歌词分离与识别使用的算力设备'}
>
  <span class="compute-caption">歌词对齐</span>
  <span class="compute-option" class:active={!cudaDisabled && state?.device === 'cpu'}>CPU</span>
  <input
    class="compute-slider"
    type="range"
    min="0"
    max="1"
    step="1"
    aria-label="歌词处理算力模式"
    aria-valuetext={slider === 1 ? 'CUDA' : 'CPU'}
    bind:value={slider}
    disabled={disabled}
    on:change={() => void commit()}
  />
  <span class="compute-option" class:active={state?.device === 'cuda'} class:muted={cudaDisabled}>CUDA</span>
  {#if errorMessage}<span class="compute-error" role="alert">{errorMessage}</span>{/if}
</div>

<style>
  .compute-device { display: flex; align-items: center; gap: 6px; padding: 5px 10px; border: 1px solid var(--line); border-radius: 999px; color: #9999a3; background: rgba(255, 255, 255, .02); font-size: 9px; }
  .compute-caption { color: #666670; letter-spacing: .06em; }
  .compute-option { transition: color .15s ease; }
  .compute-option.active { color: var(--accent); }
  .compute-option.muted { color: #4a4a52; }
  .compute-slider { width: 52px; accent-color: var(--accent); cursor: pointer; }
  .compute-slider:disabled { opacity: .4; cursor: not-allowed; }
  .compute-error { max-width: 120px; overflow: hidden; color: #d99595; text-overflow: ellipsis; white-space: nowrap; }
</style>
