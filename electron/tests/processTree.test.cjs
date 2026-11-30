const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { terminateProcessTree } = require('../processTree.cjs');

function fakeChild(pid = 4321) {
  const child = new EventEmitter();
  child.pid = pid;
  child.exitCode = null;
  child.signals = [];
  child.kill = (signal) => {
    child.signals.push(signal);
    return true;
  };
  return child;
}

test('Windows 使用 taskkill /T /F 终止整个进程树', async () => {
  const child = fakeChild(4321);
  const calls = [];
  const ok = await terminateProcessTree(child, {
    platform: 'win32',
    spawnSync: (command, args, options) => {
      calls.push({ command, args, options });
      return { status: 0 };
    },
  });
  assert.equal(ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].command, 'taskkill');
  assert.deepEqual(calls[0].args, ['/pid', '4321', '/T', '/F']);
  assert.deepEqual(child.signals, []);
});

test('taskkill 失败时回退 SIGKILL 并记录日志', async () => {
  const child = fakeChild(7);
  const errors = [];
  const ok = await terminateProcessTree(child, {
    platform: 'win32',
    spawnSync: () => ({ error: new Error('spawn failed') }),
    logger: { error: (message) => errors.push(message) },
  });
  assert.equal(ok, true);
  assert.deepEqual(child.signals, ['SIGKILL']);
  assert.match(errors[0], /终止进程树失败/);
});

test('非 Windows 先 SIGTERM，宽限期后仍存活则 SIGKILL', async () => {
  const child = fakeChild(99);
  const pending = terminateProcessTree(child, { platform: 'linux', graceMs: 20 });
  assert.deepEqual(child.signals, ['SIGTERM']);
  assert.equal(await pending, true);
  assert.deepEqual(child.signals, ['SIGTERM', 'SIGKILL']);
});

test('非 Windows 在宽限期内退出则不再 SIGKILL', async () => {
  const child = fakeChild(100);
  const pending = terminateProcessTree(child, { platform: 'darwin', graceMs: 20 });
  child.exitCode = 0;
  child.emit('exit', 0, null);
  assert.equal(await pending, true);
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.deepEqual(child.signals, ['SIGTERM']);
});

test('已退出或缺少 pid 的进程不执行终止', async () => {
  const exited = fakeChild(1);
  exited.exitCode = 0;
  assert.equal(await terminateProcessTree(exited), false);
  assert.deepEqual(exited.signals, []);
  assert.equal(await terminateProcessTree({}), false);
});
