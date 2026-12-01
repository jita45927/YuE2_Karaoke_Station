const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const test = require('node:test');

const { findFreePort, waitForBackend } = require('../backendRuntime.cjs');

const HEALTHY = JSON.stringify({ status: 'ok', service: 'karaoke-backend' });

async function startServer(handler) {
  const server = http.createServer((request, response) => handler(request, response));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    port,
    setHandler(next) {
      server.removeAllListeners('request');
      server.on('request', (request, response) => next(request, response));
    },
    async close() {
      server.closeAllConnections?.();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

function respond(response, status, body, contentType = 'application/json') {
  response.writeHead(status, { 'Content-Type': contentType });
  response.end(body);
}

test('健康检查通过时识别为本应用后端', async () => {
  const server = await startServer((_request, response) => respond(response, 200, HEALTHY));
  try {
    assert.equal(await waitForBackend(server.url, 1000), true);
  } finally {
    await server.close();
  }
});

test('端口被其他服务占用时不会误判为后端就绪', async () => {
  const server = await startServer((_request, response) =>
    respond(response, 200, JSON.stringify({ status: 'ok', service: 'other-service' })),
  );
  try {
    assert.equal(await waitForBackend(server.url, 500), false);
  } finally {
    await server.close();
  }
});

test('后端启动过程中先返回 500 或非法 JSON，恢复后仍能判定就绪', async () => {
  let attempt = 0;
  const server = await startServer((_request, response) => {
    attempt += 1;
    if (attempt === 1) return respond(response, 500, 'not ready');
    if (attempt === 2) return respond(response, 200, 'not json', 'text/plain');
    return respond(response, 200, HEALTHY);
  });
  try {
    assert.equal(await waitForBackend(server.url, 2000, { intervalMs: 50 }), true);
    assert.ok(attempt >= 3);
  } finally {
    await server.close();
  }
});

test('健康接口首次超时不会阻断后续重试', async () => {
  let attempt = 0;
  const server = await startServer((_request, response) => {
    attempt += 1;
    if (attempt === 1) {
      setTimeout(() => respond(response, 200, HEALTHY), 1200);
      return;
    }
    respond(response, 200, HEALTHY);
  });
  try {
    const ready = await waitForBackend(server.url, 3000, { intervalMs: 50, requestTimeoutMs: 300 });
    assert.equal(ready, true);
  } finally {
    await server.close();
  }
});

test('后端始终不可达时会在超时后返回失败', async () => {
  const started = Date.now();
  assert.equal(await waitForBackend('http://127.0.0.1:9', 300), false);
  assert.ok(Date.now() - started < 2000);
});

test('已占用的端口不会被再次分配', async () => {
  const occupied = net.createServer();
  await new Promise((resolve) => occupied.listen(0, '127.0.0.1', resolve));
  const { port } = occupied.address();
  try {
    for (let attempt = 0; attempt < 5; attempt += 1) {
      const free = await findFreePort();
      assert.notEqual(free, port);
    }
  } finally {
    await new Promise((resolve) => occupied.close(resolve));
  }
});
