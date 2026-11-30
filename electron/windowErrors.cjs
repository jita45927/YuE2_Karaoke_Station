// ERR_ABORTED：加载被新的导航替代或主动取消，不是真正的故障。
const IGNORED_LOAD_ERROR_CODES = new Set([-3]);

function isIgnorableLoadFailure(errorCode, isMainFrame = true) {
  return isMainFrame === false || IGNORED_LOAD_ERROR_CODES.has(errorCode);
}

function describeLoadFailure({ errorCode, errorDescription, validatedURL }) {
  const detail = [errorCode, errorDescription]
    .filter((part) => part !== undefined && part !== null && part !== '')
    .join(' ');
  return `页面加载失败（${detail || '未知错误'}）：${validatedURL || '未知地址'}`;
}

function describeRendererGone(details = {}) {
  const reason = details.reason || 'unknown';
  const exitCode = Number.isInteger(details.exitCode) ? `，退出码 ${details.exitCode}` : '';
  return `渲染进程异常退出（${reason}${exitCode}）`;
}

function attachLoadFailureHandlers(webContents, onFailure, options = {}) {
  const logger = options.logger || console;
  if (!webContents || typeof webContents.on !== 'function') return () => {};
  const handleLoadFailure = (event, errorCode, errorDescription, validatedURL, isMainFrame) => {
    if (isIgnorableLoadFailure(errorCode, isMainFrame)) return;
    const failure = { kind: 'load-failed', errorCode, errorDescription, validatedURL };
    failure.message = describeLoadFailure(failure);
    logger.error?.(failure.message);
    onFailure(failure);
  };
  const handleRendererGone = (event, details = {}) => {
    const failure = { kind: 'render-process-gone', details };
    failure.message = describeRendererGone(details);
    logger.error?.(failure.message);
    onFailure(failure);
  };
  webContents.on('did-fail-load', handleLoadFailure);
  webContents.on('render-process-gone', handleRendererGone);
  return () => {
    if (typeof webContents.removeListener !== 'function') return;
    webContents.removeListener('did-fail-load', handleLoadFailure);
    webContents.removeListener('render-process-gone', handleRendererGone);
  };
}

module.exports = {
  attachLoadFailureHandlers,
  describeLoadFailure,
  describeRendererGone,
  isIgnorableLoadFailure,
};
