/**
 * 自动更新控制器：读取更新清单、下载安装包并校验 SHA-256，最后静默启动安装程序。
 * 只负责主进程侧逻辑，通过 IPC 向渲染进程广播状态。
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');

const {
  MANIFEST_URLS,
  compareVersions,
  isNewerVersion,
  isTrustedDownloadUrl,
  normalizeManifest,
  parseVersion,
  pickInstaller,
} = require('./updatePolicy.cjs');

const CHANNELS = Object.freeze({
  getState: 'update:get-state',
  check: 'update:check',
  download: 'update:download',
  install: 'update:install',
  status: 'update:status',
});

const CHECK_TIMEOUT_MS = 15000;
const PROGRESS_INTERVAL_MS = 250;
const STALL_TIMEOUT_MS = 60000;
const AUTO_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000;
const AUTO_CHECK_DELAY_MS = 10000;
const PENDING_UPDATE_FILE = 'update-pending.json';

/** 待确认更新记录：安装在后台静默执行，下次启动据此判断是否失败。 */
function pendingUpdatePath(userDataPath) {
  return path.join(String(userDataPath), PENDING_UPDATE_FILE);
}

function readPendingUpdate(userDataPath) {
  try {
    const raw = JSON.parse(fs.readFileSync(pendingUpdatePath(userDataPath), 'utf8'));
    if (!raw || typeof raw !== 'object') return null;
    if (!parseVersion(raw.target_version)) return null;
    return {
      target_version: String(raw.target_version),
      installer_name: typeof raw.installer_name === 'string' ? raw.installer_name : '',
      started_at: typeof raw.started_at === 'string' ? raw.started_at : '',
    };
  } catch {
    return null;
  }
}

function clearPendingUpdate(userDataPath) {
  try {
    fs.rmSync(pendingUpdatePath(userDataPath), { force: true });
  } catch {
    // 清理失败不影响启动
  }
}

/** 当前版本仍低于安装目标版本，说明上次静默安装没有生效。 */
function isUpdateFailure(currentVersion, pending) {
  if (!pending) return false;
  return compareVersions(currentVersion, pending.target_version) < 0;
}

/** 拼接时间戳绕过 CDN 缓存，确保发布后能尽快读到新清单。 */
function withCacheBuster(url, timestamp) {
  const separator = url.includes('?') ? '&' : '?';
  return `${url}${separator}t=${timestamp}`;
}

class AutoUpdateController {
  constructor({
    app,
    ipcMain,
    getMainWindow,
    assertSender = () => true,
    fetchImpl,
    spawnImpl = spawn,
    manifestUrls,
    now = Date.now,
    allowUnpackaged = process.env.KARAOKE_UPDATE_ALLOW_UNPACKAGED === '1',
    portable = Boolean(String(process.env.PORTABLE_EXECUTABLE_DIR || '').trim()),
    prepareInstall,
    quitDelayMs = 200,
  }) {
    this.app = app;
    this.ipcMain = ipcMain;
    this.getMainWindow = getMainWindow;
    this.assertSender = assertSender;
    this.spawnImpl = spawnImpl;
    this.now = now;
    this.allowUnpackaged = allowUnpackaged;
    this.portable = portable;
    this.prepareInstall = prepareInstall;
    this.quitDelayMs = quitDelayMs;
    this.fetchImpl = fetchImpl || ((...args) => require('electron').net.fetch(...args));
    const envUrl = String(process.env.KARAOKE_UPDATE_MANIFEST_URL || '').trim();
    this.manifestUrls = manifestUrls || (envUrl ? [envUrl, ...MANIFEST_URLS] : MANIFEST_URLS);

    this.state = {
      status: 'idle',
      supported: this.supported,
      current_version: app.getVersion(),
      latest_version: null,
      notes: '',
      released_at: '',
      installer_name: '',
      installer_size: 0,
      source: '',
      error: '',
      progress: { received: 0, total: 0, percent: null },
    };
    this.manifest = null;
    this.installer = null;
    this.installerPath = '';
    this.busy = false;
    this.lastProgressAt = 0;
    this.stallTimer = null;
  }

  get supported() {
    // 便携版没有卸载/安装注册项，静默安装会落到默认目录并产生第二份安装，故不参与自更新。
    if (this.portable) return false;
    return Boolean(this.app.isPackaged || this.allowUnpackaged);
  }

  /** 不支持更新时给出可读原因，便于界面与日志排查。 */
  unsupportedReason() {
    return this.portable ? '便携版不自动更新，请手动下载最新版本' : '当前为开发模式，不检查更新';
  }

  snapshot() {
    return {
      ...this.state,
      progress: { ...this.state.progress },
    };
  }

  broadcast() {
    const window = this.getMainWindow?.();
    if (!window || window.isDestroyed()) return;
    window.webContents.send(CHANNELS.status, this.snapshot());
  }

