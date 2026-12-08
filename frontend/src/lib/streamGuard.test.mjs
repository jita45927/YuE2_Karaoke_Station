import { test } from 'node:test';
import assert from 'node:assert/strict';

import { createStreamGuard } from './streamGuard.ts';

test('每个新轮次获得递增令牌', () => {
  const guard = createStreamGuard();
  const first = guard.begin();
  const second = guard.begin();
  assert.ok(second > first);
  assert.equal(guard.isCurrent(first), false);
  assert.equal(guard.isCurrent(second), true);
});

test('取消会话后旧令牌失效，迟到事件被丢弃', () => {
  const guard = createStreamGuard();
  const token = guard.begin();
  guard.cancel();
  assert.equal(guard.isCurrent(token), false);
});

test('取消后新轮次仍可正常工作', () => {
  const guard = createStreamGuard();
  guard.begin();
  guard.cancel();
  const next = guard.begin();
  assert.equal(guard.isCurrent(next), true);
});

test('流式中清空/删除会话后结束回写被丢弃并保持空态', () => {
  const guard = createStreamGuard();
  const conversationAtStart = 'deleted-conversation';
  const turn = guard.begin();
  let conversationId = conversationAtStart;
  const written = [];

  // 与 ChatPanel.send() 的回写守卫一致：令牌有效且仍停留在本轮会话才允许回写
  const writeBack = (id) => {
    if (id && guard.isCurrent(turn) && conversationId === conversationAtStart) {
      conversationId = id;
      written.push(id);
    }
  };

  // 外部清空/删除：先 cancelActiveStream 再无条件下重置为空态
  guard.cancel();
  conversationId = null;
  writeBack('deleted-conversation');

  assert.deepEqual(written, []);
  assert.equal(conversationId, null);

  // 清空后可以正常新发一轮并回写新会话 id
  const nextTurn = guard.begin();
  assert.equal(guard.isCurrent(nextTurn), true);
  assert.equal(guard.isCurrent(turn), false);
});
