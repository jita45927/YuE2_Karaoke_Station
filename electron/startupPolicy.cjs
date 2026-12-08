/**
 * 启动策略纯函数：集中处理开发变量信任、烟测开关与端口校验，
 * 避免 main.cjs 内联判断散落导致打包态误用开发配置。
 */

const ALLOWED_RENDERER_HOSTS = new Set(['127.0.0.1', 'localhost']);
const MAX_PORT = 65535;
const MIN_PORT = 1;

// sidecar 有限次退避重启参数；导出便于测试与后续调整。
const SIDECAR_RESTART_LIMIT = 2;
const SIDECAR_RESTART_DELAY_MS = 2000;

/** 打包态始终忽略 ELECTRON_RENDERER_URL；开发态只接受本机 http 地址。 */
function resolveRendererUrl({ isPackaged, env = process.env } = {}) {
  if (isPackaged) return null;
  const raw = String(env?.ELECTRON_RENDERER_URL || '').trim();
  if (!raw) return null;
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:') return null;
  if (!ALLOWED_RENDERER_HOSTS.has(parsed.hostname)) return null;
  const port = Number(parsed.port);
  if (!Number.isInteger(port) || port < MIN_PORT || port > MAX_PORT) return null;
  return raw;
}

/** 烟测模式：开发态单开关；打包态需显式允许，避免被外部环境变量随意开启。 */
function resolveSmokeMode({ isPackaged, env = process.env } = {}) {
  if (String(env?.KARAOKE_SMOKE || '') !== '1') return false;
  if (!isPackaged) return true;
  return String(env?.KARAOKE_SMOKE_ALLOW_PACKAGED || '') === '1';
}

/** 只接受 1–65535 的整数端口；非法返回 null。 */
function parseBackendPort(value) {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  if (!/^\d+$/.test(text)) return null;
  const port = Number(text);
  if (!Number.isInteger(port) || port < MIN_PORT || port > MAX_PORT) return null;
  return port;
}

module.exports = {
  MAX_PORT,
  MIN_PORT,
  SIDECAR_RESTART_DELAY_MS,
  SIDECAR_RESTART_LIMIT,
  parseBackendPort,
  resolveRendererUrl,
  resolveSmokeMode,
};
