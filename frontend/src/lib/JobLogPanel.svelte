<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import { getBackendUrl } from './playerApi.ts';

  export let backendUrl = '';
  export let jobId = '';
  export let active = false;

  let lines: string[] = [];
  let next = 0;
  let unavailable = false;
  let error = '';
  let fetching = false;
  let timer: ReturnType<typeof setInterval> | null = null;
  let lastJobId = '';
  let wasActive = false;
  let pre: HTMLPreElement | null = null;
  let stickToBottom = true;

  function baseUrl(): string {
    return backendUrl.replace(/\/$/, '');
  }

  async function resolvedBase(): Promise<string> {
    return baseUrl() || (await getBackendUrl()).replace(/\/$/, '');
  }

  async function load(reset = false): Promise<void> {
    if (!jobId || fetching || unavailable) return;
    fetching = true;
    try {
      const query = reset ? 'after=0&limit=400' : `after=${next}&limit=400`;
      const response = await fetch(
        `${await resolvedBase()}/api/generation/jobs/${encodeURIComponent(jobId)}/logs?${query}`,
      );
      if (response.status === 404) {
        unavailable = true;
        return;
      }
      if (!response.ok) throw new Error('日志读取失败');
      const data = (await response.json()) as { lines?: unknown; next?: unknown };
      const incoming = Array.isArray(data.lines)
        ? data.lines.map((item) => String(item))
        : [];
      lines = reset ? incoming : [...lines, ...incoming].slice(-600);
      next = Number(data.next) || lines.length;
      error = '';
      await tick();
      if (pre && stickToBottom) pre.scrollTop = pre.scrollHeight;
    } catch (exception) {
      error = exception instanceof Error ? exception.message : '日志读取失败';
    } finally {
      fetching = false;
    }
  }

  function handleScroll(): void {
    if (!pre) return;
    stickToBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
  }

  function stopTimer(): void {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  function syncPolling(id: string, isActive: boolean): void {
    stopTimer();
    if (id && isActive) {
      timer = setInterval(() => void load(false), 1500);
    } else if (id && wasActive) {
      // 结束时再取一次，确保失败/完成前的最后几行日志能看到
      void load(false);
    }
    wasActive = isActive;
  }

  $: if (jobId !== lastJobId) {
    lastJobId = jobId;
    lines = [];
    next = 0;
    unavailable = false;
    error = '';
    wasActive = false;
    stickToBottom = true;
    void load(true);
  }

  $: syncPolling(jobId, active);

  onDestroy(stopTimer);
</script>

{#if jobId && !unavailable && (lines.length > 0 || active || error)}
  <div class="job-log">
    <div class="job-log-head">
      <span>运行日志</span>
      <span class="job-log-state">{active ? '实时更新' : '已结束'}</span>
    </div>
    <pre bind:this={pre} on:scroll={handleScroll}>{lines.length ? lines.join('\n') : '等待日志…'}</pre>
    {#if error}<p class="job-log-error">{error}</p>{/if}
  </div>
{/if}

<style>
  .job-log {
    margin-top: 8px;
    overflow: hidden;
    border: 1px solid #2a2a32;
    border-radius: 6px;
    background: #111116;
  }
  .job-log-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 8px;
    color: #7d7d88;
    background: #17171d;
    border-bottom: 1px solid #24242b;
    font-size: 9px;
    letter-spacing: 0.04em;
  }
  .job-log-state {
    color: var(--accent);
  }
  pre {
    margin: 0;
    max-height: 160px;
    overflow: auto;
    padding: 7px 8px;
    color: #b9b9c4;
    font-family: ui-monospace, 'Cascadia Code', Consolas, monospace;
    font-size: 10px;
    line-height: 1.55;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .job-log-error {
    margin: 0;
    padding: 4px 8px;
    color: #e08a8a;
    font-size: 9px;
  }
</style>
