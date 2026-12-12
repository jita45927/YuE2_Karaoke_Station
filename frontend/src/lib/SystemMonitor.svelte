<script lang="ts">
  import { onMount } from 'svelte';
  import { fetchSystemStats } from './playerApi.ts';
  import type { SystemStats } from './types.ts';

  const POLL_INTERVAL_MS = 2500;

  interface MetricRow {
    key: 'cpu' | 'memory' | 'vram';
    label: string;
    percent: number | null;
    detail: string;
  }

  let stats: SystemStats | null = null;
  let rows: MetricRow[] = [];
  let controller: AbortController | null = null;

  function formatCapacity(sample: { used_mib?: number; total_mib?: number } | null): string {
    if (!sample || !sample.used_mib || !sample.total_mib) return '';
    return `${(sample.used_mib / 1024).toFixed(1)} / ${(sample.total_mib / 1024).toFixed(1)} GB`;
  }

  $: {
    const cpu = stats?.cpu?.percent ?? null;
    const memory = stats?.memory ?? null;
    const vram = stats?.vram ?? null;
    const memoryDetail = formatCapacity(memory);
    const vramDetail = formatCapacity(vram);
    rows = [
      {
        key: 'cpu',
        label: 'CPU',
        percent: cpu,
        detail: cpu === null ? 'CPU 占用读取中' : `CPU 占用 ${Math.round(cpu)}%`,
      },
      {
        key: 'memory',
        label: '内存',
        percent: memory?.percent ?? null,
        detail: memoryDetail ? `已用 ${memoryDetail}` : '内存占用不可用',
      },
      {
        key: 'vram',
        label: '显存',
        percent: vram?.percent ?? null,
        detail: vramDetail ? `已用 ${vramDetail}` : '未检测到可读取的 NVIDIA 显存',
      },
    ];
  }

  async function refresh(): Promise<void> {
    if (document.hidden) return;
    controller?.abort();
    const next = new AbortController();
    controller = next;
    try {
      const refreshed = await fetchSystemStats(next.signal);
      if (!next.signal.aborted) stats = refreshed;
    } catch (err) {
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        stats = null;
      }
    }
  }

  onMount(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
      controller?.abort();
    };
  });
</script>

<div class="system-monitor" aria-label="本机资源占用">
  {#each rows as row (row.key)}
    <div class="metric" class:unavailable={row.percent === null} title={row.detail}>
      <span class="metric-label">{row.label}</span>
      <div class="metric-track">
        <div
          class="metric-fill"
          class:hot={row.percent !== null && row.percent >= 85}
          style="width: {row.percent ?? 0}%"
        ></div>
      </div>
      <span class="metric-value">{row.percent === null ? '--' : `${Math.round(row.percent)}%`}</span>
    </div>
  {/each}
</div>

<style>
  .system-monitor {
    display: flex;
    flex-direction: column;
    gap: 5px;
    width: 176px;
    min-width: 148px;
    max-width: 100%;
  }
  .metric {
    display: grid;
    grid-template-columns: 26px minmax(40px, 1fr) 32px;
    align-items: center;
    gap: 7px;
  }
  .metric-label {
    color: #7c7c86;
    font-size: 9px;
    letter-spacing: 0.5px;
    white-space: nowrap;
  }
  .metric-track {
    height: 5px;
    overflow: hidden;
    border-radius: 999px;
    background: #2a2a32;
  }
  .metric-fill {
    height: 100%;
    border-radius: inherit;
    background: linear-gradient(90deg, var(--accent-soft), var(--accent));
    transition: width 420ms ease;
  }
  .metric-fill.hot {
    background: #e07171;
  }
  .metric-value {
    color: #9a9aa4;
    font-size: 9px;
    font-variant-numeric: tabular-nums;
    text-align: right;
  }
  .metric.unavailable .metric-fill {
    background: #3d3d47;
  }
  .metric.unavailable .metric-value {
    color: #5f5f68;
  }
</style>
