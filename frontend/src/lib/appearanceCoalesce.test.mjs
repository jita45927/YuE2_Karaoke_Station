import test from 'node:test';
import assert from 'node:assert/strict';

import { createPatchCoalescer } from './appearanceCoalesce.ts';

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test('连续 push 在延迟窗口内只提交一次并浅合并补丁', async () => {
  const submissions = [];
  const queue = createPatchCoalescer(
    (patch) => { submissions.push(patch); },
    { delayMs: 20 },
  );
  queue.push({ fontSize: 30 });
  queue.push({ opacity: 0.5 });
  queue.push({ fontSize: 32 });

  assert.equal(submissions.length, 0);
  await wait(60);
  assert.equal(submissions.length, 1);
  assert.deepEqual(submissions[0], { fontSize: 32, opacity: 0.5 });
  queue.dispose();
});

test('flushNow 立即提交并等待 submit 完成', async () => {
  const submissions = [];
  let resolveSubmit;
  const queue = createPatchCoalescer(
    (patch) => new Promise((resolve) => {
      submissions.push(patch);
      resolveSubmit = resolve;
    }),
    { delayMs: 5000 },
  );
  queue.push({ opacity: 0.4 });

  let settled = false;
  const flushing = queue.flushNow().then(() => { settled = true; });
  await wait(0);
  assert.equal(submissions.length, 1);
  assert.deepEqual(submissions[0], { opacity: 0.4 });
  assert.equal(settled, false);

  resolveSubmit();
  await flushing;
  assert.equal(settled, true);
  queue.dispose();
});

test('submit 抛错时调用 onError 且 flushNow 不产生未处理错误', async () => {
  const errors = [];
  const queue = createPatchCoalescer(
    () => { throw new Error('保存失败'); },
    { delayMs: 20, onError: (reason) => { errors.push(reason); } },
  );
  queue.push({ color: '#ffffff' });

  await queue.flushNow();
  assert.equal(errors.length, 1);
  assert.equal(errors[0].message, '保存失败');
  queue.dispose();
});

test('dispose 后清除定时器且不再提交', async () => {
  const submissions = [];
  const queue = createPatchCoalescer(
    (patch) => { submissions.push(patch); },
    { delayMs: 20 },
  );
  queue.push({ strokeWidth: 3 });
  queue.dispose();

  await wait(60);
  assert.equal(submissions.length, 0);

  queue.push({ strokeWidth: 4 });
  await wait(60);
  assert.equal(submissions.length, 0);
});
