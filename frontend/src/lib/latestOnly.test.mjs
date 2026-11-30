import test from 'node:test';
import assert from 'node:assert/strict';

import { createLatestOnly } from './latestOnly.ts';

test('最新令牌有效，之前的令牌全部失效', () => {
  const gate = createLatestOnly();
  const first = gate.next();
  const second = gate.next();
  const third = gate.next();
  assert.equal(gate.isLatest(first), false);
  assert.equal(gate.isLatest(second), false);
  assert.equal(gate.isLatest(third), true);
});

test('逆序返回时只有最新请求的结果被采用', () => {
  const gate = createLatestOnly();
  let applied = null;
  const apply = (token, value) => {
    if (gate.isLatest(token)) applied = value;
  };

  const slow = gate.next();
  const fast = gate.next();
  apply(fast, 'new-list');
  apply(slow, 'stale-list');

  assert.equal(applied, 'new-list');
});