  update(patch) {
    this.state = { ...this.state, ...patch };
    this.broadcast();
  }

  registerIpc() {
    const handle = (channel, task) => {
      this.ipcMain.handle(channel, async (event, ...args) => {
        if (!this.assertSender(event)) return null;
        try {
          return await task(...args);
        } catch (error) {
          this.update({ status: 'error', error: error instanceof Error ? error.message : String(error) });
          return this.snapshot();
        }
      });
    };
    handle(CHANNELS.getState, () => this.snapshot());
    handle(CHANNELS.check, () => this.check({ manual: true }));
    handle(CHANNELS.download, () => this.download());
    handle(CHANNELS.install, () => this.install());
  }

  /** 依次尝试清单地址，返回第一个可用的清单与来源。 */
  async fetchManifest() {
    let lastError = null;
    for (const url of this.manifestUrls) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), CHECK_TIMEOUT_MS);
      try {
        const response = await this.fetchImpl(withCacheBuster(url, this.now()), {
          signal: controller.signal,
          cache: 'no-store',
        });
        if (!response.ok) {
          lastError = new Error(`更新清单请求失败：HTTP ${response.status}`);
          continue;
        }
        const raw = await response.json();
        const result = normalizeManifest(raw);
        if (!result.ok) {
          lastError = new Error(result.error);
          continue;
        }
        return { manifest: result.manifest, source: url };
      } catch (error) {
        lastError = error instanceof Error ? error : new Error(String(error));
      } finally {
        clearTimeout(timer);
      }
    }
    throw lastError || new Error('无法获取更新信息，请检查网络后重试');
  }

  async check() {
    if (this.busy) return this.snapshot();
    if (this.state.status === 'ready' || this.state.status === 'installing') return this.snapshot();
    if (!this.supported) {
      this.update({ status: 'unsupported', error: this.unsupportedReason() });
      return this.snapshot();
    }
    this.busy = true;
    this.update({ status: 'checking', error: '', progress: { received: 0, total: 0, percent: null } });
    try {
      const { manifest, source } = await this.fetchManifest();
      this.manifest = manifest;
      const newer = isNewerVersion(manifest.version, this.app.getVersion());
      if (!newer) {
        this.installer = null;
        this.installerPath = '';
        this.update({
          status: 'up-to-date',
          latest_version: manifest.version,
          notes: manifest.notes,
          released_at: manifest.released_at,
          source,
          installer_name: '',
          installer_size: 0,
          error: '',
        });
        return this.snapshot();
      }
      const installer = pickInstaller(manifest, process.platform, process.arch);
      this.installer = installer;
      this.installerPath = '';
      this.update({
        status: installer ? 'available' : 'error',
        latest_version: manifest.version,
        notes: manifest.notes,
        released_at: manifest.released_at,
        source,
        installer_name: installer?.name || '',
        installer_size: installer?.size || 0,
        error: installer ? '' : '发现新版本，但当前系统没有匹配的安装包',
      });
    } catch (error) {
      this.update({
        status: 'error',
        error: `检查更新失败：${error instanceof Error ? error.message : String(error)}`,
      });
    } finally {
      this.busy = false;
    }
    return this.snapshot();
  }

  progressPatch(received, total) {
    const percent = total > 0 ? Math.min(100, Math.round((received / total) * 1000) / 10) : null;
    return { progress: { received, total, percent } };
  }

  async download() {
    if (this.busy) return this.snapshot();
    if (!this.supported) {
      this.update({ status: 'unsupported', error: this.unsupportedReason() });
      return this.snapshot();
    }
    if (this.state.status !== 'available' || !this.installer) {
      return this.snapshot();
    }
    const installer = this.installer;
    const url = installer.urls.find(isTrustedDownloadUrl);
    if (!url) {
      this.update({ status: 'error', error: '安装包下载地址不在受信任范围内' });
      return this.snapshot();
    }

    this.busy = true;
    this.lastProgressAt = 0;
    this.update({
      status: 'downloading',
      error: '',
      progress: { received: 0, total: installer.size || 0, percent: installer.size ? 0 : null },
    });

    const fileName = path.basename(installer.name || `yue2-update-${this.manifest.version}.exe`);
    const directory = path.join(this.app.getPath('temp'), 'yue2-updates');
    fs.mkdirSync(directory, { recursive: true });
    const target = path.join(directory, fileName);
    fs.rmSync(target, { force: true });

    const controller = new AbortController();
    let stream = null;
    const resetStall = () => {
      if (this.stallTimer) clearTimeout(this.stallTimer);
      this.stallTimer = setTimeout(() => controller.abort(), STALL_TIMEOUT_MS);
      this.stallTimer.unref?.();
    };

    try {
      resetStall();
      const response = await this.fetchImpl(url, { signal: controller.signal, cache: 'no-store' });
      if (!response.ok || !response.body) {
        throw new Error(`安装包下载失败：HTTP ${response.status}`);
      }
      const headerTotal = Number(response.headers.get('content-length'));
      const total = Number.isFinite(headerTotal) && headerTotal > 0 ? headerTotal : installer.size;
      const hash = crypto.createHash('sha256');
      stream = fs.createWriteStream(target);
      const reader = response.body.getReader();
      let received = 0;

      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        const chunk = Buffer.from(value);
        received += chunk.length;
        hash.update(chunk);
        resetStall();
        if (!stream.write(chunk)) await once(stream, 'drain');
        const now = this.now();
        if (now - this.lastProgressAt >= PROGRESS_INTERVAL_MS) {
          this.lastProgressAt = now;
          this.update(this.progressPatch(received, total));
        }
      }
      stream.end();
      await once(stream, 'finish');
      stream = null;

      const digest = hash.digest('hex');
      if (digest !== installer.sha256.toLowerCase()) {
        throw new Error('安装包校验失败，文件可能已损坏，请重试');
      }

      this.installerPath = target;
      this.update({
        status: 'ready',
        ...this.progressPatch(received, total || received),
        installer_name: fileName,
        installer_size: received,
      });
    } catch (error) {
      if (this.stallTimer) {
        clearTimeout(this.stallTimer);
        this.stallTimer = null;
      }
      if (stream) {
        stream.destroy();
        stream = null;
      }
      fs.rmSync(target, { force: true });
      this.installerPath = '';
      const message = controller.signal.aborted
        ? '下载超时，请检查网络后重试'
        : error instanceof Error
          ? error.message
          : String(error);
      this.update({ status: 'error', error: message });
    } finally {
      if (this.stallTimer) {
        clearTimeout(this.stallTimer);
        this.stallTimer = null;
      }
      this.busy = false;
    }
    return this.snapshot();
  }

  /** 安装前写入待确认记录；下次启动比对版本即可判断静默安装是否成功。 */
  markPendingUpdate() {
    try {
      fs.writeFileSync(
        pendingUpdatePath(this.app.getPath('userData')),
        JSON.stringify({
          target_version: this.manifest?.version || this.state.latest_version || '',
          installer_name: path.basename(this.installerPath),
          started_at: new Date(this.now()).toISOString(),
        }),
        'utf8',
      );
    } catch (error) {
      console.error('[update] 写入待确认更新记录失败:', error.message);
    }
  }

  /** 启动时发现上次更新未完成，恢复为错误状态供界面展示。 */
  reportFailure(message) {
    this.update({ status: 'error', error: message });
  }

  install() {
    if (this.state.status !== 'ready' || !this.installerPath) return this.snapshot();
    if (!this.installerPath || !fs.existsSync(this.installerPath)) {
      this.update({ status: 'error', error: '安装包已丢失，请重新下载' });
      return this.snapshot();
    }
    if (!this.app.isPackaged && !this.allowUnpackaged) {
      this.update({ status: 'error', error: '开发模式不支持自动安装' });
      return this.snapshot();
    }
    try {
      // 先同步终止本地 sidecar，避免安装器删除文件时后端进程仍占用
      this.prepareInstall?.();
      this.markPendingUpdate();
      // --updated 跳过“应用正在运行”提示，/S 静默安装，--force-run 安装后自动重启。
      const child = this.spawnImpl(
        this.installerPath,
        ['--updated', '/S', '--force-run'],
        { detached: true, stdio: 'ignore', windowsHide: true },
      );
      child.unref?.();
    } catch (error) {
      clearPendingUpdate(this.app.getPath('userData'));
      this.update({
        status: 'error',
        error: `无法启动安装程序：${error instanceof Error ? error.message : String(error)}`,
      });
      return this.snapshot();
    }
    this.update({ status: 'installing', error: '' });
    setTimeout(() => this.app.quit(), this.quitDelayMs).unref?.();
    return this.snapshot();
  }

  /** 启动后延迟检查一次，之后按固定间隔轮询。 */
  startAutoCheck() {
    if (!this.supported) return;
    const initial = setTimeout(() => void this.check(), AUTO_CHECK_DELAY_MS);
    initial.unref?.();
    const interval = setInterval(() => void this.check(), AUTO_CHECK_INTERVAL_MS);
    interval.unref?.();
  }
}

module.exports = {
  AUTO_CHECK_DELAY_MS,
  AUTO_CHECK_INTERVAL_MS,
  AutoUpdateController,
  CHECK_TIMEOUT_MS,
  CHANNELS,
  PENDING_UPDATE_FILE,
  clearPendingUpdate,
  isUpdateFailure,
  pendingUpdatePath,
  readPendingUpdate,
};
