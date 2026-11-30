const net = require('node:net');

const BACKEND_SERVICE_ID = 'karaoke-backend';

/** 只接受本应用后端返回的健康响应，避免连到占用同一端口的其他进程。 */
function isBackendHealthPayload(payload) {
  return Boolean(
    payload
      && typeof payload === 'object'
      && payload.status === 'ok'
      && payload.service === BACKEND_SERVICE_ID,
  );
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

module.exports = { BACKEND_SERVICE_ID, findFreePort, isBackendHealthPayload };
