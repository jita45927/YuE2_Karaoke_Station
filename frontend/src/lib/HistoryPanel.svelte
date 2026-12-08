<script lang="ts">
  import {
    createConversation,
    deleteAllConversations,
    deleteConversation,
    fetchConversationSummaries,
  } from './assistantApi.ts';
  import { createLatestOnly } from './latestOnly.ts';
  import type { AssistantConversationSummary } from './types.ts';

  export let currentId: string | null = null;
  export let revision = 0;
  export let onSelect: (id: string | null) => void = () => {};
  export let onCreate: (id: string) => void = () => {};
  export let onChange: () => void = () => {};

  let summaries: AssistantConversationSummary[] = [];
  let loading = false;
  let error: string | null = null;
  let creating = false;
  const refreshGate = createLatestOnly();

  /** 让在途刷新立即失效，避免删除后旧响应把已删会话“复活”。 */
  function invalidatePendingRefresh(): void {
    refreshGate.next();
    loading = false;
  }

  async function refresh(): Promise<void> {
    const token = refreshGate.next();
    loading = true;
    error = null;
    try {
      const next = await fetchConversationSummaries();
      if (!refreshGate.isLatest(token)) return;
      summaries = next;
    } catch (err) {
      if (!refreshGate.isLatest(token)) return;
      error = err instanceof Error ? err.message : '加载失败';
    } finally {
      if (refreshGate.isLatest(token)) loading = false;
    }
  }

  async function handleNew(): Promise<void> {
    // 连点“新对话”时忽略重复触发，只创建一条会话
    if (creating) return;
    creating = true;
    try {
      const conv = await createConversation();
      const summary: AssistantConversationSummary = {
        id: conv.id,
        title: conv.title,
        created_at: conv.created_at,
        updated_at: conv.updated_at,
        count: Array.isArray(conv.messages) ? conv.messages.length : 0,
      };
      summaries = [summary, ...summaries];
      currentId = conv.id;
      onCreate(conv.id);
      onChange();
    } catch (err) {
      error = err instanceof Error ? err.message : '创建失败';
    } finally {
      creating = false;
    }
  }

  async function handleDelete(id: string, e?: Event): Promise<void> {
    e?.stopPropagation();
    if (!confirm('删除这条历史对话？此操作不可恢复。')) return;
    try {
      await deleteConversation(id);
      // 删除成功即作废在途刷新，旧列表不得覆盖删除结果
      invalidatePendingRefresh();
      summaries = summaries.filter((s) => s.id !== id);
      if (currentId === id) {
        currentId = summaries[0]?.id ?? null;
        onSelect(currentId);
      }
      onChange();
    } catch (err) {
      error = err instanceof Error ? err.message : '删除失败';
    }
  }

  async function handleClearAll(): Promise<void> {
    if (!summaries.length) return;
    if (!confirm(`清空全部 ${summaries.length} 条历史对话？此操作不可恢复。`)) return;
    try {
      await deleteAllConversations();
      summaries = [];
      currentId = null;
      onSelect(null);
      onChange();
    } catch (err) {
      error = err instanceof Error ? err.message : '清空失败';
    }
  }

  // 选中某条历史对话
  function selectConversation(id: string): void {
    currentId = id;
    onSelect(id);
  }

  // 相对时间显示
  function relativeTime(iso: string): string {
    try {
      const date = new Date(iso);
      const diff = (Date.now() - date.getTime()) / 1000;
      if (diff < 60) return '刚刚';
      if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
      if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
      if (diff < 86400 * 7) return `${Math.floor(diff / 86400)} 天前`;
      return date.toLocaleDateString();
    } catch {
      return '';
    }
  }

  let _lastRevision = -1;
  $: if (revision !== _lastRevision) {
    _lastRevision = revision;
    void refresh();
  }
</script>

