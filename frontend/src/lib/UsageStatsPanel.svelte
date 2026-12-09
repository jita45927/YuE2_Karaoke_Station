<script lang="ts">
  import { onDestroy } from 'svelte';
  import { isAbortError, normalizeNetworkError } from './apiErrors.ts';
  import { fetchUsageStats } from './playerApi.ts';
  import type { UsagePeriod, UsageStatsResponse } from './types.ts';

  const periods: { value: UsagePeriod; label: string }[] = [
    { value: '3d', label: '近三天' },
    { value: 'week', label: '本周' },
    { value: 'month', label: '近一个月' },
    { value: '3month', label: '近三个月' },
    { value: 'all', label: '全部' },
  ];

  let expanded = false;
  let period: UsagePeriod = 'week';
  let stats: UsageStatsResponse | null = null;
  let loading = false;
  let errorMessage = '';
  let controller: AbortController | null = null;

  function formatNumber(value: number): string {
    return Math.round(Number(value) || 0).toLocaleString('zh-CN');
  }

  function formatDecimal(value: number): string {
    const rounded = Math.round((Number(value) || 0) * 100) / 100;
    return rounded.toLocaleString('zh-CN', { maximumFractionDigits: 2 });
  }

  function formatDuration(seconds: number): string {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return minutes > 0 ? `${minutes} 分 ${rest} 秒` : `${rest} 秒`;
  }

  async function load(target: UsagePeriod = period): Promise<void> {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading = true;
    errorMessage = '';
    try {
      stats = await fetchUsageStats(target, request.signal);
    } catch (error) {
      if (!isAbortError(error)) errorMessage = normalizeNetworkError(error).message;
    } finally {
      if (!request.signal.aborted) loading = false;
    }
  }

  function toggle(): void {
    expanded = !expanded;
    if (expanded && !stats) void load();
  }

  function selectPeriod(value: UsagePeriod): void {
    if (period === value) return;
    period = value;
    if (expanded) void load(value);
  }

  onDestroy(() => controller?.abort());
</script>

<fieldset class="usage-panel">
  <legend>API 用量统计</legend>
  <div class="usage-head">
    <p class="usage-hint">仅统计本功能上线后的新数据；本地生成不计费、不统计。</p>
    <button
      type="button"
      class="usage-toggle"
      aria-expanded={expanded}
      aria-controls="usage-stats-body"
      on:click={toggle}
    >
      {expanded ? '收起' : '查看用量'}
    </button>
  </div>

  {#if expanded}
    <div class="usage-body" id="usage-stats-body">
      <div class="period-row" role="group" aria-label="统计时段">
        {#each periods as item}
          <button
            type="button"
            class:active={period === item.value}
            aria-pressed={period === item.value}
            on:click={() => selectPeriod(item.value)}
          >
            {item.label}
          </button>
        {/each}
      </div>

      {#if errorMessage}
        <p class="usage-message error" role="alert">{errorMessage}</p>
        <button type="button" class="usage-toggle" on:click={() => load()}>重试</button>
      {:else if stats}
        {#if loading}
          <p class="usage-loading">正在统计…</p>
        {/if}
        {#if stats.cloud.tasks === 0 && stats.llm.calls === 0}
          <p class="usage-message">该时段暂无用量记录（仅统计功能上线后的新数据）。</p>
        {:else}
          <div class="usage-cards">
            <div class="usage-card">
              <h4>云端生成（RunningHub）</h4>
              <dl>
                <div><dt>任务数</dt><dd>{formatNumber(stats.cloud.tasks)}</dd></div>
                <div><dt>消耗积分</dt><dd>{formatDecimal(stats.cloud.consume_coins)}</dd></div>
                <div><dt>消耗金额</dt><dd>{formatDecimal(stats.cloud.consume_money)}</dd></div>
                <div><dt>第三方金额</dt><dd>{formatDecimal(stats.cloud.third_party_money)}</dd></div>
                <div><dt>任务耗时</dt><dd>{formatDuration(stats.cloud.task_cost_seconds)}</dd></div>
              </dl>
              {#if stats.cloud.tasks > stats.cloud.tasks_with_usage}
                <p class="usage-note">部分任务未返回计费明细。</p>
              {/if}
            </div>
            <div class="usage-card">
              <h4>创作助手 LLM</h4>
              <dl>
                <div><dt>调用次数</dt><dd>{formatNumber(stats.llm.calls)}</dd></div>
                <div><dt>输入 tokens</dt><dd>{formatNumber(stats.llm.prompt_tokens)}</dd></div>
                <div><dt>输出 tokens</dt><dd>{formatNumber(stats.llm.completion_tokens)}</dd></div>
                <div><dt>总 tokens</dt><dd>{formatNumber(stats.llm.total_tokens)}</dd></div>
              </dl>
              {#if stats.llm.calls > stats.llm.calls_with_usage}
                <p class="usage-note">部分调用未返回 token 明细。</p>
              {/if}
            </div>
          </div>
        {/if}
      {:else if loading}
        <p class="usage-loading">正在统计…</p>
      {/if}
    </div>
  {/if}
</fieldset>

<style>
  .usage-panel {
    display: grid;
    gap: 12px;
    margin: 0;
    padding: 15px;
    border: 1px solid var(--line);
    border-radius: 10px;
  }

  legend {
    padding: 0 7px;
    color: var(--accent-soft);
    font-size: 11px;
  }

  .usage-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .usage-hint {
    margin: 0;
    color: #777781;
    font-size: 9px;
    line-height: 1.6;
  }

  .usage-toggle {
    flex: 0 0 auto;
    padding: 5px 9px;
    border: 1px solid var(--line);
    border-radius: 6px;
    color: #8e8e98;
    background: transparent;
    font-size: 9px;
    cursor: pointer;
  }

  .usage-body {
    display: grid;
    gap: 12px;
  }

  .period-row {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 8px;
  }

  .period-row button {
    padding: 8px 6px;
    border: 1px solid #303038;
    border-radius: 7px;
    color: #9a9aa4;
    background: #1a1a20;
    font-size: 10px;
    cursor: pointer;
  }

  .period-row button.active {
    border-color: rgba(var(--accent-rgb), 0.5);
    color: var(--accent);
    background: rgba(var(--accent-rgb), 0.08);
  }

  .usage-cards {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }

  .usage-card {
    display: grid;
    gap: 8px;
    padding: 12px;
    border: 1px solid #303038;
    border-radius: 8px;
    background: #1a1a20;
  }

  .usage-card h4 {
    margin: 0;
    color: #c9c9d2;
    font-size: 11px;
    font-weight: 600;
  }

  .usage-card dl {
    display: grid;
    gap: 6px;
    margin: 0;
  }

  .usage-card dl > div {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
  }

  .usage-card dt {
    color: #777781;
    font-size: 9px;
  }

  .usage-card dd {
    margin: 0;
    color: #d8d8df;
    font-size: 11px;
    font-variant-numeric: tabular-nums;
  }

  .usage-message,
  .usage-loading,
  .usage-note {
    margin: 0;
    color: #777781;
    font-size: 9px;
    line-height: 1.6;
  }

  .usage-message.error {
    padding: 9px 11px;
    border-radius: 7px;
    color: #d99595;
    background: rgba(200, 90, 90, 0.08);
  }

  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  @media (max-width: 620px) {
    .period-row {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .usage-cards {
      grid-template-columns: 1fr;
    }
  }
</style>
