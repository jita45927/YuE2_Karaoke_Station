const assert = require('node:assert/strict');
const net = require('node:net');
const test = require('node:test');

const { findFreePort, isBackendHealthPayload } = require('../backendRuntime.cjs');

test('识别本应用后端的健康响应', () => {
  assert.equal(isBackendHealthPayload({ status: 'ok', service: 'karaoke-backend' }), true);
});

test('拒绝其他服务、空响应和异常结构', () => {
  assert.equal(isBackendHealthPayload({ status: 'ok', service: 'other-service' }), false);
  assert.equal(isBackendHealthPayload({ status: 'error', service: 'karaoke-backend' }), false);
  assert.equal(isBackendHealthPayload({ status: 'ok' }), false);
  assert.equal(isBackendHealthPayload(null), false);
  assert.equal(isBackendHealthPayload('ok'), false);
});

test('分配的空闲端口可以立即绑定', async () => {
  const port = await findFreePort();
  assert.ok(Number.isInteger(port) && port > 0);
  await new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => server.close(resolve));
  });
});
