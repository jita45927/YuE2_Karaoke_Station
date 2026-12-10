import { isAbortError, normalizeNetworkError } from './apiErrors.ts';
import { getBackendUrl, JSON_HEADERS, responseError } from './playerApi.ts';
import type {
  AssistantChatRequest,
  AssistantConversation,
  AssistantConversationSummary,
  AssistantMemory,
  AssistantSseEvent,
  GenerationBatchResult,
  GenerationJob,
  GenerationProposal,
} from './types.ts';

async function baseUrl(override?: string): Promise<string> {
  const selected = override?.trim() || (await getBackendUrl());
  return selected.replace(/\/$/, '');
}

async function backendFetch(url: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init);
  } catch (error) {
    if (isAbortError(error)) throw error;
    // 启动早期后端 sidecar 尚未就绪时，fetch 只会抛 Failed to fetch
    throw normalizeNetworkError(error);
  }
}

export async function fetchGenerationJobs(  override?: string,
  signal?: AbortSignal,
): Promise<GenerationJob[]> {
  const response = await backendFetch(`${await baseUrl(override)}/api/generation/jobs`, { signal });
  if (!response.ok) throw await responseError(response, '任务状态读取失败');
  return (await response.json()) as GenerationJob[];
}

export async function submitGenerationProposal(
  proposal: GenerationProposal,
  options?: { override?: string; conversationId?: string | null; toolCallId?: string | null },
): Promise<GenerationJob> {
  const response = await backendFetch(`${await baseUrl(options?.override)}/api/assistant/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      proposal,
      conversation_id: options?.conversationId ?? null,
      tool_call_id: options?.toolCallId ?? null,
    }),
  });
  if (!response.ok) throw await responseError(response, '生成任务提交失败');
  return (await response.json()) as GenerationJob;
}

export async function submitGenerationBatch(
  batchId: string,
  items: Array<{
    proposal: GenerationProposal;
    conversationId?: string | null;
    toolCallId?: string | null;
  }>,
  options?: { override?: string },
): Promise<GenerationBatchResult> {
  const response = await backendFetch(`${await baseUrl(options?.override)}/api/generation/batches`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      batch_id: batchId,
      items: items.map((item) => ({
        proposal: item.proposal,
        conversation_id: item.conversationId ?? null,
        tool_call_id: item.toolCallId ?? null,
      })),
    }),
  });
  if (!response.ok) throw await responseError(response, '批量生成任务提交失败');
  return (await response.json()) as GenerationBatchResult;
}

export async function cancelGenerationBatch(
  batchId: string,
  options?: { override?: string },
): Promise<{ batch_id: string; jobs: GenerationJob[] }> {
  const response = await backendFetch(
    `${await baseUrl(options?.override)}/api/generation/batches/${encodeURIComponent(batchId)}/cancel`,
    { method: 'POST', headers: JSON_HEADERS },
  );
  if (!response.ok) throw await responseError(response, '取消批次失败');
  return (await response.json()) as { batch_id: string; jobs: GenerationJob[] };
}

export async function fetchConversationSummaries(
  override?: string,
  signal?: AbortSignal,
): Promise<AssistantConversationSummary[]> {
  const response = await backendFetch(`${await baseUrl(override)}/api/assistant/conversations`, { signal });
  if (!response.ok) throw await responseError(response, '会话读取失败，请确认本机服务已启动');
  const body = (await response.json()) as { conversations?: AssistantConversationSummary[] };
  return Array.isArray(body.conversations) ? body.conversations : [];
}

export async function fetchConversation(
  conversationId: string,
  override?: string,
  signal?: AbortSignal,
): Promise<AssistantConversation> {
  const response = await backendFetch(
    `${await baseUrl(override)}/api/assistant/conversations/${encodeURIComponent(conversationId)}`,
    { signal },
  );
  if (!response.ok) throw await responseError(response, '会话读取失败');
  return (await response.json()) as AssistantConversation;
}

export async function createConversation(
  title = '',
  override?: string,
): Promise<AssistantConversation> {
  const response = await backendFetch(`${await baseUrl(override)}/api/assistant/conversations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  });
  if (!response.ok) throw await responseError(response, '创建会话失败');
  return (await response.json()) as AssistantConversation;
}

