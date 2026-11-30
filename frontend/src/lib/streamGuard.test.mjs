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
