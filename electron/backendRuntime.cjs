const net = require('node:net');

const BACKEND_SERVICE_ID = 'karaoke-backend';

/**
 * 只接受本应用后端返回的健康响应，避免连到占用同一端口的其他进程。
 * 提供了 expectedNonce 时还要求响应携带同一 nonce，防止旧版/孤儿后端冒充。
 */
function isBackendHealthPayload(payload, expectedNonce = '') {
  const valid = Boolean(
    payload
      && typeof payload === 'object'
      && payload.status === 'ok'
      && payload.service === BACKEND_SERVICE_ID,
  );
  if (!valid) return false;
  if (!expectedNonce) return true;
  return payload.nonce === expectedNonce;
}

/** 让系统分配一个当前可绑定的本机端口，用于 sidecar 启动。 */
function findFreePort(host = '127.0.0.1') {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.once('error', reject);
    server.listen(0, host, () => {
      const address = server.address();
      const port = address && typeof address === 'object' ? address.port : 0;
      server.close((error) => (error ? reject(error) : resolve(port)));
    });
  });
}

/** 轮询健康接口，只有本应用后端的身份校验通过才算就绪。 */
async function waitForBackend(
  url,
  timeoutMs,
  {
    intervalMs = 250,
    requestTimeoutMs = 1200,
    fetchImpl = fetch,
    expectedNonce = '',
  } = {},
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetchImpl(`${url}/api/health`, {
        signal: AbortSignal.timeout(requestTimeoutMs),
      });
      if (response.ok && isBackendHealthPayload(await response.json(), expectedNonce)) return true;
    } catch {
      // 后端尚未就绪、响应超时或不是本应用服务，继续等待
    }
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    await new Promise((resolve) => setTimeout(resolve, Math.min(intervalMs, remaining)));
  }
  return false;
}

module.exports = { BACKEND_SERVICE_ID, findFreePort, isBackendHealthPayload, waitForBackend };
