import test from 'node:test';
import assert from 'node:assert/strict';

import {
  ASSISTANT_STREAM_INCOMPLETE_MESSAGE,
  streamAssistantChat,
} from './assistantApi.ts';

const encoder = new TextEncoder();

function mockFetch(chunks) {
  const original = globalThis.fetch;
  globalThis.fetch = async () =>
    new Response(
      new ReadableStream({
        start(controller) {
          for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
          controller.close();
        },
      }),
      {
        status: 200,
        headers: {
          'Content-Type': 'text/event-stream',
          'x-conversation-id': 'conv-1',
        },
      },
    );
  return () => {
    globalThis.fetch = original;
  };
}

function request(requestId) {
  return { message: '你好', conversation_id: null, request_id: requestId };
}

test('完整流收到 message.complete 后返回会话 id', async () => {
  const restore = mockFetch([
    'event: message.start\ndata: {"type":"message.start","message_id":"m1"}\n\n',
    'data: {"type":"message.delta","message_id":"m1","delta":"你好"}\n\n',
    'data: {"type":"message.complete","message_id":"m1"}\n\n',
  ]);
  const events = [];
  try {
    const id = await streamAssistantChat(
      request('r1'),
      (event) => {
        events.push(event.type);
      },
      'http://127.0.0.1:9999',
    );
    assert.equal(id, 'conv-1');
    assert.deepEqual(events, ['message.start', 'message.delta', 'message.complete']);
  } finally {
    restore();
  }
});

test('缺少 message.complete 的截断流抛出可重试错误', async () => {
  const restore = mockFetch([
    'data: {"type":"message.delta","message_id":"m1","delta":"半句"}\n\n',
  ]);
  const events = [];
  try {
    await assert.rejects(
      () =>
        streamAssistantChat(
          request('r2'),
          (event) => {
            events.push(event.type);
          },
          'http://127.0.0.1:9999',
        ),
      (error) =>
        error instanceof Error &&
        error.message === ASSISTANT_STREAM_INCOMPLETE_MESSAGE &&
        /请重试/.test(error.message),
    );
    assert.deepEqual(events, ['message.delta']);
  } finally {
    restore();
  }
});

test('error 事件视为本轮终止，不再误报截断', async () => {
  const restore = mockFetch([
    'data: {"type":"error","message":"模型超时"}\n\n',
  ]);
  try {
    const id = await streamAssistantChat(
      request('r3'),
      () => {},
      'http://127.0.0.1:9999',
    );
    assert.equal(id, 'conv-1');
  } finally {
    restore();
  }
});
