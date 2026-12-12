<script lang="ts">
  import { afterUpdate, onDestroy, onMount } from 'svelte';
  import {
    cancelGenerationBatch,
    clearConversationMemory,
    fetchConversation,
    fetchConversationMemory,
    fetchConversationSummaries,
    fetchGenerationJobs,
    streamAssistantChat,
    submitGenerationBatch,
    submitGenerationProposal,
  } from './assistantApi.ts';
  import { createStreamGuard } from './streamGuard.ts';
  import JobLogPanel from './JobLogPanel.svelte';
  import { describeToolState, type ToolDisplayState } from './toolViewState.ts';
  import { alignmentNotices, createLatestRequestSlot } from './playerStore.ts';
  import type {
    AssistantConversation,
    AssistantEventCallback,
    AssistantMemoryFact,
    AssistantSseEvent,
    AssistantToolName,
    GenerationJob,
    GenerationProposal,
  } from './types.ts';

  export let backendUrl = '';
  export let onAssistantEvent: AssistantEventCallback = () => {};
  export let syncConversationId: string | null = null;
  export let serviceOnline = false;
  export let onConversationChanged: (id: string | null) => void = () => {};

  interface ToolView {
    id: string;
    tool: AssistantToolName;
    status: 'running' | 'complete' | 'error';
    detail: string;
    jobId: string | null;
    output?: unknown;
    errorDetail?: string;
    state?: string;
    proposal?: GenerationProposal | null;
    submitted?: boolean;
    submitting?: boolean;
    superseded?: boolean;
    batched?: boolean;
  }

  interface BatchItem {
    toolId: string;
    messageId: string;
    proposal: GenerationProposal;
  }

  interface MessageView {
    id: string;
    role: 'user' | 'assistant';
    content: string;
    request_id?: string;
    created_at: string;
    streaming: boolean;
    tools: ToolView[];
    /** 消息末尾的可点击下一步建议，仅当前会话内有效 */
    suggestions?: string[];
  }

  const memoryLabels: Record<string, string> = {
    language: '语言',
    genre: '曲风',
    vocal_gender: '人声',
    energy: '能量/BPM',
    duration: '常用时长',
    avoid: '避免',
  };

  const toolLabels: Record<AssistantToolName, string> = {    generate_music: '音乐生成',
    get_status: '查询任务',
    cancel_generation: '取消生成',
    play_song: '播放歌曲',
    stop_playback: '停止播放',
    get_song_info: '读取歌曲信息',
    retry_lyrics_alignment: '重新对齐歌词',
    get_song_lrc: '读取歌词文件',
    update_song_lrc: '修改歌词文件',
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
  // 用户向上翻看历史时不要被新内容强行拉回底部
  let stickToBottom = true;
  let showScrollButton = false;
  let activeController: AbortController | null = null;
  let restoreController: AbortController | null = null;
  const streamGuard = createStreamGuard();
  // 已加入批次但尚未提交的提案快照；刷新页面后不保留
  let batchItems: BatchItem[] = [];
  let batchSubmitting = false;
  let batchError = '';
  let cancellingBatchId = '';
  // 批次面板默认展开，可收起为一行，避免长列表持续挤压对话区
  let batchExpanded = true;
  let memoryFacts: AssistantMemoryFact[] = [];
  let memoryOpen = false;
  let memoryBusy = false;
  let memoryError = '';

  // 距底部不足 48px 视为仍在跟随最新消息，否则保持用户当前滚动位置
  function handleMessageScroll(): void {
    if (!messageList) return;
    const distance = messageList.scrollHeight - messageList.scrollTop - messageList.clientHeight;
    stickToBottom = distance < 48;
    // 稍微向上滚动后再显示按钮，避免边界抖动
    showScrollButton = distance > 96;
  }

  function scrollToLatest(): void {
    if (!messageList) return;
    stickToBottom = true;
    showScrollButton = false;
    messageList.scrollTop = messageList.scrollHeight;
  }

  function cancelActiveStream(): void {
    streamGuard.cancel();
    activeController?.abort();
    activeController = null;
    busy = false;
  }
  let _jobsRefreshPromise: Promise<void> | null = null;
  let _panelActive = false;
  const jobsRefreshSlot = createLatestRequestSlot();

  async function refreshJobsNow(force = false): Promise<void> {
    if (!_panelActive) return;
    // 先判断复用，避免等待（或中断）一个已经在跑的请求
    if (_jobsRefreshPromise && !force) {
      await _jobsRefreshPromise;
      return;
    }
    const controller = jobsRefreshSlot.begin();
    const timeoutId = window.setTimeout(() => controller.abort(), 3000);
    const task = (async () => {
      try {
        const refreshed = await fetchGenerationJobs(backendUrl, controller.signal);
        if (_panelActive && !controller.signal.aborted) {
          // 保留全部任务，历史对话里的任务卡才能按最新状态显示
          jobs = refreshed.sort(
            (left, right) => Date.parse(right.created_at) - Date.parse(left.created_at),
          );
        }
      } catch (err) {
        if (!(err instanceof DOMException && err.name === 'AbortError')) {
          console.warn('[ChatPanel] 任务列表刷新失败', err);
        }
      } finally {
        window.clearTimeout(timeoutId);
        // 只有当前请求能清空指针：旧请求的 finally 不能中断新请求
        if (jobsRefreshSlot.settle(controller)) _jobsRefreshPromise = null;
      }
    })();
    _jobsRefreshPromise = task;
    await task;
  }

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
    const singleJob = body.job && typeof body.job === 'object' ? body.job as Record<string, unknown> : null;
    const multiJobs = Array.isArray(body.jobs) && body.jobs.length > 0 ? body.jobs : null;
    // 单个 job 优先，其次 jobs[0]（get_status / cancel_generation 多任务返回）
    const primary = singleJob ?? (multiJobs ? multiJobs[0] as Record<string, unknown> : null);
    if (primary) {
      const msg = primary.status_message;
      if (typeof msg === 'string' && msg) return msg;
    }
    const note = body.note;
    if (typeof note === 'string' && note) return note;
    return '';
  }

  function outputJobId(output: unknown): string | null {
    if (!output || typeof output !== 'object') return null;
    const body = output as Record<string, unknown>;
    const singleJob = body.job && typeof body.job === 'object' ? body.job as Record<string, unknown> : null;
    const multiJobs = Array.isArray(body.jobs) && body.jobs.length > 0 ? body.jobs : null;
    const primary = singleJob ?? (multiJobs ? multiJobs[0] as Record<string, unknown> : null);
    if (!primary) return null;
    const id = primary.id;
    return typeof id === 'string' ? id : null;
  }

  function outputState(output: unknown): string | undefined {
    if (!output || typeof output !== 'object') return undefined;
    const state = (output as Record<string, unknown>).state;
    return typeof state === 'string' ? state : undefined;
  }

  function outputProposal(output: unknown): GenerationProposal | null {
    if (!output || typeof output !== 'object') return null;
    const proposal = (output as Record<string, unknown>).proposal;
    if (!proposal || typeof proposal !== 'object') return null;
    return proposal as GenerationProposal;
  }

  // jobs 必须作为参数传入模板表达式，Svelte 才能跟踪到任务状态变化并重绘卡片
  function toolViewState(tool: ToolView, jobList: GenerationJob[]): ToolDisplayState {
    const liveJob = tool.jobId ? jobList.find((job) => job.id === tool.jobId) ?? null : null;
    return describeToolState({
      tool: tool.tool,
      status: tool.status,
      output: tool.output,
      errorDetail: tool.errorDetail,
      legacyDetail: tool.detail,
      legacyJobId: tool.jobId,
      liveJob,
    });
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
        // 对话流结束后立即拉一次最新任务状态，确保 tool 行最终同步。
        void refreshJobsNow(true);
        break;
      case 'suggestions':
        ensureAssistant(event.message_id);
        updateAssistant(event.message_id, (message) => ({
          ...message,
          suggestions: event.items,
        }));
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
                  output: event.output,
                  state: outputState(event.output),
                  proposal: outputProposal(event.output),
                  errorDetail: undefined,
                }
              : tool,
          ),
        }));
        // 工具执行完毕后立即拉一次最新状态，后端轮询可能已把状态推进到 failed/succeeded。
        void refreshJobsNow(true);
        break;
      case 'tool.error':
        updateAssistant(currentAssistantId, (message) => ({
          ...message,
          tools: message.tools.map((tool) =>
            tool.id === event.tool_call_id
              ? {
                  ...tool,
                  status: 'error',
                  detail: event.error,
                  errorDetail: event.error,
                  output: event.output,
                  state: outputState(event.output),
                  jobId: outputJobId(event.output),
                }
              : tool,
          ),
        }));
        errorMessage = event.error;
        void refreshJobsNow(true);
        break;
      case 'generation.updated':
        jobs = [event.job, ...jobs.filter((job) => job.id !== event.job.id)]
          .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at))
          .slice(0, 10);
        // SSE 推送的 job 可能是登记时的旧状态（running），立即拉一次后端真实状态覆盖。
        void refreshJobsNow(true);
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

  function hydrateMessages(storedMessages: AssistantConversation['messages']): MessageView[] {
    return storedMessages.map((message) => ({
      ...message,
      streaming: false,
      tools: Array.isArray(message.tools)
        ? message.tools
            .filter(
              (t): t is typeof t & { tool: AssistantToolName; tool_call_id: string; status: 'complete' | 'error'; detail: string; job_id: string | null } =>
                typeof t === 'object' &&
                t !== null &&
                typeof (t as any).tool === 'string' &&
                typeof (t as any).tool_call_id === 'string' &&
                ['complete', 'error'].includes((t as any).status) &&
                typeof (t as any).detail === 'string' &&
                ((t as any).job_id === null || typeof (t as any).job_id === 'string'),
            )
            .map((t) => ({
              id: t.tool_call_id,
              tool: t.tool,
              status: t.status,
              detail: t.detail,
              jobId: t.job_id,
              state: t.state,
              proposal: t.proposal ?? null,
              submitted: Boolean(t.job_id && t.proposal == null),
            }))
        : [],
    }));
  }

  async function loadConversation(id: string): Promise<void> {
    cancelActiveStream();
    restoreController?.abort();
    const controller = new AbortController();
    restoreController = controller;
    loading = true;
    errorMessage = '';
    try {
      const stored = await fetchConversation(id, backendUrl, controller.signal);
      // 清空/切换会 abort 本轮读取，迟到的响应不能把已删除的会话重新写回界面
      if (controller.signal.aborted) return;
      conversationId = stored.id;
      messages = hydrateMessages(stored.messages);
      stickToBottom = true;
      showScrollButton = false;
      void loadMemory(stored.id);
      onConversationChanged(stored.id);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage = error instanceof Error ? error.message : '会话读取失败';
      }
    } finally {
      if (restoreController === controller) {
        loading = false;
        restoreController = null;
      }
    }
  }

  async function restoreLatest(): Promise<void> {
    restoreController?.abort();
    restoreController = new AbortController();
    loading = true;
    errorMessage = '';
    try {
      const summaries = await fetchConversationSummaries(backendUrl, restoreController.signal);
      if (summaries.length > 0) {
        await loadConversation(summaries[0].id);
      }
    } catch (error) {
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage = error instanceof Error ? error.message : '会话读取失败';
      }
    } finally {
      loading = false;
    }
  }

  // 启动早期后端未就绪会导致会话读取失败；服务转为在线后自动重试一次
  let _serviceWasOnline = false;
  $: if (serviceOnline && !_serviceWasOnline) {
    _serviceWasOnline = true;
    if (!busy && !conversationId && messages.length === 0) {
      errorMessage = '';
      void restoreLatest();
    }
  } else if (!serviceOnline && _serviceWasOnline) {
    _serviceWasOnline = false;
  }

  // 监听外部 syncConversationId 变化 → 切换到对应会话
  let _lastSyncId: string | null = null;
  let _syncInFlight = false;
  let _syncToken = 0;
  $: if (syncConversationId !== null && syncConversationId !== _lastSyncId) {
    if (syncConversationId === conversationId) {
      // 会话已经就位，本轮同步完成后再更新标记
      _lastSyncId = syncConversationId;
    } else if (!_syncInFlight) {
      const target = syncConversationId;
      const token = ++_syncToken;
      _syncInFlight = true;
      void loadConversation(target).finally(() => {
        // 已被更新的一轮同步取代时，不再改写标记或在途状态
        if (token !== _syncToken) return;
        _syncInFlight = false;
        // 整轮读取结束后再更新标记，不用“先清空”来触发副作用
        if (syncConversationId === target) _lastSyncId = target;
      });
    }
  }

  // 外部明确要求清空（null）→ 先取消在途流式请求，再无条件回到新对话空状态（不受 busy 阻止）。
  // _lastSyncId 在处理完成后更新，避免提前置空导致响应式块不再触发。
  $: if (syncConversationId === null && _lastSyncId !== null) {
    cancelActiveStream();
    restoreController?.abort();
    restoreController = null;
    _syncToken += 1;
    _syncInFlight = false;
    loading = false;
    conversationId = null;
    currentAssistantId = '';
    messages = [];
    jobs = [];
    batchItems = [];
    batchError = '';
    stickToBottom = true;
    showScrollButton = false;
    errorMessage = '';
    draft = '';
    _lastSyncId = null;
  }

  let composer: HTMLTextAreaElement;

  /** 供歌曲列表引用歌曲时把歌名与 ID 追加到输入框，不自动发送。 */
  export function insertContext(text: string): void {
    const value = text.trim();
    if (!value) return;
    draft = draft.trim() ? `${draft.trim()} ${value}` : value;
    composer?.focus();
    composer?.setSelectionRange(draft.length, draft.length);
  }

  function dismissAlignmentNotice(songId: string): void {
    alignmentNotices.update((list) => list.filter((notice) => notice.song_id !== songId));
  }

  function requestId(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    return `turn-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  /** 用户发起新一轮对话时，把尚未点击的旧提案标记为失效，避免误点旧参数。 */
  function supersedePendingProposals(): void {
    messages = messages.map((message) => ({
      ...message,
      tools: message.tools.map((tool) =>
        tool.proposal && !tool.submitted ? { ...tool, superseded: true } : tool,
      ),
    }));
  }

  /** 用户点击「开始生成」：调用提交端点真正登记任务，并回写本地工具卡片状态。 */
  async function submitProposal(toolId: string): Promise<void> {
    const message = messages.find((item) => item.tools.some((tool) => tool.id === toolId));
    const tool = message?.tools.find((item) => item.id === toolId);
    if (!message || !tool?.proposal || tool.submitted || tool.submitting || tool.superseded) return;
    updateAssistant(message.id, (item) => ({
      ...item,
      tools: item.tools.map((t) => (t.id === toolId ? { ...t, submitting: true } : t)),
    }));
    try {
      const job = await submitGenerationProposal(tool.proposal, {
        override: backendUrl,
        conversationId: conversationId,
        toolCallId: toolId,
      });
      updateAssistant(message.id, (item) => ({
        ...item,
        tools: item.tools.map((t) =>
          t.id === toolId
            ? {
                ...t,
                submitted: true,
                submitting: false,
                superseded: false,
                jobId: job.id,
                proposal: null,
                state: job.status,
                output: {
                  ok: true,
                  state: job.status,
                  job: {
                    id: job.id,
                    status: job.status,
                    status_message: job.status_message,
                    title: job.request.title,
                    song_title: job.request.title,
                  },
                },
              }
            : t,
        ),
      }));
      void refreshJobsNow(true);
    } catch (error) {
      updateAssistant(message.id, (item) => ({
        ...item,
        tools: item.tools.map((t) =>
          t.id === toolId
            ? {
                ...t,
                submitting: false,
                errorDetail: error instanceof Error ? error.message : '提交失败',
              }
            : t,
        ),
      }));
      errorMessage = error instanceof Error ? error.message : '生成任务提交失败';
    }
  }

  /** 加入批次只保存提案快照，不创建任务。 */
  function addToBatch(toolId: string): void {
    const message = messages.find((item) => item.tools.some((tool) => tool.id === toolId));
    const tool = message?.tools.find((item) => item.id === toolId);
    if (!message || !tool?.proposal || tool.submitted || tool.superseded || tool.batched) return;
    if (batchItems.length === 0) batchExpanded = true;
    batchItems = [
      ...batchItems,
      { toolId, messageId: message.id, proposal: tool.proposal },
    ];
    updateAssistant(message.id, (item) => ({
      ...item,
      tools: item.tools.map((t) => (t.id === toolId ? { ...t, batched: true } : t)),
    }));
  }

  function removeFromBatch(toolId: string): void {
    const target = batchItems.find((item) => item.toolId === toolId);
    if (!target) return;
    batchItems = batchItems.filter((item) => item.toolId !== toolId);
    updateAssistant(target.messageId, (item) => ({
      ...item,
      tools: item.tools.map((t) => (t.id === toolId ? { ...t, batched: false } : t)),
    }));
  }

  function clearBatch(): void {
    const ids = new Set(batchItems.map((item) => item.toolId));
    messages = messages.map((message) => ({
      ...message,
      tools: message.tools.map((tool) => (ids.has(tool.id) ? { ...tool, batched: false } : tool)),
    }));
    batchItems = [];
    batchError = '';
  }

  /** 一次性提交批次内全部提案；成功后把对应工具卡标记为已登记。 */
  async function submitBatch(): Promise<void> {
    if (batchSubmitting || batchItems.length === 0) return;
    batchSubmitting = true;
    batchError = '';
    const submittingItems = [...batchItems];
    try {
      const result = await submitGenerationBatch(
        requestId(),
        submittingItems.map((item) => ({
          proposal: item.proposal,
          conversationId,
          toolCallId: item.toolId,
        })),
        { override: backendUrl },
      );
      const jobsByTool = new Map<string, GenerationJob>();
      for (const item of result.items) {
        if (item.tool_call_id) jobsByTool.set(item.tool_call_id, item.job);
      }
      messages = messages.map((message) => ({
        ...message,
        tools: message.tools.map((tool) => {
          const job = jobsByTool.get(tool.id);
          if (!job) return tool;
          return {
            ...tool,
            submitted: true,
            submitting: false,
            superseded: false,
            batched: false,
            jobId: job.id,
            proposal: null,
            state: job.status,
            output: {
              ok: true,
              state: job.status,
              job: {
                id: job.id,
                status: job.status,
                status_message: job.status_message,
                title: job.request.title,
                song_title: job.request.title,
              },
            },
          };
        }),
      }));
      batchItems = [];
      void refreshJobsNow(true);
    } catch (error) {
      batchError = error instanceof Error ? error.message : '批量提交失败';
    } finally {
      batchSubmitting = false;
    }
  }

  async function cancelBatch(batchId: string): Promise<void> {
    if (cancellingBatchId) return;
    cancellingBatchId = batchId;
    try {
      await cancelGenerationBatch(batchId, { override: backendUrl });
      await refreshJobsNow(true);
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : '取消批次失败';
    } finally {
      cancellingBatchId = '';
    }
  }

  /** 从任务列表按 batch_id 归并，取最近 3 个批次展示进度。 */
  function recentBatches(): Array<{ id: string; jobs: GenerationJob[] }> {
    const grouped = new Map<string, GenerationJob[]>();
    for (const job of jobs) {
      if (!job.batch_id) continue;
      const list = grouped.get(job.batch_id);
      if (list) list.push(job);
      else grouped.set(job.batch_id, [job]);
    }
    return [...grouped.entries()]
      .map(([id, list]) => ({
        id,
        jobs: [...list].sort(
          (left, right) => (left.batch_index ?? 0) - (right.batch_index ?? 0),
        ),
      }))
      .sort(
        (left, right) =>
          Date.parse(right.jobs[0].created_at) - Date.parse(left.jobs[0].created_at),
      )
      .slice(0, 3);
  }

  function batchStatusLabel(job: GenerationJob): string {
    const labels: Record<string, string> = {
      queued: '排队中',
      submitting: '提交中',
      running: '生成中',
      succeeded: '已完成',
      failed: '失败',
      download_failed: '下载失败',
      cancelled: '已取消',
      unknown: '状态未知',
    };
    return labels[job.status] ?? job.status;
  }


  async function sendFollowUp(messageId: string, text: string): Promise<void> {
    if (busy) return;
    // 点过之后收起当前建议，避免同一句被重复发送
    updateAssistant(messageId, (message) => ({ ...message, suggestions: [] }));
    draft = text;
    await send();
  }

  async function send(): Promise<void> {
    const text = draft.trim();
    if (!text || busy) return;
    draft = '';
    errorMessage = '';
    supersedePendingProposals();
    messages = [...messages, localMessage('user', text, `user-${requestId()}`)];
    // 主动发送新消息时恢复跟随最新内容
    stickToBottom = true;
    showScrollButton = false;
    busy = true;
    activeController = new AbortController();
    const turn = streamGuard.begin();
    const conversationAtStart = conversationId;
    const handleEvent = async (event: AssistantSseEvent): Promise<void> => {
      if (!streamGuard.isCurrent(turn)) return;
      await processEvent(event);
    };
    try {
      const id = await streamAssistantChat(
        {
          message: text,
          conversation_id: conversationId,
          request_id: requestId(),
        },
        handleEvent,
        backendUrl,
        activeController.signal,
      );
      // 回写前确认本轮仍是当前活动会话：外部清空/删除会先 cancelActiveStream 让令牌失效，
      // 此时丢弃回写并保持空态，避免把已删除的会话 id 写回父级。
      if (
        id &&
        streamGuard.isCurrent(turn) &&
        !_syncInFlight &&
        conversationId === conversationAtStart
      ) {
        conversationId = id;
        void loadMemory(id);
        onConversationChanged(id);
      }
    } catch (error) {
      // 会话已切换或本轮已取消时，不再把旧流的错误写进新会话
      if (!streamGuard.isCurrent(turn)) return;
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage = error instanceof Error ? error.message : '助手请求失败';
      }
    } finally {
      if (streamGuard.isCurrent(turn)) {
        if (currentAssistantId) {
          updateAssistant(currentAssistantId, (message) => ({ ...message, streaming: false }));
        }
        busy = false;
        activeController = null;
      }
    }
  }

  async function loadMemory(id: string | null = conversationId): Promise<void> {
    if (!id) {
      memoryFacts = [];
      return;
    }
    try {
      const memory = await fetchConversationMemory(id, { override: backendUrl });
      if (id !== conversationId) return;
      memoryFacts = memory.facts || [];
    } catch {
      if (id === conversationId) memoryFacts = [];
    }
  }

  function toggleMemory(): void {
    memoryOpen = !memoryOpen;
    if (memoryOpen) void loadMemory();
  }

  async function clearMemory(): Promise<void> {
    if (!conversationId || memoryBusy) return;
    memoryBusy = true;
    memoryError = '';
    try {
      await clearConversationMemory(conversationId, { override: backendUrl });
      memoryFacts = [];
      memoryOpen = false;
    } catch (error) {
      memoryError = error instanceof Error ? error.message : '清除记忆失败';
    } finally {
      memoryBusy = false;
    }
  }

  function newConversation(): void {
    if (busy) return;
    conversationId = null;
    currentAssistantId = '';
    messages = [];
    jobs = [];
    batchItems = [];
    batchError = '';
    showScrollButton = false;
    errorMessage = '';
    draft = '';
    memoryFacts = [];
    memoryOpen = false;
    memoryError = '';
    // 通知父级清空当前会话，并触发历史列表刷新，让上一轮对话立即可见
    onConversationChanged(null);
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void send();
    }
  }

  onMount(() => {
    _panelActive = true;
    void restoreLatest();
    void refreshJobsNow();
    const interval = window.setInterval(() => void refreshJobsNow(), 2000);
    return () => {
      _panelActive = false;
      window.clearInterval(interval);
      jobsRefreshSlot.abort();
    };
  });

  onDestroy(() => {
    streamGuard.cancel();
    activeController?.abort();
    restoreController?.abort();
  });

  afterUpdate(() => {
    if (messageList && stickToBottom) messageList.scrollTop = messageList.scrollHeight;
  });
</script>

<div class="chat-panel chat-panel-root">
  <div class="chat-heading">
    <div>
      <span class="chat-eyebrow">AI CREATIVE PARTNER</span>
      <h1>创作助手</h1>
    </div>
    <div class="chat-heading-actions">
      {#if conversationId}
        <button type="button" class="memory-toggle" on:click={toggleMemory}>
          记忆{memoryFacts.length ? ` (${memoryFacts.length})` : ''}
        </button>
      {/if}
      <button type="button" class="new-chat" disabled={busy} on:click={newConversation}>新对话</button>
    </div>
  </div>

  {#if memoryOpen}
    <div class="memory-panel" role="dialog" aria-label="会话偏好记忆">
      <div class="memory-head">
        <strong>会话偏好</strong>
        <div>
          <button type="button" disabled={memoryBusy || memoryFacts.length === 0} on:click={clearMemory}>
            清除
          </button>
          <button type="button" aria-label="关闭记忆面板" on:click={() => (memoryOpen = false)}>×</button>
        </div>
      </div>
      {#if memoryError}
        <p class="memory-error">{memoryError}</p>
      {:else if memoryFacts.length === 0}
        <p class="memory-empty">还没有长期偏好。说“以后都用中文女声”这类明确要求才会记住。</p>
      {:else}
        <ul>
          {#each memoryFacts as fact (fact.key)}
            <li><span>{memoryLabels[fact.key] || fact.key}</span>{fact.value}</li>
          {/each}
        </ul>
      {/if}
    </div>
  {/if}

  {#if $alignmentNotices.length > 0}
    <div class="alignment-notices" role="status" aria-live="polite">
      {#each $alignmentNotices as notice (notice.song_id)}
        <div class="alignment-notice">
          <strong>《{notice.title}》歌词对齐未达标</strong>
          <p>{notice.message}</p>
          <button
            type="button"
            aria-label={`关闭《${notice.title}》歌词提示`}
            on:click={() => dismissAlignmentNotice(notice.song_id)}
          >×</button>
        </div>
      {/each}
    </div>
  {/if}

  <div class="messages-area">
    <div
      class="chat-messages"
      bind:this={messageList}
      aria-label="助手对话"
      aria-live="polite"
      on:scroll={handleMessageScroll}
    >
    {#if loading}
      <div class="chat-empty"><p>正在读取本机会话…</p></div>
    {:else if messages.length === 0}
      <div class="chat-empty welcome">
        <span class="welcome-mark" aria-hidden="true">Y</span>
        <h2>从一句灵感开始</h2>
        <p>一个画面、一种心情，或一段想唱的话。<br />先聊创作方案；明确说“生成”后我会给出参数，点「开始生成」才会提交任务。</p>
        <div class="suggestions">
          <span>写一首关于深夜归途的流行歌</span>
          <span>把这段回忆变成温柔的民谣</span>
          <span>来一场充满未来感的电子派对</span>
        </div>
      </div>
    {/if}

    {#each messages as message (message.id)}
      <article class:user={message.role === 'user'} class:assistant={message.role === 'assistant'}>
        <span class="message-role" style="display:none">{message.role === 'user' ? '你' : '创作助手'}</span>
        {#if message.content}
          <div class="message-bubble">{message.content}{#if message.streaming}<span class="cursor">▍</span>{/if}</div>
        {:else if message.streaming}
          <div class="message-bubble thinking">正在思考…</div>
        {/if}
        {#if message.tools.length > 0}
          <div class="tool-list">
            {#each message.tools as tool (tool.id)}
              {@const view = toolViewState(tool, jobs)}
              <div
                class="tool-row"
                class:tool-error={view.tone === 'failure'}
                class:tool-pending={view.tone === 'pending'}
              >
                <span class="tool-status">{view.label}</span>
                <strong>{toolLabels[tool.tool]}</strong>
                {#if view.jobId}
                  <p class="tool-job">
                    任务 <code>{view.jobId}</code>
                    {#if view.jobStatusLabel}<span> · {view.jobStatusLabel}</span>{/if}
                    {#if view.jobTitle}<span> · 《{view.jobTitle}》</span>{/if}
                  </p>
                {/if}
                {#if view.detail && view.detail !== view.label}<p>{view.detail}</p>{/if}
                {#if view.hint}<p class="tool-hint">提示：{view.hint}</p>{/if}
                {#if view.confirmWords.length > 0}
                  <p class="tool-confirm">可用确认词：{view.confirmWords.join('、')}</p>
                {/if}
                {#if view.jobId && tool.tool === 'generate_music'}
                  <JobLogPanel {backendUrl} jobId={view.jobId} active={view.tone === 'running'} />
                {/if}
                {#if tool.proposal && !tool.submitted}
                  <div class="proposal-card" class:proposal-superseded={tool.superseded}>
                    <dl class="proposal-summary">
                      {#if tool.proposal.summary.title}
                        <div><dt>歌名</dt><dd>《{tool.proposal.summary.title}》</dd></div>
                      {/if}
                      {#if tool.proposal.summary.style}
                        <div><dt>风格</dt><dd>{tool.proposal.summary.style}</dd></div>
                      {/if}
                      {#if tool.proposal.summary.lyrics_lines != null}
                        <div><dt>歌词</dt><dd>{tool.proposal.summary.lyrics_lines} 行</dd></div>
                      {/if}
                      {#if tool.proposal.summary.duration_seconds != null}
                        <div><dt>时长</dt><dd>{tool.proposal.summary.duration_seconds} 秒</dd></div>
                      {/if}
                      {#if tool.proposal.summary.bpm != null}
                        <div><dt>BPM</dt><dd>{tool.proposal.summary.bpm}</dd></div>
                      {/if}
                    </dl>
                    <div class="proposal-actions">
                      <button
                        type="button"
                        class="proposal-submit"
                        disabled={tool.submitting || tool.superseded || tool.batched}
                        on:click={() => void submitProposal(tool.id)}
                      >
                        {#if tool.submitting}提交中…{:else if tool.superseded}对话已更新{:else}开始生成{/if}
                      </button>
                      <button
                        type="button"
                        class="proposal-batch"
                        disabled={tool.submitting || tool.superseded || tool.batched}
                        on:click={() => addToBatch(tool.id)}
                      >
                        {tool.batched ? '已加入批次' : '加入批次'}
                      </button>
                    </div>
                    {#if tool.errorDetail}
                      <p class="proposal-error">{tool.errorDetail}</p>
                    {/if}
                  </div>
                {/if}
              </div>
            {/each}
          </div>
        {/if}

        {#if message.role === 'assistant' && !message.streaming && message.suggestions?.length}
          <div class="follow-ups">
            {#each message.suggestions as suggestion (suggestion)}
              <button
                type="button"
                disabled={busy}
                on:click={() => void sendFollowUp(message.id, suggestion)}
              >{suggestion}</button>
            {/each}
          </div>
        {/if}
      </article>
    {/each}
    </div>

    {#if showScrollButton}
      <button
        type="button"
        class="scroll-bottom"
        title="回到最新对话"
        aria-label="回到最新对话"
        on:click={scrollToLatest}
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m6 9 6 6 6-6" /></svg>
      </button>
    {/if}
  </div>

  {#if errorMessage}
    <div class="chat-error" role="alert">{errorMessage}</div>
  {/if}

  {#if batchItems.length > 0}
    <section class="batch-panel" aria-label="待生成批次">
      <header class="batch-head">
        <button
          type="button"
          class="batch-toggle"
          aria-expanded={batchExpanded}
          on:click={() => (batchExpanded = !batchExpanded)}
        >
          <span class="batch-chevron">{batchExpanded ? '▾' : '▸'}</span>
          <strong>待生成批次 · {batchItems.length} 首</strong>
        </button>
        <span>{batchExpanded ? '按加入顺序串行生成；提交前不会创建任务' : '点击展开核对'}</span>
      </header>
      {#if batchExpanded}
        <ul class="batch-list">
          {#each batchItems as item (item.toolId)}
            <li class="batch-item">
              <div class="batch-item-main">
                <div class="batch-item-title">
                  <strong>《{item.proposal.summary.title || '未命名'}》</strong>
                  <span>{item.proposal.summary.lyrics_lines ?? 0} 行 · {item.proposal.summary.duration_seconds ?? '—'} 秒</span>
                </div>
                <span class="batch-item-style" title={item.proposal.summary.style || '未指定风格'}>
                  {item.proposal.summary.style || '未指定风格'}
                </span>
              </div>
              <button
                type="button"
                class="batch-remove"
                aria-label={`从批次移除《${item.proposal.summary.title || '未命名'}》`}
                disabled={batchSubmitting}
                on:click={() => removeFromBatch(item.toolId)}
              >×</button>
            </li>
          {/each}
        </ul>
        {#if batchError}
          <p class="batch-error">{batchError}</p>
        {/if}
        <div class="batch-actions">
          <button type="button" class="batch-clear" disabled={batchSubmitting} on:click={clearBatch}>清空</button>
          <button
            type="button"
            class="proposal-submit"
            disabled={batchSubmitting}
            on:click={() => void submitBatch()}
          >
            {batchSubmitting ? '正在提交…' : `全部加入队列（${batchItems.length}）`}
          </button>
        </div>
      {/if}
    </section>
  {/if}

  {#if recentBatches().length > 0}
    <section class="batch-panel batch-progress" aria-label="批次进度">
      {#each recentBatches() as batch (batch.id)}
        {@const done = batch.jobs.filter((job) => job.status === 'succeeded').length}
        {@const queued = batch.jobs.filter((job) => job.status === 'queued').length}
        {@const running = batch.jobs.filter((job) => job.status === 'running' || job.status === 'submitting').length}
        {@const failed = batch.jobs.filter((job) => ['failed', 'download_failed', 'cancelled', 'unknown'].includes(job.status)).length}
        <div class="batch-progress-row">
          <div class="batch-progress-head">
            <strong>批次 {batch.id.slice(-6)}</strong>
            <span>{done}/{batch.jobs.length} 完成 · 排队 {queued} · 运行 {running} · 失败 {failed}</span>
          </div>
          <ul class="batch-progress-list">
            {#each batch.jobs as job (job.id)}
              <li>
                <span>{job.batch_index != null ? job.batch_index + 1 : '—'}. 《{job.request.title}》</span>
                <span>{batchStatusLabel(job)}</span>
              </li>
            {/each}
          </ul>
          {#if queued > 0}
            <button
              type="button"
              class="batch-clear"
              disabled={cancellingBatchId === batch.id}
              on:click={() => void cancelBatch(batch.id)}
            >
              {cancellingBatchId === batch.id ? '正在取消…' : `取消未开始项（${queued}）`}
            </button>
          {/if}
        </div>
      {/each}
    </section>
  {/if}

  <form class="chat-composer" on:submit|preventDefault={() => void send()}>
    <textarea
      aria-label="创作对话"
      bind:this={composer}
      bind:value={draft}
      on:keydown={handleKeydown}
      disabled={busy}
      maxlength="20000"
      rows="3"
      placeholder="描述你的音乐灵感；明确说“生成 / 开始 / 来一版”后，确认参数并点「开始生成」或「加入批次」…"
    ></textarea>
    <div class="composer-footer">
      <span><i></i> 本机 YuE2 / RunningHub 双引擎</span>
      <button type="submit" class="send-message" disabled={busy || !draft.trim()} aria-label="发送消息">
        {#if busy}
          <span class="sending"></span>
        {:else}
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m5 12 14-7-4 14-3-6-7-1Z" /><path d="m12 13 7-8" /></svg>
        {/if}
      </button>
    </div>
  </form>
  <p class="composer-note">普通讨论不会生成；可逐首点「开始生成」，或加入批次后一次提交（串行执行）</p>
</div>

<style>
  .chat-panel { height: 100%; min-height: 0; display: flex; flex-direction: column; }
  .chat-heading { display: flex; align-items: center; justify-content: space-between; flex: 0 0 auto; }
  .chat-eyebrow { display: block; margin-bottom: 7px; color: #686872; font-size: 9px; font-weight: 600; letter-spacing: 2px; }
  h1 { margin: 0; font-size: 22px; letter-spacing: -0.5px; }
  h2, p { margin-top: 0; }
  .new-chat { padding: 6px 10px; border: 1px solid var(--line); border-radius: 7px; color: #9a9aa4; font-size: 10px; background: rgba(255,255,255,.018); cursor: pointer; }
  .new-chat:hover:not(:disabled) { color: var(--accent); border-color: rgba(var(--accent-rgb), .25); }
  .new-chat:disabled { opacity: .45; cursor: default; }
  .chat-heading-actions { display: flex; align-items: center; gap: 6px; }
  .memory-toggle { padding: 6px 10px; border: 1px solid var(--line); border-radius: 7px; color: #9a9aa4; font-size: 10px; background: rgba(255,255,255,.018); cursor: pointer; }
  .memory-toggle:hover { color: var(--accent); border-color: rgba(var(--accent-rgb), .25); }
  .memory-panel { flex: 0 0 auto; margin-top: 10px; padding: 10px 12px; border: 1px solid #33333c; border-radius: 9px; background: rgba(255,255,255,.025); font-size: 11px; color: #b8b8c2; }
  .memory-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; }
  .memory-head div { display: flex; gap: 4px; }
  .memory-head button { padding: 2px 7px; border: 1px solid #3a3a42; border-radius: 6px; color: #9a9aa4; background: transparent; font-size: 10px; cursor: pointer; }
  .memory-head button:disabled { opacity: .4; cursor: default; }
  .memory-panel ul { margin: 0; padding: 0; list-style: none; display: grid; gap: 4px; }
  .memory-panel li { display: flex; gap: 8px; }
  .memory-panel li span { min-width: 58px; color: #777782; }
  .memory-empty, .memory-error { margin: 0; color: #8a8a94; }
  .memory-error { color: #e08a8a; }
  .messages-area { position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column; }
  .chat-messages { flex: 1; min-height: 0; overflow-y: auto; margin: 15px -6px 12px 0; padding: 4px 10px 4px 0; scrollbar-width: thin; scrollbar-color: #34343d transparent; }
  .scroll-bottom { position: absolute; left: 50%; bottom: 22px; z-index: 2; display: grid; place-items: center; width: 30px; height: 30px; padding: 0; border: 1px solid #3a3a42; border-radius: 50%; color: #c2c2cc; background: #1a1a1f; box-shadow: 0 6px 18px rgba(0, 0, 0, .45); cursor: pointer; transform: translateX(-50%); animation: scroll-bottom-in .16s ease-out; transition: color .15s ease, border-color .15s ease, background .15s ease; }
  .scroll-bottom:hover { color: #fff; border-color: rgba(var(--accent-rgb), .55); background: #222228; }
  .scroll-bottom:focus-visible { outline: 2px solid rgba(var(--accent-rgb), .6); outline-offset: 2px; }
  .scroll-bottom svg { width: 15px; height: 15px; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
  @keyframes scroll-bottom-in {
    from { opacity: 0; transform: translate(-50%, 6px); }
    to { opacity: 1; transform: translate(-50%, 0); }
  }
  .alignment-notices { flex: 0 0 auto; display: grid; gap: 6px; margin-top: 12px; }
  .alignment-notice { position: relative; padding: 9px 30px 9px 11px; border: 1px solid rgba(214, 170, 80, 0.28); border-radius: 9px; color: #d9c48b; background: rgba(214, 170, 80, 0.07); font-size: 10px; line-height: 1.55; }
  .alignment-notice strong { display: block; margin-bottom: 2px; color: #e8d49a; font-size: 10px; }
  .alignment-notice p { margin: 0; }
  .alignment-notice button { position: absolute; top: 4px; right: 4px; width: 22px; height: 22px; border: 0; border-radius: 5px; color: #8d8164; background: transparent; font-size: 14px; line-height: 1; cursor: pointer; }
  .alignment-notice button:hover { color: #e8d49a; background: rgba(255, 255, 255, 0.06); }
  .chat-empty { min-height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; color: #71717b; text-align: center; }
  .welcome-mark { width: 48px; height: 48px; display: grid; place-items: center; margin-bottom: 17px; border: 1px solid rgba(var(--accent-rgb), .18); border-radius: 15px; color: var(--accent); font-weight: 700; background: rgba(var(--accent-rgb), .05); }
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
  .user .message-bubble { border-color: rgba(var(--accent-rgb), .22); border-radius: 12px 4px 12px 12px; color: #dedee3; background: rgba(var(--accent-rgb), .11); }
  .message-bubble.thinking { color: #777781; }
  .cursor { color: var(--accent); animation: blink 1s steps(1) infinite; }
  .tool-list { display: grid; gap: 6px; margin-top: 7px; }
  .tool-row { display: grid; grid-template-columns: auto 1fr; gap: 3px 8px; padding: 8px 10px; border-left: 2px solid rgba(var(--accent-rgb), .38); color: #92928f; background: rgba(var(--accent-rgb), .025); }
  .tool-row strong { color: #aaaab2; font-size: 10px; font-weight: 500; }
  .tool-row p { grid-column: 1 / -1; margin: 2px 0 0; color: #777781; font-size: 10px; line-height: 1.6; white-space: pre-wrap; }
  .tool-status { color: var(--accent-soft); font-size: 9px; }
  .tool-row .tool-job { color: #8b8b95; overflow-wrap: anywhere; }
  .tool-row .tool-job code { color: var(--accent-soft); font-size: 10px; }
  .tool-row .tool-hint { color: #9b9b7c; }
  .tool-row .tool-confirm { color: #d9c48b; }
  .tool-row.tool-error { border-left-color: #a76870; background: rgba(167,104,112,.04); }
  .tool-row.tool-error .tool-status, .tool-row.tool-error p { color: #bc8188; }
  .tool-row.tool-error .tool-hint { color: #d09aa1; }
  .tool-row.tool-pending { border-left-color: rgba(214, 170, 80, .55); background: rgba(214, 170, 80, .05); }
  .tool-row.tool-pending .tool-status { color: #d9c48b; }
  .proposal-card { grid-column: 1 / -1; margin-top: 7px; padding: 9px 10px; border: 1px solid rgba(214, 170, 80, .28); border-radius: 9px; background: rgba(214, 170, 80, .05); }
  .proposal-card.proposal-superseded { opacity: .55; border-color: rgba(255,255,255,.08); background: rgba(255,255,255,.015); }
  .proposal-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 5px 14px; margin: 0 0 9px; }
  .proposal-summary > div { display: flex; flex-direction: column; gap: 1px; }
  .proposal-summary dt { color: #7a7a6a; font-size: 9px; }
  .proposal-summary dd { margin: 0; color: #cfcbbf; font-size: 10px; line-height: 1.5; overflow-wrap: anywhere; }
  .proposal-submit { padding: 7px 16px; border: 0; border-radius: 8px; color: var(--accent-contrast); background: var(--accent); font-size: 11px; font-weight: 600; cursor: pointer; }
  .proposal-submit:disabled { color: #8a8a92; background: #2b2b32; cursor: default; }
  .proposal-actions { display: flex; flex-wrap: wrap; gap: 7px; }
  .proposal-batch { padding: 7px 14px; border: 1px solid rgba(214, 170, 80, .45); border-radius: 8px; color: #d9c48b; background: rgba(214, 170, 80, .08); font-size: 11px; font-weight: 500; cursor: pointer; }
  .proposal-batch:hover:not(:disabled) { border-color: rgba(214, 170, 80, .75); background: rgba(214, 170, 80, .15); }
  .proposal-batch:disabled { color: #74747c; border-color: rgba(255,255,255,.08); background: rgba(255,255,255,.02); cursor: default; }
  .proposal-error { margin: 7px 0 0; color: #c88d94; font-size: 10px; line-height: 1.5; }
  .follow-ups { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 3px; }
  .follow-ups button { padding: 6px 11px; border: 1px solid rgba(255, 255, 255, .1); border-radius: 999px; color: #b9b9c4; background: rgba(255, 255, 255, .03); font-size: 11px; line-height: 1.4; text-align: left; cursor: pointer; transition: border-color .16s ease, color .16s ease, background .16s ease; }
  .follow-ups button:hover:not(:disabled) { border-color: var(--accent, #d6aa50); color: #e6d6ae; background: rgba(214, 170, 80, .08); }
  .follow-ups button:disabled { color: #6e6e77; border-color: rgba(255, 255, 255, .06); cursor: default; }
  .batch-panel { flex: 0 0 auto; min-height: 0; margin-bottom: 8px; padding: 9px 11px; border: 1px solid rgba(214, 170, 80, .24); border-radius: 10px; background: rgba(214, 170, 80, .04); }
  .batch-progress { max-height: 240px; overflow-y: auto; overscroll-behavior: contain; }
  .batch-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 3px 10px; margin-bottom: 7px; }
  .batch-toggle { display: inline-flex; align-items: center; gap: 5px; padding: 0; border: 0; color: inherit; background: transparent; cursor: pointer; }
  .batch-chevron { width: 8px; color: #8d8164; font-size: 9px; }
  .batch-head strong { color: #d9c48b; font-size: 10px; font-weight: 600; }
  .batch-head span { color: #77776a; font-size: 9px; }
  .batch-list, .batch-progress-list { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; }
  .batch-list { max-height: 190px; overflow-y: auto; overscroll-behavior: contain; }
  .batch-list::-webkit-scrollbar, .batch-progress::-webkit-scrollbar { width: 6px; }
  .batch-list::-webkit-scrollbar-thumb, .batch-progress::-webkit-scrollbar-thumb { border-radius: 3px; background: rgba(214, 170, 80, .25); }
  .batch-list::-webkit-scrollbar-track, .batch-progress::-webkit-scrollbar-track { background: transparent; }
  .batch-item { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; padding: 6px 8px; border-radius: 7px; background: rgba(255,255,255,.025); }
  .batch-item-main { display: flex; flex: 1 1 auto; flex-direction: column; gap: 2px; min-width: 0; }
  .batch-item-title { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 2px 10px; }
  .batch-item-title strong { color: #cfcbbf; font-size: 10px; font-weight: 500; }
  .batch-item-title span { color: #85857a; font-size: 9px; white-space: nowrap; }
  .batch-item-style { overflow: hidden; color: #77776a; font-size: 9px; line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
  .batch-remove { flex: 0 0 auto; width: 20px; height: 20px; padding: 0; border: 0; border-radius: 5px; color: #8d8164; background: transparent; font-size: 13px; line-height: 1; cursor: pointer; }
  .batch-remove:hover:not(:disabled) { color: #e8d49a; background: rgba(255,255,255,.06); }
  .batch-remove:disabled { opacity: .4; cursor: default; }
  .batch-error { margin: 7px 0 0; color: #c88d94; font-size: 10px; line-height: 1.5; }
  .batch-actions { display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 8px; }
  .batch-clear { padding: 6px 11px; border: 1px solid rgba(255,255,255,.1); border-radius: 7px; color: #9a9aa4; background: transparent; font-size: 10px; cursor: pointer; }
  .batch-clear:hover:not(:disabled) { color: #dedde3; border-color: rgba(255,255,255,.2); }
  .batch-clear:disabled { opacity: .45; cursor: default; }
  .batch-progress-row { padding: 6px 0; border-top: 1px solid rgba(255,255,255,.05); }
  .batch-progress-row:first-child { border-top: 0; padding-top: 0; }
  .batch-progress-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 3px 10px; margin-bottom: 4px; }
  .batch-progress-head strong { color: #cfcbbf; font-size: 10px; font-weight: 500; }
  .batch-progress-head span { color: #77776a; font-size: 9px; }
  .batch-progress-list li { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; color: #85857a; font-size: 9px; line-height: 1.5; }
  .batch-progress-list li span:first-child { min-width: 0; overflow-wrap: anywhere; }
  .batch-progress-list li span:last-child { flex: 0 0 auto; color: #a09a80; }
  .chat-error { flex: 0 0 auto; margin-bottom: 8px; padding: 8px 10px; border: 1px solid rgba(188,129,136,.16); border-radius: 7px; color: #c88d94; font-size: 10px; line-height: 1.5; background: rgba(188,129,136,.05); }
  .chat-composer { flex: 0 0 auto; padding: 12px 13px 10px; border: 1px solid #303038; border-radius: 13px; background: #1b1b21; box-shadow: 0 8px 28px rgba(0,0,0,.14); }
  textarea { width: 100%; resize: none; border: 0; outline: 0; color: #ddd; background: transparent; font-size: 12px; line-height: 1.6; }
  textarea::placeholder { color: #666670; opacity: 1; }
  textarea:disabled { cursor: default; }
  .composer-footer { display: flex; align-items: center; justify-content: space-between; }
  .composer-footer > span { display: flex; align-items: center; gap: 6px; color: #62626c; font-size: 9px; }
  .composer-footer i { width: 5px; height: 5px; border-radius: 50%; background: var(--accent-soft); }
  .send-message { width: 29px; height: 29px; display: grid; place-items: center; padding: 0; border: 0; border-radius: 8px; color: var(--accent-contrast); background: var(--accent); cursor: pointer; }
  .send-message:disabled { color: #6f6f78; background: #2b2b32; cursor: default; }
  .send-message svg { width: 15px; height: 15px; }
  .sending { width: 12px; height: 12px; border: 2px solid #6f6f78; border-top-color: transparent; border-radius: 50%; animation: spin .8s linear infinite; }
  .composer-note { flex: 0 0 auto; margin: 9px 0 0; color: #51515a; font-size: 9px; text-align: center; }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes blink { 50% { opacity: 0; } }
</style>
