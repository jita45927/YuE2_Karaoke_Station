const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const {
  attachLoadFailureHandlers,
  describeLoadFailure,
  describeRendererGone,
  isIgnorableLoadFailure,
} = require('../windowErrors.cjs');

test('忽略非主框架与 ERR_ABORTED 的加载失败', () => {
  assert.equal(isIgnorableLoadFailure(-3, undefined), true);
  assert.equal(isIgnorableLoadFailure(-6, false), true);
  assert.equal(isIgnorableLoadFailure(-6, true), false);
});

test('加载失败与渲染进程退出生成可读信息', () => {
  assert.equal(
    describeLoadFailure({
      errorCode: -6,
      errorDescription: 'ERR_FILE_NOT_FOUND',
      validatedURL: 'file:///app/index.html',
    }),
    '页面加载失败（-6 ERR_FILE_NOT_FOUND）：file:///app/index.html',
  );
  assert.match(describeRendererGone({ reason: 'crashed', exitCode: 5 }), /crashed.*退出码 5/);
});

test('主框架加载失败与渲染退出会回调，取消导航不回调', () => {
  const webContents = new EventEmitter();
  const failures = [];
  const logs = [];
  const detach = attachLoadFailureHandlers(webContents, (failure) => failures.push(failure), {
    logger: { error: (message) => logs.push(message) },
  });

  webContents.emit('did-fail-load', {}, -3, 'ERR_ABORTED', 'file:///x', true);
  assert.equal(failures.length, 0);

  webContents.emit('did-fail-load', {}, -6, 'ERR_FILE_NOT_FOUND', 'file:///x', true);
  assert.equal(failures.length, 1);
  assert.equal(failures[0].kind, 'load-failed');
  assert.match(failures[0].message, /ERR_FILE_NOT_FOUND/);

  webContents.emit('render-process-gone', {}, { reason: 'crashed', exitCode: 5 });
  assert.equal(failures.length, 2);
  assert.equal(failures[1].kind, 'render-process-gone');
  assert.equal(logs.length, 2);

  detach();
  webContents.emit('did-fail-load', {}, -6, 'ERR_FILE_NOT_FOUND', 'file:///x', true);
  assert.equal(failures.length, 2);
});
