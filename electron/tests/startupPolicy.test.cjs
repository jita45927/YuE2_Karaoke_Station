const assert = require('node:assert/strict');
const test = require('node:test');

const {
  SIDECAR_RESTART_DELAY_MS,
  SIDECAR_RESTART_LIMIT,
  parseBackendPort,
  resolveRendererUrl,
  resolveSmokeMode,
} = require('../startupPolicy.cjs');
const { isBackendHealthPayload, waitForBackend } = require('../backendRuntime.cjs');

test('打包态忽略 ELECTRON_RENDERER_URL', () => {
  const env = { ELECTRON_RENDERER_URL: 'http://127.0.0.1:5173' };
  assert.equal(resolveRendererUrl({ isPackaged: true, env }), null);
});

test('开发态只接受本机 http 渲染地址', () => {
  assert.equal(
    resolveRendererUrl({ isPackaged: false, env: { ELECTRON_RENDERER_URL: 'http://localhost:5173' } }),
    'http://localhost:5173',
  );
  assert.equal(
    resolveRendererUrl({ isPackaged: false, env: { ELECTRON_RENDERER_URL: 'http://127.0.0.1:5175' } }),
    'http://127.0.0.1:5175',
  );
});

test('开发态非法 host、协议或缺端口返回 null', () => {
  for (const url of [
    'http://evil.example:5173',
    'http://127.0.0.1.evil.example:5173',
    'https://127.0.0.1:5173',
    'file:///tmp/index.html',
    'http://127.0.0.1',
    'http://127.0.0.1:0',
    'not-a-url',
    '',
  ]) {
    assert.equal(
      resolveRendererUrl({ isPackaged: false, env: { ELECTRON_RENDERER_URL: url } }),
      null,
      `应拒绝 ${url}`,
    );
  }
});

test('烟测模式：开发态单开关，打包态需要显式双重开关', () => {
  assert.equal(resolveSmokeMode({ isPackaged: false, env: { KARAOKE_SMOKE: '1' } }), true);
  assert.equal(resolveSmokeMode({ isPackaged: false, env: {} }), false);
  assert.equal(resolveSmokeMode({ isPackaged: true, env: { KARAOKE_SMOKE: '1' } }), false);
  assert.equal(
    resolveSmokeMode({
      isPackaged: true,
      env: { KARAOKE_SMOKE: '1', KARAOKE_SMOKE_ALLOW_PACKAGED: '1' },
    }),
    true,
  );
});

test('后端端口只接受 1–65535 的整数', () => {
  assert.equal(parseBackendPort('8765'), 8765);
  assert.equal(parseBackendPort(' 5173 '), 5173);
  assert.equal(parseBackendPort(3000), 3000);
  for (const value of ['0', '65536', '-1', 'abc', '12.5', '', null, undefined]) {
    assert.equal(parseBackendPort(value), null, `应拒绝 ${String(value)}`);
  }
});

test('重启参数保持在有限次、短退避范围', () => {
  assert.equal(SIDECAR_RESTART_LIMIT, 2);
  assert.equal(SIDECAR_RESTART_DELAY_MS, 2000);
});

test('健康响应的 nonce 必须与期望值一致，空期望保留旧校验', () => {
  const payload = { status: 'ok', service: 'karaoke-backend', nonce: 'expected-nonce' };
  assert.equal(isBackendHealthPayload(payload), true);
  assert.equal(isBackendHealthPayload(payload, 'expected-nonce'), true);
  assert.equal(isBackendHealthPayload(payload, 'other-nonce'), false);
  assert.equal(isBackendHealthPayload({ ...payload, nonce: undefined }, 'expected-nonce'), false);
});

test('nonce 不匹配时不就绪，匹配后就绪', async () => {
  const fetchImpl = async () => ({
    ok: true,
    json: async () => ({ status: 'ok', service: 'karaoke-backend', nonce: 'right-nonce' }),
  });
  assert.equal(
    await waitForBackend('http://127.0.0.1:1', 500, {
      intervalMs: 20,
      fetchImpl,
      expectedNonce: 'wrong-nonce',
    }),
    false,
  );
  assert.equal(
    await waitForBackend('http://127.0.0.1:1', 500, {
      intervalMs: 20,
      fetchImpl,
      expectedNonce: 'right-nonce',
    }),
    true,
  );
});
