<script lang="ts">
  import { afterUpdate, onDestroy, onMount } from 'svelte';
  import {
    fetchConversation,
    fetchConversationSummaries,
    fetchGenerationJobs,
    streamAssistantChat,
  } from './assistantApi.ts';
  import type {
    AssistantConversationMessage,
    AssistantEventCallback,
    AssistantSseEvent,
    AssistantToolName,
    GenerationJob,
    GenerationJobStatus,
  } from './types.ts';

  export let backendUrl = '';
  export let onAssistantEvent: AssistantEventCallback = () => {};

  interface ToolView {
    id: string;
    tool: AssistantToolName;
    status: 'running' | 'complete' | 'error';
    detail: string;
    jobId: string | null;
  }

  interface MessageView extends AssistantConversationMessage {
    streaming: boolean;
    tools: ToolView[];
  }

  const toolLabels: Record<AssistantToolName, string> = {
    generate_music: '音乐生成',
    get_status: '查询任务',
    cancel_generation: '取消生成',
    play_song: '播放歌曲',
    stop_playback: '停止播放',
    get_song_info: '读取歌曲信息',
  };

  const jobLabels: Record<GenerationJobStatus, string> = {
    queued: '等待提交',
    submitting: '正在提交',
    running: '云端生成中',
    succeeded: '生成完成',
    failed: '生成失败',
    cancelled: '已取消',
    unknown: '状态待核对',
  };

  let messages: MessageView[] = [];
  let jobs: GenerationJob[] = [];
  let draft = '';
  let conversationId: string | null = null;
  let currentAssistantId = '';
  let busy = false;
  let loading = true;
  let errorMessage = '';
  let messageList: HTMLDivElement;
  let activeController: AbortController | null = null;
  let restoreController: AbortController | null = null;

  function localMessage(role: 'user' | 'assistant', content: string, id: string): MessageView {
    return {
      id,
      role,
      content,
      created_at: new Date().toISOString(),
      streaming: false,
      tools: [],
    };
  }

  function ensureAssistant(messageId: string): void {
    currentAssistantId = messageId;
    if (!messages.some((message) => message.id === messageId)) {
      messages = [...messages, localMessage('assistant', '', messageId)];
    }
  }

  function updateAssistant(messageId: string, update: (message: MessageView) => MessageView): void {
    messages = messages.map((message) => (message.id === messageId ? update(message) : message));
  }

  function outputDetail(output: unknown): string {
    if (!output || typeof output !== 'object') return '';
    const body = output as Record<string, unknown>;
    if (typeof body.note === 'string') return body.note;
    if (body.job && typeof body.job === 'object') {
      const job = body.job as Record<string, unknown>;
      if (typeof job.status_message === 'string') return job.status_message;
    }
    return '';
  }

  function outputJobId(output: unknown): string | null {
    if (!output || typeof output !== 'object') return null;
    const job = (output as Record<string, unknown>).job;
    if (!job || typeof job !== 'object') return null;
    const id = (job as Record<string, unknown>).id;
    return typeof id === 'string' ? id : null;
  }

  function toolJob(tool: ToolView): GenerationJob | undefined {
    return tool.jobId ? jobs.find((job) => job.id === tool.jobId) : undefined;
  }

  function toolStatusLabel(tool: ToolView): string {
    const job = toolJob(tool);
    if (job) return jobLabels[job.status];
    if (tool.status === 'complete') return tool.tool === 'generate_music' ? '已登记' : '已完成';
    return tool.status === 'running' ? '执行中' : '失败';
  }

  function toolStatusDetail(tool: ToolView): string {
    const job = toolJob(tool);
    return job ? job.error || job.status_message || jobLabels[job.status] : tool.detail;
  }

  async function processEvent(event: AssistantSseEvent): Promise<void> {
    switch (event.type) {
      case 'message.start':
        ensureAssistant(event.message_id);
        updateAssistant(event.message_id, (message) => ({ ...message, streaming: true }));
        break;
      case 'message.delta':
        ensureAssistant(event.message_id);
        updateAssistant(event.message_id, (message) => ({
          ...message,
          content: message.content + event.delta,
          streaming: true,
        }));
        break;
      case 'message.complete':
        updateAssistant(event.message_id, (message) => ({ ...message, streaming: false }));
        break;
      case 'tool.start':
        ensureAssistant(currentAssistantId || `assistant-${event.tool_call_id}`);
        updateAssistant(currentAssistantId, (message) => ({
          ...message,
          tools: [
            ...message.tools.filter((tool) => tool.id !== event.tool_call_id),
            { id: event.tool_call_id, tool: event.tool, status: 'running', detail: '', jobId: null },
          ],
        }));
        break;
      case 'tool.complete':
        updateAssistant(currentAssistantId, (message) => ({
          ...message,
          tools: message.tools.map((tool) =>
            tool.id === event.tool_call_id
              ? {
                  ...tool,
                  status: 'complete',
                  detail: outputDetail(event.output),
                  jobId: outputJobId(event.output),
                }
              : tool,
          ),
        }));
        break;
      case 'tool.error':
        updateAssistant(currentAssistantId, (message) => ({
          ...message,
          tools: message.tools.map((tool) =>
            tool.id === event.tool_call_id
              ? { ...tool, status: 'error', detail: event.error }
              : tool,
          ),
        }));
        errorMessage = event.error;
        break;
      case 'generation.updated':
        jobs = [event.job, ...jobs.filter((job) => job.id !== event.job.id)]
          .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at))
          .slice(0, 10);
        break;
      case 'error':
        errorMessage = event.message;
        break;
      case 'song.updated':
      case 'playback':
        break;
    }
    try {
      await onAssistantEvent(event);
    } catch {
      errorMessage = '助手事件已收到，但右侧状态同步失败，请刷新后重试';
    }
  }

  async function restoreLatest(): Promise<void> {
    restoreController = new AbortController();
    try {
      const summaries = await fetchConversationSummaries(backendUrl, restoreController.signal);
      if (summaries.length > 0) {
        const stored = await fetchConversation(summaries[0].id, backendUrl, restoreController.signal);
        conversationId = stored.id;
        messages = stored.messages.map((message) => ({ ...message, streaming: false, tools: [] }));
      }
    } catch (error) {
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage = error instanceof Error ? error.message : '会话读取失败';
      }
    } finally {
      loading = false;
    }
  }

  function requestId(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    return `turn-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  async function send(): Promise<void> {
    const text = draft.trim();
    if (!text || busy) return;
    draft = '';
    errorMessage = '';
    messages = [...messages, localMessage('user', text, `user-${requestId()}`)];
    busy = true;
    activeController = new AbortController();
    try {
      const id = await streamAssistantChat(
        {
          message: text,
          conversation_id: conversationId,
          request_id: requestId(),
        },
        processEvent,
        backendUrl,
        activeController.signal,
      );
      if (id) conversationId = id;
    } catch (error) {
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage = error instanceof Error ? error.message : '助手请求失败';
      }
    } finally {
      if (currentAssistantId) {
        updateAssistant(currentAssistantId, (message) => ({ ...message, streaming: false }));
      }
      busy = false;
      activeController = null;
    }
  }

  function newConversation(): void {
    if (busy) return;
    conversationId = null;
    currentAssistantId = '';
    messages = [];
    jobs = [];
    errorMessage = '';
    draft = '';
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void send();
    }
  }

  onMount(() => {
    let active = true;
    let refreshingJobs = false;
    const refreshJobs = async () => {
      if (!active || refreshingJobs) return;
      refreshingJobs = true;
      try {
        const refreshed = await fetchGenerationJobs(backendUrl);
        if (active) {
          jobs = refreshed
            .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at))
            .slice(0, 10);
        }
      } catch {
        // 保留最后一次真实状态，本机服务恢复后自动继续同步。
      } finally {
        refreshingJobs = false;
      }
    };
    void restoreLatest();
    void refreshJobs();
    const interval = window.setInterval(() => void refreshJobs(), 2000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  });

  onDestroy(() => {
    activeController?.abort();
    restoreController?.abort();
  });

  afterUpdate(() => {
    if (messageList) messageList.scrollTop = messageList.scrollHeight;
  });
</script>

<div class="chat-panel">
  <div class="chat-heading">
    <div>
      <span class="chat-eyebrow">AI CREATIVE PARTNER</span>
      <h1>创作助手</h1>
    </div>
    <button type="button" class="new-chat" disabled={busy} on:click={newConversation}>新对话</button>
  </div>

  <div class="chat-messages" bind:this={messageList} aria-label="助手对话" aria-live="polite">
    {#if loading}
      <div class="chat-empty"><p>正在读取本机会话…</p></div>
    {:else if messages.length === 0}
      <div class="chat-empty welcome">
        <span class="welcome-mark" aria-hidden="true">Y</span>
        <h2>从一句灵感开始</h2>
        <p>一个画面、一种心情，或一段想唱的话。<br />先聊创作方案，明确说“生成”后才会提交 API 任务。</p>
        <div class="suggestions">
          <span>写一首关于深夜归途的流行歌</span>
          <span>把这段回忆变成温柔的民谣</span>
          <span>来一场充满未来感的电子派对</span>
        </div>
      </div>
    {/if}

    {#each messages as message (message.id)}
      <article class:user={message.role === 'user'} class:assistant={message.role === 'assistant'}>
        <span class="message-role">{message.role === 'user' ? '你' : '创作助手'}</span>
        {#if message.content}
          <div class="message-bubble">{message.content}{#if message.streaming}<span class="cursor">▍</span>{/if}</div>
        {:else if message.streaming}
          <div class="message-bubble thinking">正在思考…</div>
        {/if}
        {#if message.tools.length > 0}
          <div class="tool-list">
            {#each message.tools as tool (tool.id)}
              <div class="tool-row" class:tool-error={tool.status === 'error' || toolJob(tool)?.status === 'failed'}>
                <span class="tool-status">{toolStatusLabel(tool)}</span>
                <strong>{toolLabels[tool.tool]}</strong>
                {#if toolStatusDetail(tool)}<p>{toolStatusDetail(tool)}</p>{/if}
              </div>
            {/each}
          </div>
        {/if}
      </article>
    {/each}

    {#if jobs.length > 0}
      <section class="job-section" aria-label="生成任务状态">
        <h3>生成任务</h3>
        {#each jobs as job (job.id)}
          <div class="job-row" class:job-failed={job.status === 'failed'}>
            <div><strong>{job.request.title}</strong><span>{jobLabels[job.status]}</span></div>
            <p>{job.error || job.status_message || jobLabels[job.status]}</p>
            {#if job.progress !== null}<progress max="100" value={job.progress}>{job.progress}%</progress>{/if}
          </div>
        {/each}
      </section>
    {/if}
  </div>

  {#if errorMessage}
    <div class="chat-error" role="alert">{errorMessage}</div>
  {/if}

  <form class="chat-composer" on:submit|preventDefault={() => void send()}>
    <textarea
      aria-label="创作对话"
      bind:value={draft}
      on:keydown={handleKeydown}
      disabled={busy}
      maxlength="20000"
      rows="3"
      placeholder="描述你的音乐灵感；明确说“生成 / 开始 / 来一版”才会提交…"
    ></textarea>
    <div class="composer-footer">
      <span><i></i> 仅 RunningHub API 音乐生成</span>
      <button type="submit" class="send-message" disabled={busy || !draft.trim()} aria-label="发送消息">
        {#if busy}
          <span class="sending"></span>
        {:else}
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m5 12 14-7-4 14-3-6-7-1Z" /><path d="m12 13 7-8" /></svg>
        {/if}
      </button>
    </div>
  </form>
  <p class="composer-note">普通讨论不会生成；每次明确指令只提交一次</p>
</div>

<style>
  .chat-panel { height: 100%; min-height: 0; display: flex; flex-direction: column; }
  .chat-heading { display: flex; align-items: center; justify-content: space-between; flex: 0 0 auto; }
  .chat-eyebrow { display: block; margin-bottom: 7px; color: #686872; font-size: 9px; font-weight: 600; letter-spacing: 2px; }
  h1 { margin: 0; font-size: 22px; letter-spacing: -0.5px; }
  h2, h3, p { margin-top: 0; }
  .new-chat { padding: 6px 10px; border: 1px solid var(--line); border-radius: 7px; color: #9a9aa4; font-size: 10px; background: rgba(255,255,255,.018); cursor: pointer; }
  .new-chat:hover:not(:disabled) { color: var(--accent); border-color: rgba(232,255,101,.25); }
  .new-chat:disabled { opacity: .45; cursor: default; }
  .chat-messages { flex: 1; min-height: 0; overflow-y: auto; margin: 15px -6px 12px 0; padding: 4px 10px 4px 0; scrollbar-width: thin; scrollbar-color: #34343d transparent; }
  .chat-empty { min-height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; color: #71717b; text-align: center; }
  .welcome-mark { width: 48px; height: 48px; display: grid; place-items: center; margin-bottom: 17px; border: 1px solid rgba(232,255,101,.18); border-radius: 15px; color: var(--accent); font-weight: 700; background: rgba(232,255,101,.05); }
  .welcome h2 { margin-bottom: 10px; color: #dedde3; font-size: 20px; font-weight: 600; }
  .welcome p { margin-bottom: 22px; color: #81818b; font-size: 11px; line-height: 1.9; }
  .suggestions { width: min(100%, 355px); display: grid; gap: 7px; }
  .suggestions span { padding: 9px 12px; border: 1px solid rgba(255,255,255,.055); border-radius: 8px; color: #85858f; font-size: 10px; text-align: left; background: rgba(255,255,255,.018); }
  article { margin: 0 0 17px; }
  article.user { padding-left: 30px; }
  article.assistant { padding-right: 15px; }
  .message-role { display: block; margin: 0 0 6px 3px; color: #666670; font-size: 9px; }
  .user .message-role { text-align: right; margin-right: 3px; }
  .message-bubble { padding: 10px 12px; border: 1px solid rgba(255,255,255,.06); border-radius: 4px 12px 12px 12px; color: #c4c4cc; font-size: 12px; line-height: 1.75; white-space: pre-wrap; overflow-wrap: anywhere; background: rgba(255,255,255,.026); }
  .user .message-bubble { border-color: rgba(232,255,101,.1); border-radius: 12px 4px 12px 12px; color: #dedee3; background: rgba(232,255,101,.045); }
  .message-bubble.thinking { color: #777781; }
  .cursor { color: var(--accent); animation: blink 1s steps(1) infinite; }
  .tool-list { display: grid; gap: 6px; margin-top: 7px; }
  .tool-row { display: grid; grid-template-columns: auto 1fr; gap: 3px 8px; padding: 8px 10px; border-left: 2px solid #626c43; color: #92928f; background: rgba(232,255,101,.025); }
  .tool-row strong { color: #aaaab2; font-size: 10px; font-weight: 500; }
  .tool-row p { grid-column: 1 / -1; margin: 2px 0 0; color: #777781; font-size: 10px; line-height: 1.6; white-space: pre-wrap; }
  .tool-status { color: #a8b95a; font-size: 9px; }
  .tool-row.tool-error { border-left-color: #a76870; background: rgba(167,104,112,.04); }
  .tool-row.tool-error .tool-status, .tool-row.tool-error p { color: #bc8188; }
  .job-section { margin: 20px 0 5px; padding-top: 12px; border-top: 1px solid var(--line); }
  .job-section h3 { margin-bottom: 8px; color: #777781; font-size: 10px; font-weight: 500; }
  .job-row { margin-bottom: 7px; padding: 9px 10px; border: 1px solid rgba(255,255,255,.055); border-radius: 8px; background: rgba(255,255,255,.018); }
  .job-row > div { display: flex; justify-content: space-between; gap: 10px; }
  .job-row strong { min-width: 0; overflow: hidden; color: #b8b8c0; font-size: 11px; font-weight: 500; text-overflow: ellipsis; white-space: nowrap; }
  .job-row span { color: #a8b95a; font-size: 9px; white-space: nowrap; }
  .job-row p { margin: 5px 0 0; color: #71717b; font-size: 9px; line-height: 1.5; }
  .job-row.job-failed span, .job-row.job-failed p { color: #bc8188; }
  .job-row progress { width: 100%; height: 3px; margin-top: 7px; accent-color: var(--accent); }
  .chat-error { flex: 0 0 auto; margin-bottom: 8px; padding: 8px 10px; border: 1px solid rgba(188,129,136,.16); border-radius: 7px; color: #c88d94; font-size: 10px; line-height: 1.5; background: rgba(188,129,136,.05); }
  .chat-composer { flex: 0 0 auto; padding: 12px 13px 10px; border: 1px solid #303038; border-radius: 13px; background: #1b1b21; box-shadow: 0 8px 28px rgba(0,0,0,.14); }
  textarea { width: 100%; resize: none; border: 0; outline: 0; color: #ddd; background: transparent; font-size: 12px; line-height: 1.6; }
  textarea::placeholder { color: #666670; opacity: 1; }
  textarea:disabled { cursor: default; }
  .composer-footer { display: flex; align-items: center; justify-content: space-between; }
  .composer-footer > span { display: flex; align-items: center; gap: 6px; color: #62626c; font-size: 9px; }
  .composer-footer i { width: 5px; height: 5px; border-radius: 50%; background: #a8b95a; }
  .send-message { width: 29px; height: 29px; display: grid; place-items: center; padding: 0; border: 0; border-radius: 8px; color: #24251d; background: var(--accent); cursor: pointer; }
  .send-message:disabled { color: #6f6f78; background: #2b2b32; cursor: default; }
  .send-message svg { width: 15px; height: 15px; }
  .sending { width: 12px; height: 12px; border: 2px solid #6f6f78; border-top-color: transparent; border-radius: 50%; animation: spin .8s linear infinite; }
  .composer-note { flex: 0 0 auto; margin: 9px 0 0; color: #51515a; font-size: 9px; text-align: center; }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes blink { 50% { opacity: 0; } }
</style>
