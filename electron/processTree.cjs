const { spawnSync } = require('node:child_process');

function buildTaskkillArgs(pid) {
  return ['/pid', String(pid), '/T', '/F'];
}

/**
 * 终止 sidecar 及其子孙进程。Windows 通过 taskkill /T /F 同步等待整棵进程树，
 * 其他平台先发 SIGTERM，宽限期后仍存活则补 SIGKILL。
 */
function terminateProcessTree(child, options = {}) {
  const platform = options.platform || process.platform;
  const graceMs = Number.isFinite(options.graceMs) ? options.graceMs : 2000;
  const run = options.spawnSync || spawnSync;
  const logger = options.logger || console;
  if (!child || !Number.isInteger(child.pid)) return Promise.resolve(false);
  if (child.exitCode !== null && child.exitCode !== undefined) return Promise.resolve(false);

  if (platform === 'win32') {
    try {
      const result = run('taskkill', buildTaskkillArgs(child.pid), {
        stdio: 'ignore',
        windowsHide: true,
      });
      if (result && result.error) throw result.error;
      return Promise.resolve(true);
    } catch (error) {
      logger.error?.(`[process] 终止进程树失败，回退到 kill：${error.message}`);
      try {
        child.kill('SIGKILL');
      } catch (killError) {
        logger.error?.(`[process] 回退 kill 失败：${killError.message}`);
        return Promise.resolve(false);
      }
      return Promise.resolve(true);
    }
  }

  return new Promise((resolve) => {
    let settled = false;
    let forceStop = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (forceStop) clearTimeout(forceStop);
      resolve(value);
    };
    if (typeof child.once === 'function') child.once('exit', () => finish(true));
    try {
      child.kill('SIGTERM');
    } catch (error) {
      logger.error?.(`[process] SIGTERM 失败：${error.message}`);
      finish(false);
      return;
    }
    // 不使用 unref：应用退出期间仍需保留该定时器执行 SIGKILL 兜底。
    forceStop = setTimeout(() => {
      if (child.exitCode === null) {
        try {
          child.kill('SIGKILL');
        } catch (error) {
          logger.error?.(`[process] SIGKILL 失败：${error.message}`);
        }
      }
      finish(true);
    }, graceMs);
    if (settled) {
      clearTimeout(forceStop);
      forceStop = null;
    }
  });
}

module.exports = { buildTaskkillArgs, terminateProcessTree };
