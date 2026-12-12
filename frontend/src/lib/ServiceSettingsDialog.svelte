<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';
  import DesktopLyricsControls from './DesktopLyricsControls.svelte';
  import UsageStatsPanel from './UsageStatsPanel.svelte';
  import { clampPercent } from './alignmentSetupStore.ts';
  import { isAbortError, normalizeNetworkError } from './apiErrors.ts';
  import { getBackendUrl, JSON_HEADERS, responseError } from './playerApi.ts';
  import type {
    GenerationEngine,
    GenerationEngineState,
    ServiceSettings,
    UpdateSettingsRequest,
  } from './types.ts';

  const dispatch = createEventDispatcher<{ close: void }>();
  const emptySettings: ServiceSettings = {
    generation_engine: 'api',
    runninghub_workflow_id: '',
    has_runninghub_key: false,
    llm_base_url: '',
    llm_model: '',
    has_llm_key: false,
    alignment_model_size: 'small',
    vram_policy: 'idle',
    vram_idle_minutes: 10,
    local_model_variant: 'q8_0',
  };

  let settings = emptySettings;
  let engineState: GenerationEngineState | null = null;
  let engineError = '';
  let startingDownload = false;
  let releasingEngine = false;
  let enginePoller: ReturnType<typeof setInterval> | null = null;
  let runninghubApiKey = '';
  let llmApiKey = '';
  let loading = true;
  let saving = false;
  let errorMessage = '';
  let loadError = '';
  let successMessage = '';
  let controller: AbortController | null = null;
  const SETTINGS_LOAD_TIMEOUT_MS = 8000;
  $: engineDownloadPercent = clampPercent(engineState?.local.download?.percent);
  let dialogElement: HTMLDivElement | null = null;
  let previouslyFocused: HTMLElement | null = null;
  // 显存低于 8 GB 时禁用常驻策略；已选中则回退到定时释放
  let residentBlocked = false;
  $: residentBlocked = engineState?.hardware?.resident_allowed === false;
  $: if (residentBlocked && settings.vram_policy === 'resident') {
    settings = { ...settings, vram_policy: 'idle' };
  }

  // 对话框内可聚焦元素选择器，用于 Tab 焦点循环
  const focusableSelector =
    'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  async function load(): Promise<void> {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading = true;
    errorMessage = '';
    loadError = '';
    let timedOut = false;
    const timeoutId = setTimeout(() => {
      timedOut = true;
      request.abort();
    }, SETTINGS_LOAD_TIMEOUT_MS);
    try {
      const response = await fetch(`${await getBackendUrl()}/api/settings`, {
        signal: request.signal,
      });
      if (!response.ok) throw await responseError(response, '服务设置读取失败，请确认本机服务已启动');
      settings = (await response.json()) as ServiceSettings;
    } catch (error) {
      if (request !== controller) return;
      if (timedOut) {
        loadError = '服务设置读取超时，请确认本机服务已启动后重试';
      } else if (!isAbortError(error)) {
        loadError = normalizeNetworkError(error).message;
      }
    } finally {
      clearTimeout(timeoutId);
      if (request === controller) loading = false;
    }
    if (request === controller) await refreshEngineState();
  }

  async function refreshEngineState(): Promise<void> {
    engineError = '';
    try {
      const response = await fetch(`${await getBackendUrl()}/api/generation/engine`);
      if (!response.ok) throw await responseError(response, '本地引擎状态读取失败');
      engineState = (await response.json()) as GenerationEngineState;
    } catch (error) {
      if (!isAbortError(error)) {
        engineError = normalizeNetworkError(error).message;
      }
    }
  }

  async function startModelDownload(): Promise<void> {
    if (startingDownload) return;
    startingDownload = true;
    engineError = '';
    try {
      const response = await fetch(
        `${await getBackendUrl()}/api/generation/engine/models/download`,
        { method: 'POST', headers: JSON_HEADERS, body: '{}' },
      );
      if (!response.ok) throw await responseError(response, '模型下载启动失败');
      engineState = (await response.json()) as GenerationEngineState;
    } catch (error) {
      if (!isAbortError(error)) {
        engineError = normalizeNetworkError(error).message;
      }
    } finally {
      startingDownload = false;
    }
  }

  function chooseEngine(engine: GenerationEngine): void {
    if (engine === 'local' && engineState?.hardware?.supported === false) return;
    settings = { ...settings, generation_engine: engine };
  }

  async function releaseEngine(): Promise<void> {
    if (releasingEngine) return;
    releasingEngine = true;
    engineError = '';
    successMessage = '';
    try {
      const response = await fetch(
        `${await getBackendUrl()}/api/generation/engine/release`,
        { method: 'POST', headers: JSON_HEADERS, body: '{}' },
      );
      if (!response.ok) throw await responseError(response, '释放显存失败');
      const result = (await response.json()) as {
        released: boolean;
        busy: boolean;
        running: boolean;
      };
      successMessage = result.released
        ? '已释放本地引擎显存。'
        : result.busy
          ? '本地引擎正在生成，结束后会自动释放显存。'
          : '本地引擎当前没有占用显存。';
      await refreshEngineState();
    } catch (error) {
      if (!isAbortError(error)) {
        engineError = normalizeNetworkError(error).message;
      }
    } finally {
      releasingEngine = false;
    }
  }

  function deviceLabel(device: string | null | undefined): string {
    if (!device) return '读取中…';
    if (device.startsWith('CUDA')) return `CUDA（NVIDIA GPU · ${device}）`;
    if (device.startsWith('Vulkan')) return `Vulkan（GPU · ${device}）`;
    if (device === 'CPU') return 'CPU';
    return device;
  }

  async function save(): Promise<void> {
    if (saving || loading) return;
    errorMessage = '';
    successMessage = '';
    // 只读的 Workflow ID 仅用于展示，且读取失败时为空，不能无条件挡住具体引擎的保存
    if (
      settings.generation_engine === 'api' &&
      !loadError &&
      !settings.runninghub_workflow_id.trim()
    ) {
      errorMessage = '请填写 RunningHub Workflow ID';
      return;
    }
    if (!settings.llm_base_url.trim() || !settings.llm_model.trim()) {
      errorMessage = '请填写 OpenAI 兼容接口地址和模型名称';
      return;
    }

    // 工作流 ID 固定展示，不回写，避免旧值覆盖后台配置
    const payload: UpdateSettingsRequest = {
      generation_engine: settings.generation_engine,
      llm_base_url: settings.llm_base_url.trim(),
      llm_model: settings.llm_model.trim(),
      alignment_model_size: settings.alignment_model_size,
      vram_policy: settings.vram_policy,
      vram_idle_minutes: settings.vram_idle_minutes,
      local_model_variant: settings.local_model_variant,
    };
    if (runninghubApiKey.trim()) payload.runninghub_api_key = runninghubApiKey.trim();
    if (llmApiKey.trim()) payload.llm_api_key = llmApiKey.trim();

    saving = true;
    controller?.abort();
    controller = new AbortController();
    try {
      const response = await fetch(`${await getBackendUrl()}/api/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      if (!response.ok) throw await responseError(response, '服务设置保存失败，请检查填写内容');
      settings = (await response.json()) as ServiceSettings;
      loadError = '';
      runninghubApiKey = '';
      llmApiKey = '';
      successMessage =
        settings.generation_engine === 'local'
          ? '服务设置已保存；本地模型会在后台下载，完成后即可生成。'
          : '服务设置已安全保存；留空的密钥保持原值。';
      // 引擎状态刷新可能受本地健康检查影响，不阻塞「保存完成」的反馈
      void refreshEngineState();
    } catch (error) {
      if (!isAbortError(error)) {
        errorMessage = normalizeNetworkError(error).message;
      }
    } finally {
      saving = false;
    }
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape' && !saving) dispatch('close');
  }

  // 将 Tab 焦点限制在对话框内部
  function handleDialogKeydown(event: KeyboardEvent): void {
    if (event.key !== 'Tab' || !dialogElement) return;
    const focusables = Array.from(
      dialogElement.querySelectorAll<HTMLElement>(focusableSelector),
    ).filter((element) => element.tabIndex !== -1);
    if (focusables.length === 0) {
      event.preventDefault();
      dialogElement.focus();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement as HTMLElement | null;
    const outside = !active || active === dialogElement || !dialogElement.contains(active);
    if (event.shiftKey) {
      if (outside || active === first) {
        event.preventDefault();
        last.focus();
      }
    } else if (outside || active === last) {
      event.preventDefault();
      first.focus();
    }
  }

  onMount(() => {
    previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dialogElement?.focus();
    void load();
    enginePoller = setInterval(() => {
      // 本地引擎运行后会写入实际后端，需持续刷新才能展示 CUDA/Vulkan
      if (settings.generation_engine === 'local') {
        void refreshEngineState();
      }
    }, 2000);
  });
  onDestroy(() => {
    controller?.abort();
    if (enginePoller) clearInterval(enginePoller);
    // 关闭后把焦点还给打开前的元素
    if (previouslyFocused && document.contains(previouslyFocused)) {
      previouslyFocused.focus();
    }
  });
</script>

<svelte:window on:keydown={handleKeydown} />

<div class="settings-backdrop">
  <div
    class="settings-dialog"
    role="dialog"
    aria-modal="true"
    aria-labelledby="settings-title"
    tabindex="-1"
    bind:this={dialogElement}
    on:keydown={handleDialogKeydown}
  >
    <header class="dialog-heading">
      <div>
        <span class="eyebrow">LOCAL PREFERENCES</span>
        <h2 id="settings-title">应用设置</h2>
        <p>仅配置服务连接与桌面歌词，不提供手动音乐生成参数。</p>
      </div>
      <button type="button" class="close-button" aria-label="关闭设置" disabled={saving} on:click={() => dispatch('close')}>×</button>
    </header>

    <div class="settings-scroll">
      {#if settings.security_warning}
        <p class="security-warning" role="alert">{settings.security_warning}</p>
      {/if}
      {#if loadError}
        <p class="settings-message error" role="alert">{loadError}</p>
      {/if}
      <form class="service-settings" on:submit|preventDefault={() => void save()}>
        <div class="section-heading">
          <div><h3>服务连接</h3><p>密钥只发送至本机后端，读取时仅返回是否已配置。</p></div>
          <button type="button" class="reload-button" disabled={loading || saving} on:click={() => void load()}>重新读取</button>
        </div>

        <fieldset disabled={loading || saving}>
          <legend>音乐生成引擎</legend>
          <div class="engine-choice" role="radiogroup" aria-label="音乐生成引擎">
            <button
              type="button"
              class="engine-option"
              class:active={settings.generation_engine === 'api'}
              aria-pressed={settings.generation_engine === 'api'}
              on:click={() => chooseEngine('api')}
            >
              <strong>云端 RunningHub</strong>
              <small>按固定工作流生成，消耗额度</small>
            </button>
            <button
              type="button"
              class="engine-option"
              class:active={settings.generation_engine === 'local'}
              aria-pressed={settings.generation_engine === 'local'}
              disabled={engineState?.hardware?.supported === false}
              title={engineState?.hardware?.supported === false ? engineState.hardware.reason : ''}
              on:click={() => chooseEngine('local')}
            >
              <strong>本机 YuE2</strong>
              <small>使用本机算力，免费，首次下载模型</small>
            </button>
          </div>

          {#if engineState?.hardware && engineState.hardware.supported !== true}
            <p
              class="field-hint"
              class:hardware-blocked={engineState.hardware.supported === false}
              role={engineState.hardware.supported === false ? 'alert' : undefined}
            >
              {engineState.hardware.reason}
            </p>
          {/if}

          {#if settings.generation_engine === 'local'}
            <div class="engine-status">
              {#if engineState?.local.installed && engineState.local.variants?.length}
                <label class="variant-picker">
                  <span>模型规格</span>
                  <select bind:value={settings.local_model_variant}>
                    {#each engineState.local.variants as variant (variant.id)}
                      <option value={variant.id}>
                        {variant.label} · {(variant.size / 1073741824).toFixed(2)} GB{variant.downloaded ? ' · 已下载' : ''}
                      </option>
                    {/each}
                  </select>
                </label>
              {/if}
              {#if engineError}
                <p class="settings-message error" role="alert">{engineError}</p>
              {/if}
              {#if !engineState}
                <p class="field-hint">正在读取本地引擎状态…</p>
              {:else if !engineState.local.installed}
                <p class="settings-message error" role="alert">
                  当前安装包缺少本地引擎运行库，请使用完整安装包或重新安装。
                </p>
              {:else if engineState.local.models_ready}
                <p class="settings-message success" role="status">
                  本地模型已就绪。{engineState.local.running ? '引擎正在运行。' : '首次本地生成时会自动启动引擎。'}
                </p>
                {#if engineState.local.running}
                  <p class="field-hint">当前生成后端：{deviceLabel(engineState.local.device)}</p>
                {/if}
              {:else}
                <p class="field-hint">{engineState.local.download?.message || '本地模型尚未下载'}</p>
                {#if engineState.local.download?.state === 'downloading'}
                  <div
                    class="download-bar"
                    role="progressbar"
                    aria-valuemin="0"
                    aria-valuemax="100"
                    aria-valuenow={Math.round(engineDownloadPercent)}
                  >
                    <i style={`width:${engineDownloadPercent}%`}></i>
                  </div>
                  <p class="field-hint">
                    {engineDownloadPercent.toFixed(1)}%（{(engineState.local.download.downloaded_bytes / 1073741824).toFixed(2)} GB /
                    {(engineState.local.download.total_bytes / 1073741824).toFixed(2)} GB）
                  </p>
                {:else if engineState.local.download?.state === 'failed'}
                  <p class="settings-message error" role="alert">
                    {engineState.local.download.error || '模型下载失败'}
                  </p>
                  <button
                    type="button"
                    class="reload-button"
                    disabled={startingDownload}
                    on:click={() => void startModelDownload()}
                  >
                    {startingDownload ? '正在重试…' : '重试下载模型'}
                  </button>
                {:else}
                  <button
                    type="button"
                    class="reload-button"
                    disabled={startingDownload}
                    on:click={() => void startModelDownload()}
                  >
                    {startingDownload ? '正在启动…' : '开始下载模型'}
                  </button>
                {/if}
              {/if}
              <p class="field-hint">
                模型下载到数据目录 models/yue2；保存设置后会自动下载当前所选规格。切换规格不会删除已下载的其它规格，可随时切回。
              </p>
            </div>
          {/if}
        </fieldset>

        {#if settings.generation_engine === 'local'}
          <fieldset disabled={loading || saving}>
            <legend>显存驻留策略</legend>
            <div class="vram-choices" role="radiogroup" aria-label="显存驻留策略">
              <button
                type="button"
                class="engine-option"
                class:active={settings.vram_policy === 'release'}
                aria-pressed={settings.vram_policy === 'release'}
                on:click={() => (settings = { ...settings, vram_policy: 'release' })}
              >
                <strong>生成后释放</strong>
                <small>队列空闲 30 秒后释放，最省显存</small>
              </button>
              <button
                type="button"
                class="engine-option"
                class:active={settings.vram_policy === 'resident'}
                aria-pressed={settings.vram_policy === 'resident'}
                disabled={residentBlocked}
                title={residentBlocked ? '本机显存低于 8 GB，无法使用常驻显存' : ''}
                on:click={() => (settings = { ...settings, vram_policy: 'resident' })}
              >
                <strong>常驻显存</strong>
                <small>{residentBlocked ? '需 8 GB 及以上显存' : '不主动释放，下一首生成最快'}</small>
              </button>
              <button
                type="button"
                class="engine-option"
                class:active={settings.vram_policy === 'idle'}
                aria-pressed={settings.vram_policy === 'idle'}
                on:click={() => (settings = { ...settings, vram_policy: 'idle' })}
              >
                <strong>定时释放</strong>
                <small>空闲指定时间后释放，速度与显存兼顾</small>
              </button>
            </div>

            {#if residentBlocked}
              <p class="field-hint">
                本机显存低于 8 GB，常驻显存不可用；请选择定时释放或生成后释放。
              </p>
            {/if}

            {#if settings.vram_policy === 'idle'}
              <label class="vram-slider">
                <span>空闲释放时间 <small>{settings.vram_idle_minutes} 分钟</small></span>
                <input
                  aria-label="空闲释放时间（分钟）"
                  type="range"
                  min="5"
                  max="30"
                  step="1"
                  bind:value={settings.vram_idle_minutes}
                />
              </label>
            {/if}

            <p class="field-hint">
              计时从本地引擎空闲（没有排队或运行中的本地生成任务）开始；聊天、播放、浏览曲库不会重置计时。
              {settings.vram_policy === 'release'
                ? '连续生成时会在队列清空后释放，避免反复重载模型。'
                : ''}
            </p>

            <div class="vram-actions">
              <button
                type="button"
                class="reload-button"
                disabled={releasingEngine || saving}
                on:click={() => void releaseEngine()}
              >
                {releasingEngine ? '正在释放…' : '立即释放显存'}
              </button>
              <span class="field-hint">
                当前：{engineState && engineState.local.running ? '引擎运行中' : '引擎未运行'}
              </span>
            </div>
          </fieldset>
        {/if}

        <fieldset disabled={loading || saving}>
          <legend>RunningHub</legend>
          <label>
            <span>Workflow ID <small class="fixed-note">固定，不可修改</small></span>
            <input
              aria-label="RunningHub Workflow ID"
              value={settings.runninghub_workflow_id}
              readonly
              title="工作流 ID 已固定，不能在界面修改"
            />
          </label>
          <label>
            <span>API Key <small class:configured={settings.has_runninghub_key}>{settings.has_runninghub_key ? '已配置' : '未配置'}</small></span>
            <input
              aria-label="RunningHub API Key"
              type="password"
              bind:value={runninghubApiKey}
              autocomplete="new-password"
              placeholder={settings.has_runninghub_key ? '留空保留已保存密钥；输入新值则替换' : '输入 RunningHub API Key'}
            />
          </label>
        </fieldset>

        <fieldset disabled={loading || saving}>
          <legend>OpenAI 兼容大模型</legend>
          <label>
            <span>Base URL</span>
            <input aria-label="OpenAI Base URL" type="url" bind:value={settings.llm_base_url} placeholder="https://example.com/v1" required />
          </label>
          <label>
            <span>模型</span>
            <input aria-label="OpenAI 模型" bind:value={settings.llm_model} placeholder="模型名称" required />
          </label>
          <label>
            <span>API Key <small class:configured={settings.has_llm_key}>{settings.has_llm_key ? '已配置' : '未配置'}</small></span>
            <input
              aria-label="OpenAI API Key"
              type="password"
              bind:value={llmApiKey}
              autocomplete="new-password"
              placeholder={settings.has_llm_key ? '留空保留已保存密钥；输入新值则替换' : '输入大模型 API Key'}
            />
          </label>
        </fieldset>

        <UsageStatsPanel />

        <fieldset disabled={loading || saving}>
          <legend>歌词对齐模型</legend>
          <label>
            <span>识别模型 <small>默认 small</small></span>
            <select aria-label="歌词对齐模型" bind:value={settings.alignment_model_size}>
              <option value="small">small（约 0.5 GB，速度快）</option>
              <option value="medium">medium（约 1.5 GB，识别更准）</option>
              <option value="large-v3">large-v3（约 3 GB，最准但最慢）</option>
            </select>
          </label>
          <p class="field-hint">保存后只下载所选模型，不会提前下载其他模型；切换模型后需等待下载完成才能重新对齐。</p>
        </fieldset>

        {#if errorMessage}<p class="settings-message error" role="alert">{errorMessage}</p>{/if}
        {#if successMessage}<p class="settings-message success" role="status">{successMessage}</p>{/if}
        <div class="save-row">
          <span>未配置服务时，已有本地歌曲仍可正常播放。</span>
          <button type="submit" class="save-button" disabled={loading || saving}>{saving ? '正在保存…' : '保存服务设置'}</button>
        </div>
      </form>

      <DesktopLyricsControls />
    </div>
  </div>
</div>

<style>
  .settings-backdrop { position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; padding: 28px; background: rgba(5,5,8,.76); backdrop-filter: blur(8px); }
  .settings-dialog { width: min(760px, 100%); max-height: calc(100vh - 56px); display: flex; flex-direction: column; overflow: hidden; border: 1px solid #32323b; border-radius: 16px; background: #15151b; box-shadow: 0 28px 90px rgba(0,0,0,.5); }
  .settings-dialog:focus { outline: none; }
  .dialog-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 20px; padding: 24px 26px 19px; border-bottom: 1px solid var(--line); }
  .dialog-heading h2 { margin: 0; font-size: 22px; }
  .dialog-heading p, .section-heading p { margin: 8px 0 0; color: #777781; font-size: 10px; line-height: 1.6; }
  .close-button { width: 30px; height: 30px; padding: 0; border: 1px solid var(--line); border-radius: 7px; color: #9999a3; background: transparent; font-size: 22px; line-height: 1; cursor: pointer; }
  .settings-scroll { min-height: 0; display: grid; gap: 22px; overflow-y: auto; padding: 22px 26px 26px; scrollbar-width: thin; scrollbar-color: #383842 transparent; }
  .service-settings { display: grid; gap: 16px; }
  .section-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
  h3 { margin: 0; color: #dedde4; font-size: 14px; }
  fieldset { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 13px 16px; margin: 0; padding: 15px; border: 1px solid rgba(255,255,255,.075); border-radius: 10px; }
  fieldset:first-of-type label:first-of-type { grid-column: 1 / -1; }
  legend { padding: 0 7px; color: var(--accent-soft); font-size: 11px; }
  label { min-width: 0; display: grid; gap: 7px; color: #9999a3; font-size: 10px; }
  label > span { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  small { padding: 2px 6px; border-radius: 4px; color: #8b7277; background: rgba(180,100,110,.07); font-size: 8px; }
  small.configured { color: var(--accent-soft); background: rgba(var(--accent-rgb), .07); }
  small.fixed-note { color: #8b8b95; background: rgba(255,255,255,.05); }
  input:not([type='range']):not([type='color']):not([type='checkbox']) { width: 100%; min-width: 0; height: 35px; padding: 0 10px; border: 1px solid #303038; border-radius: 7px; outline: 0; color: #d8d8df; background: #1c1c22; font-size: 11px; }
  input:focus, select:focus { border-color: rgba(var(--accent-rgb), .42); }
  input:disabled, select:disabled { opacity: .55; }
  input[readonly] { color: #a9a9b3; background: #191920; cursor: default; }
  select { width: 100%; min-width: 0; height: 35px; padding: 0 10px; border: 1px solid #303038; border-radius: 7px; outline: 0; color: #d8d8df; background: #1c1c22; font-size: 11px; }
  .field-hint { grid-column: 1 / -1; margin: 0; color: #777781; font-size: 9px; line-height: 1.6; }
  .hardware-blocked { color: #d99595; }
  .engine-choice { grid-column: 1 / -1; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .vram-choices { grid-column: 1 / -1; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
  .vram-slider { grid-column: 1 / -1; }
  .vram-slider input[type='range'] { width: 100%; accent-color: var(--accent); }
  .vram-actions { grid-column: 1 / -1; display: flex; align-items: center; gap: 12px; }
  .vram-actions .field-hint { grid-column: auto; }
  .engine-option { display: grid; gap: 4px; padding: 11px 12px; border: 1px solid #303038; border-radius: 8px; color: #9a9aa4; background: #1a1a20; text-align: left; cursor: pointer; }
  .engine-option strong { color: #c9c9d2; font-size: 11px; font-weight: 600; }
  .engine-option small { padding: 0; color: #777781; background: transparent; font-size: 9px; line-height: 1.5; }
  .engine-option.active { border-color: rgba(var(--accent-rgb), .5); background: rgba(var(--accent-rgb), .08); }
  .engine-option.active strong { color: var(--accent); }
  .engine-status { grid-column: 1 / -1; display: grid; gap: 8px; padding-top: 4px; }
  .variant-picker { grid-column: 1 / -1; }
  .download-bar { height: 6px; overflow: hidden; border-radius: 999px; background: #26262e; }
  .download-bar i { display: block; height: 100%; border-radius: inherit; background: var(--accent); transition: width .3s ease; }
  @media (max-width: 620px) { .engine-choice, .vram-choices { grid-template-columns: 1fr; } }
  .reload-button { flex: 0 0 auto; padding: 5px 9px; border: 1px solid var(--line); border-radius: 6px; color: #8e8e98; background: transparent; font-size: 9px; cursor: pointer; }
  .settings-message { margin: 0; padding: 9px 11px; border-radius: 7px; font-size: 10px; line-height: 1.6; }
  .security-warning { margin: 0; padding: 9px 11px; border: 1px solid rgba(224,176,96,.35); border-radius: 7px; color: #e0b060; background: rgba(224,176,96,.08); font-size: 10px; line-height: 1.6; }
  .settings-message.error { color: #d99595; background: rgba(200,90,90,.08); }
  .settings-message.success { color: var(--accent-soft); background: rgba(var(--accent-rgb), .07); }
  .save-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .save-row > span { color: #666670; font-size: 9px; line-height: 1.6; }
  .save-button { flex: 0 0 auto; padding: 9px 15px; border: 0; border-radius: 7px; color: var(--accent-contrast); background: var(--accent); font-size: 10px; font-weight: 600; cursor: pointer; }
  button:disabled { opacity: .45; cursor: default; }
  button:focus-visible, input:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  @media (max-width: 620px) { fieldset { grid-template-columns: 1fr; } fieldset:first-of-type label:first-of-type { grid-column: auto; } }
</style>