export async function deleteConversation(
  conversationId: string,
  override?: string,
): Promise<{ ok: boolean; id: string }> {
  const response = await backendFetch(
    `${await baseUrl(override)}/api/assistant/conversations/${encodeURIComponent(conversationId)}`,
    { method: 'DELETE', headers: JSON_HEADERS },
  );
  if (!response.ok) throw await responseError(response, '删除会话失败');
  return (await response.json()) as { ok: boolean; id: string };
}

export async function deleteAllConversations(
  override?: string,
): Promise<{ ok: boolean; deleted: number }> {
  const response = await backendFetch(`${await baseUrl(override)}/api/assistant/conversations`, {
    method: 'DELETE',
    headers: JSON_HEADERS,
  });
  if (!response.ok) throw await responseError(response, '清空会话失败');
  return (await response.json()) as { ok: boolean; deleted: number };
}

function decodeEventBlock(block: string): AssistantSseEvent | null {
  let eventName = '';
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith('event:')) eventName = line.slice(6).trim();
    if (line.startsWith('data:')) data.push(line.slice(5).trimStart());
  }
  if (data.length === 0) return null;
  const text = data.join('\n');
  if (text === '[DONE]') return null;
  try {
    const payload = JSON.parse(text) as Record<string, unknown>;
    if (typeof payload.type === 'string') return payload as unknown as AssistantSseEvent;
    if (eventName) return { type: eventName, ...payload } as AssistantSseEvent;
  } catch {
    return null;
  }
  return null;
}

export const ASSISTANT_STREAM_INCOMPLETE_MESSAGE =
  '助手回复未完整接收，连接可能已中断，请重试';

export async function streamAssistantChat(
  request: AssistantChatRequest,
  onEvent: (event: AssistantSseEvent) => void | Promise<void>,
  override?: string,
  signal?: AbortSignal,
): Promise<string> {
  const response = await backendFetch(`${await baseUrl(override)}/api/assistant/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(request),
    signal,
  });
  if (!response.ok) throw await responseError(response, '助手请求失败，请稍后重试');
  if (!response.body) throw new Error('当前环境不支持流式对话');

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let terminalEventReceived = false;
  const flushBlock = async (block: string) => {
    const event = decodeEventBlock(block);
    if (!event) return;
    // message.complete 或 error 都代表后端已明确结束本轮回答
    if (event.type === 'message.complete' || event.type === 'error') {
      terminalEventReceived = true;
    }
    await onEvent(event);
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replace(/\r\n/g, '\n');
      let boundary = buffer.indexOf('\n\n');
      while (boundary >= 0) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        await flushBlock(block);
        boundary = buffer.indexOf('\n\n');
      }
      if (done) break;
    }
    if (buffer.trim()) await flushBlock(buffer);
  } finally {
    try {
      await reader.cancel();
    } catch {
      // 流已结束或已断开时取消 reader 失败无需处理
    }
  }

  if (!terminalEventReceived) throw new Error(ASSISTANT_STREAM_INCOMPLETE_MESSAGE);
  return response.headers.get('x-conversation-id') || request.conversation_id || '';
}

export async function fetchConversationMemory(
  conversationId: string,
  options?: { override?: string; signal?: AbortSignal },
): Promise<AssistantMemory> {
  const response = await backendFetch(
    `${await baseUrl(options?.override)}/api/assistant/conversations/${encodeURIComponent(conversationId)}/memory`,
    { signal: options?.signal },
  );
  if (!response.ok) throw await responseError(response, '读取会话记忆失败');
  return (await response.json()) as AssistantMemory;
}

export async function clearConversationMemory(
  conversationId: string,
  options?: { override?: string },
): Promise<void> {
  const response = await backendFetch(
    `${await baseUrl(options?.override)}/api/assistant/conversations/${encodeURIComponent(conversationId)}/memory`,
    { method: 'DELETE' },
  );
  if (!response.ok) throw await responseError(response, '清除会话记忆失败');
}