<div class="history-panel">
  <header class="hp-header">
    <h3>历史对话</h3>
    {#if summaries.length > 0}
      <button
        type="button"
        class="hp-clear"
        title="清空全部历史对话"
        on:click={handleClearAll}
      >
        清空
      </button>
    {/if}
  </header>

  {#if error}
    <div class="hp-error">{error}</div>
  {/if}

  <div class="hp-list">
    {#if loading && summaries.length === 0}
      <div class="hp-empty">加载中...</div>
    {:else if summaries.length === 0}
      <div class="hp-empty">暂无历史对话<br /><small>点下方新建一个</small></div>
    {:else}
      {#each summaries as item (item.id)}
        <div
          class="hp-item"
          class:active={item.id === currentId}
          role="button"
          tabindex="0"
          on:click={() => selectConversation(item.id)}
          on:keydown={(event) => {
            // 删除按钮自身的键盘事件不应同时选中会话
            if ((event.target as HTMLElement | null)?.closest('.hp-item-del')) return;
            if (event.key === 'Enter' || event.key === ' ') {
              event.preventDefault();
              selectConversation(item.id);
            }
          }}
        >
          <div class="hp-item-title">{item.title || '新对话'}</div>
          <div class="hp-item-meta">
            <span class="hp-item-count">{item.count || 0} 条</span>
            <span class="hp-item-time">{relativeTime(item.updated_at)}</span>
          </div>
          <button
            type="button"
            class="hp-item-del"
            title="删除这条"
            aria-label="删除对话"
            on:click={(event) => handleDelete(item.id, event)}
          >
            <svg viewBox="0 0 24 24" fill="none"><path d="M6 7h12M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2m2 0v12a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2V7" /></svg>
          </button>
        </div>
      {/each}
    {/if}
  </div>

  <footer class="hp-footer">
    <button type="button" class="hp-new" on:click={handleNew}>
      <svg viewBox="0 0 24 24" fill="none"><path d="M12 5v14M5 12h14" /></svg>
      新对话
    </button>
  </footer>
</div>

<style>
  .history-panel {
    flex: 0 0 200px !important;
    width: 200px !important;
    min-width: 200px !important;
    max-width: 200px !important;
    display: flex;
    flex-direction: column;
    height: 100%;
    border-right: 1px solid var(--border, #2a2a32);
    background: #141418;
    overflow: hidden;
  }

  .hp-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 14px 16px 10px;
    border-bottom: 1px solid var(--border, #2a2a32);
    flex-shrink: 0;
  }

  .hp-header h3 {
    margin: 0;
    font-size: 12px;
    font-weight: 600;
    color: #c8c8d0;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .hp-clear {
    background: transparent;
    border: 1px solid #3a3a42;
    color: #888;
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 4px;
    cursor: pointer;
  }
  .hp-clear:hover { color: #ff6b6b; border-color: #ff6b6b; }

  .hp-list {
    flex: 1;
    overflow-y: auto;
    padding: 6px;
  }

  .hp-list::-webkit-scrollbar { width: 6px; }
  .hp-list::-webkit-scrollbar-thumb { background: #2a2a32; border-radius: 3px; }

  .hp-empty {
    color: #555;
    font-size: 12px;
    text-align: center;
    padding: 40px 16px;
    line-height: 1.8;
  }
  .hp-empty small { font-size: 11px; color: #444; }

  .hp-error {
    color: #ff6b6b;
    font-size: 12px;
    padding: 8px 16px;
    background: rgba(255, 107, 107, 0.08);
    border-bottom: 1px solid #2a2a32;
    flex-shrink: 0;
  }

  .hp-item {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 3px;
    width: 100%;
    padding: 10px 12px;
    border: none;
    border-radius: 8px;
    background: transparent;
    color: #a0a0a9;
    cursor: pointer;
    text-align: left;
    margin-bottom: 2px;
    transition: background 0.12s;
  }
  .hp-item:hover { background: #1c1c22; color: #d0d0da; }
  .hp-item:focus-visible { outline: 2px solid var(--accent, #e8ff65); outline-offset: 2px; }
  .hp-item.active {
    background: rgba(var(--accent-rgb, 232, 255, 101), 0.08);
    color: var(--accent, #e8ff65);
    border: 1px solid rgba(var(--accent-rgb, 232, 255, 101), 0.2);
  }

  .hp-item-title {
    font-size: 13px;
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    padding-right: 24px;
  }

  .hp-item-meta {
    display: flex;
    gap: 8px;
    font-size: 11px;
    color: #555;
  }
  .hp-item.active .hp-item-meta { color: var(--accent-soft, #889944); }

  .hp-item-del {
    position: absolute;
    right: 8px;
    top: 50%;
    transform: translateY(-50%);
    width: 22px;
    height: 22px;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: #666;
    cursor: pointer;
    display: none;
    align-items: center;
    justify-content: center;
  }
  .hp-item:hover .hp-item-del,
  .hp-item:focus-within .hp-item-del { display: flex; }
  .hp-item-del:hover { background: rgba(255, 107, 107, 0.15); color: #ff6b6b; }
  .hp-item-del:focus-visible { outline: 2px solid var(--accent, #e8ff65); outline-offset: 1px; }
  .hp-item-del svg { width: 12px; height: 12px; }

  .hp-footer {
    padding: 12px;
    border-top: 1px solid var(--border, #2a2a32);
    flex-shrink: 0;
  }

  .hp-new {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    width: 100%;
    padding: 10px;
    border-radius: 8px;
    border: 1px dashed #3a3a42;
    background: #1a1a1f;
    color: #b0b0ba;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.15s;
  }
  .hp-new svg { width: 14px; height: 14px; }
  .hp-new:hover {
    border-color: var(--accent, #e8ff65);
    color: var(--accent, #e8ff65);
    background: rgba(var(--accent-rgb, 232, 255, 101), 0.05);
  }
</style>
