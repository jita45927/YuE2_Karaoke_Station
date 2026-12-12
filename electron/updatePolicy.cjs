/**
 * 自动更新的纯函数：版本比较、清单校验、安装包选择与下载地址白名单。
 * 与网络、文件系统解耦，便于单元测试。
 */

// 清单优先读 Gitee（国内直连稳定），失败再回落到 GitHub。
const MANIFEST_URLS = Object.freeze([
  'https://gitee.com/matt8469/yu-e2_-karaoke_-station/raw/main/update.json',
  'https://raw.githubusercontent.com/jita45927/YuE2_Karaoke_Station/main/update.json',
]);

// 只允许从托管平台下载安装包，避免清单被篡改后指到任意地址。
const TRUSTED_DOWNLOAD_HOSTS = new Set(['gitee.com', 'github.com']);

const VERSION_PATTERN = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/;
const SHA256_PATTERN = /^[a-f0-9]{64}$/i;

/** 解析语义化版本；非法返回 null。 */
function parseVersion(text) {
  if (typeof text !== 'string') return null;
  const match = VERSION_PATTERN.exec(text.trim());
  if (!match) return null;
  return {
    major: Number(match[1]),
    minor: Number(match[2]),
    patch: Number(match[3]),
    prerelease: match[4] ? match[4].split('.') : [],
  };
}

/** 比较两个预发布标识：数字段按数值比较，字母段按字典序，数字低于字母。 */
function comparePrerelease(left, right) {
  for (let index = 0; index < Math.max(left.length, right.length); index += 1) {
    const a = left[index];
    const b = right[index];
    if (a === undefined) return -1;
    if (b === undefined) return 1;
    const aNumeric = /^\d+$/.test(a);
    const bNumeric = /^\d+$/.test(b);
    if (aNumeric && bNumeric) {
      const diff = Number(a) - Number(b);
      if (diff !== 0) return diff < 0 ? -1 : 1;
      continue;
    }
    if (aNumeric !== bNumeric) return aNumeric ? -1 : 1;
    if (a !== b) return a < b ? -1 : 1;
  }
  return 0;
}

/** 比较语义化版本，返回 -1 / 0 / 1；任一非法版本视为相等（不提示更新）。 */
function compareVersions(left, right) {
  const a = parseVersion(left);
  const b = parseVersion(right);
  if (!a || !b) return 0;
  for (const key of ['major', 'minor', 'patch']) {
    if (a[key] !== b[key]) return a[key] < b[key] ? -1 : 1;
  }
  if (a.prerelease.length === 0 && b.prerelease.length === 0) return 0;
  if (a.prerelease.length === 0) return 1;
  if (b.prerelease.length === 0) return -1;
  return comparePrerelease(a.prerelease, b.prerelease);
}

/** latest 是否比 current 新。 */
function isNewerVersion(latest, current) {
  return compareVersions(latest, current) > 0;
}

function normalizeUrls(asset) {
  const raw = Array.isArray(asset?.urls) ? asset.urls : [asset?.url];
  return raw
    .map((item) => (typeof item === 'string' ? item.trim() : ''))
    .filter((item) => item.length > 0);
}

/** 校验清单结构；installers 允许为空（表示当前版本暂无可用安装包）。 */
function normalizeManifest(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, error: '更新清单格式不正确' };
  }
  if (!parseVersion(raw.version)) {
    return { ok: false, error: '更新清单缺少合法的版本号' };
  }
  const rawInstallers = raw.installers ?? {};
  if (typeof rawInstallers !== 'object' || Array.isArray(rawInstallers)) {
    return { ok: false, error: '更新清单的 installers 字段格式不正确' };
  }
  const installers = {};
  for (const [key, asset] of Object.entries(rawInstallers)) {
    if (!asset || typeof asset !== 'object') {
      return { ok: false, error: `安装包 ${key} 配置不正确` };
    }
    const urls = normalizeUrls(asset);
    if (urls.length === 0) {
      return { ok: false, error: `安装包 ${key} 缺少下载地址` };
    }
    const sha256 = typeof asset.sha256 === 'string' ? asset.sha256.trim().toLowerCase() : '';
    if (!SHA256_PATTERN.test(sha256)) {
      return { ok: false, error: `安装包 ${key} 缺少合法的 SHA-256 校验值` };
    }
    const size = Number(asset.size);
    installers[key] = {
      name: typeof asset.name === 'string' && asset.name.trim() ? asset.name.trim() : '',
      urls,
      sha256,
      size: Number.isFinite(size) && size > 0 ? size : 0,
    };
  }
  return {
    ok: true,
    manifest: {
      version: String(raw.version).trim(),
      notes: typeof raw.notes === 'string' ? raw.notes.trim() : '',
      released_at: typeof raw.released_at === 'string' ? raw.released_at.trim() : '',
      installers,
    },
  };
}

/** 按平台与架构挑选安装包；找不到返回 null。 */
function pickInstaller(manifest, platform, arch) {
  const asset = manifest?.installers?.[`${platform}-${arch}`];
  if (!asset) return null;
  return { ...asset, key: `${platform}-${arch}` };
}

/** 安装包下载地址必须在 https 白名单主机上。 */
function isTrustedDownloadUrl(value) {
  let parsed;
  try {
    parsed = new URL(String(value));
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:') return false;
  return TRUSTED_DOWNLOAD_HOSTS.has(parsed.hostname.toLowerCase());
}

function formatBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let index = 0;
  let size = value;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  return `${size >= 100 || index === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[index]}`;
}

module.exports = {
  MANIFEST_URLS,
  TRUSTED_DOWNLOAD_HOSTS,
  compareVersions,
  formatBytes,
  isNewerVersion,
  isTrustedDownloadUrl,
  normalizeManifest,
  parseVersion,
  pickInstaller,
};
