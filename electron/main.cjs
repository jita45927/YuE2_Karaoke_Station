const { app, BrowserWindow, ipcMain, shell, dialog } = require('electron');
const crypto = require('node:crypto');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');
const { DesktopLyricsController, applyPermissionPolicy, isAllowedExternalUrl } = require('./desktopLyrics.cjs');
const { findFreePort, waitForBackend } = require('./backendRuntime.cjs');
const { terminateProcessTree } = require('./processTree.cjs');
const { attachLoadFailureHandlers } = require('./windowErrors.cjs');
const { resolveUserDataPath } = require('./runtimePaths.cjs');
const { AutoUpdateController, clearPendingUpdate, isUpdateFailure, readPendingUpdate } = require('./updateController.cjs');
const {
  SIDECAR_RESTART_DELAY_MS,
  SIDECAR_RESTART_LIMIT,
  parseBackendPort,
  resolveRendererUrl,
  resolveSmokeMode,
} = require('./startupPolicy.cjs');

const projectRoot = path.resolve(__dirname, '..');
// 每次启动生成一次性令牌，仅通过 sidecar 环境变量与 preload IPC 传递。
const apiToken = crypto.randomBytes(32).toString('hex');
// 健康 nonce 由主进程生成并注入 sidecar，用来确认连到的是本次启动的后端。
const healthNonce = crypto.randomBytes(16).toString('hex');
// `electron .` 属于开发态；个别 Electron 版本下 app.isPackaged 可能误报 true。
const isPackagedRuntime = app.isPackaged && !process.defaultApp;
const rendererUrl = resolveRendererUrl({ isPackaged: isPackagedRuntime, env: process.env });
const isSmokeInstance = resolveSmokeMode({ isPackaged: isPackagedRuntime, env: process.env });
const usesExternalBackend = process.env.KARAOKE_BACKEND_EXTERNAL === '1';
const mainIndexFileUrl = pathToFileURL(path.join(projectRoot, 'frontend', 'dist', 'index.html'));
const splashFileUrl = pathToFileURL(path.join(__dirname, 'splash.html')).href;

/** 判断 IPC 来源是否为主窗口允许的来源：开发态同源 localhost，打包态仅本地 index.html。 */
function isAllowedSenderUrl(sourceUrl) {
  if (!sourceUrl) return false;
  if (rendererUrl) {
    try {
      return new URL(sourceUrl).origin === new URL(rendererUrl).origin;
    } catch {
      return false;
    }
  }
  try {
    const parsed = new URL(sourceUrl);
    return parsed.protocol === 'file:' && parsed.pathname === mainIndexFileUrl.pathname;
  } catch {
    return false;
  }
}

/** 校验 IPC sender；不匹配时记录 warning 并返回 null，调用方据此拒绝请求。 */
function assertSender(event, { allowSplash = false } = {}) {
  const sourceUrl = event?.senderFrame?.url || '';
  if (allowSplash && sourceUrl === splashFileUrl) return event.senderFrame;
  if (isAllowedSenderUrl(sourceUrl)) return event.senderFrame;
  console.warn(`[ipc] 已拒绝来源不明的请求：${sourceUrl || '(unknown)'}`);
  return null;
}

let backendPort = '';
let backendUrl = '';

const userDataOverride = app.commandLine.getSwitchValue('user-data-dir');
if (userDataOverride) {
  try {
    app.setPath('userData', path.resolve(userDataOverride));
  } catch (error) {
    console.error('Unable to apply user data directory override:', error.message);
  }
}
// 便携版数据随 exe 所在目录：electron-builder portable 启动时注入
// PORTABLE_EXECUTABLE_DIR，把用户数据放到该目录下的固定子目录，
// 便于整个便携包复制/移动时带上曲库和设置。失败时保留默认目录，不阻断启动。
const portableDir = String(process.env.PORTABLE_EXECUTABLE_DIR || '').trim();
if (app.isPackaged && !userDataOverride && portableDir) {
  try {
    app.setPath('userData', resolveUserDataPath({
      isPackaged: app.isPackaged,
      portableDir,
      fallbackPath: app.getPath('userData'),
    }));
  } catch (error) {
    console.error('Unable to apply portable data directory:', error.message);
  }
}
let mainWindow = null;
let splashWindow = null;
let desktopLyrics = null;
let updateController = null;
let sidecar = null;
let mainReady = false;
let splashReadyResolve = null;
let splashPayloadCache = null;
let splashFallbackTimer = null;
let sidecarRestartCount = 0;
let sidecarRestartTimer = null;

function pythonExecutable() {
  if (process.env.KARAOKE_PYTHON) return process.env.KARAOKE_PYTHON;
  const localPython = process.platform === 'win32'
    ? path.join(projectRoot, '.venv', 'Scripts', 'python.exe')
    : path.join(projectRoot, '.venv', 'bin', 'python');
  return fs.existsSync(localPython) ? localPython : 'python';
}

function runtimeDataPath() {
  if (process.env.KARAOKE_DATA_DIR) return path.resolve(process.env.KARAOKE_DATA_DIR);
  return app.isPackaged
    ? path.join(app.getPath('userData'), 'data')
    : path.join(projectRoot, 'data');
}

function expectedHealthNonce() {
  // 外部后端（npm run dev）由用户自行启动，无法注入本次启动的 nonce。
  return usesExternalBackend ? '' : healthNonce;
}

function notifyBackendStatus(payload) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send('backend:status', payload);
}

function spawnSidecar() {
  let executable = pythonExecutable();
  let args = [
    '-m', 'uvicorn', 'app.main:app',
    '--app-dir', 'backend',
    '--host', '127.0.0.1',
    '--port', backendPort,
  ];
  if (app.isPackaged) {
    executable = path.join(
      process.resourcesPath,
      'backend',
      process.platform === 'win32' ? 'karaoke-backend.exe' : 'karaoke-backend',
    );
    args = [];
    if (!fs.existsSync(executable)) {
      console.error('Packaged local backend is missing:', executable);
      return null;
    }
  }

  const child = spawn(executable, args, {
    cwd: app.isPackaged ? path.dirname(executable) : projectRoot,
    env: {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      KARAOKE_BACKEND_PORT: backendPort,
      KARAOKE_API_TOKEN: apiToken,
      KARAOKE_HEALTH_NONCE: healthNonce,
      KARAOKE_DATA_DIR: runtimeDataPath(),
      KARAOKE_ALIGNER_WORKER: app.isPackaged
        ? path.join(process.resourcesPath, 'aligner', 'align_worker.py')
        : path.join(projectRoot, 'aligner', 'align_worker.py'),
      KARAOKE_YUE2_ENGINE_DIR: app.isPackaged
        ? path.join(process.resourcesPath, 'yue2-engine')
        : path.join(projectRoot, 'build', 'yue2-engine'),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  });
  sidecar = child;

  child.stdout.on('data', (chunk) => console.log(`[backend] ${chunk.toString().trim()}`));
  child.stderr.on('data', (chunk) => console.error(`[backend] ${chunk.toString().trim()}`));
  child.on('error', (error) => console.error('Unable to start local backend:', error.message));
  child.on('exit', (code, signal) => {
    if (sidecar === child) sidecar = null;
    console.error(`[backend] 本地服务进程退出：code=${code ?? 'null'} signal=${signal ?? 'null'}`);
    if (app.isQuitting || usesExternalBackend) return;
    scheduleSidecarRestart();
  });
  return child;
}

/** 崩溃后最多重启 SIDECAR_RESTART_LIMIT 次；仍失败则通知界面手动重启应用。 */
function scheduleSidecarRestart() {
  if (sidecarRestartCount >= SIDECAR_RESTART_LIMIT) {
    notifyBackendStatus({ online: false, message: '本地服务已停止，请重启应用' });
    return;
  }
  if (sidecarRestartTimer) return;
  sidecarRestartCount += 1;
  sidecarRestartTimer = setTimeout(async () => {
    sidecarRestartTimer = null;
    if (app.isQuitting || usesExternalBackend) return;
    if (!spawnSidecar()) {
      notifyBackendStatus({ online: false, message: '本地服务已停止，请重启应用' });
      return;
    }
    notifyBackendStatus({ online: true });
    // 同一端口、同一 token 重启后继续等待健康，确认新进程真正就绪。
    await waitForBackend(backendUrl, 20000, { expectedNonce: expectedHealthNonce() });
  }, SIDECAR_RESTART_DELAY_MS);
  sidecarRestartTimer.unref();
}

function startSidecar() {
  if (sidecar || usesExternalBackend) return true;
  return Boolean(spawnSidecar());
}

async function resolveBackendPort() {
  const configured = parseBackendPort(process.env.KARAOKE_BACKEND_PORT);
  if (configured !== null) return String(configured);
  // `npm run dev` 通过 dev:backend 固定启动 8765，并设置 KARAOKE_BACKEND_EXTERNAL=1。
  if (usesExternalBackend) return '8765';
  // 其余场景（打包或纯 `electron .`）使用系统空闲端口，避免连到孤儿/旧版后端。
  return String(await findFreePort());
}

function failStartup(message) {
  console.error(message);
  dialog.showErrorBox('启动失败', message);
  app.quit();
}

/** 上次静默安装未生效时提示用户，避免“更新完仍是旧版本”没有任何反馈。 */
function reportPendingUpdateFailure() {
  const userDataPath = app.getPath('userData');
  const pending = readPendingUpdate(userDataPath);
  if (!pending) return;
  clearPendingUpdate(userDataPath);
  if (!isUpdateFailure(app.getVersion(), pending)) return;

  const message = `更新到 ${pending.target_version} 未完成，已保留当前版本 ${app.getVersion()}。`;
  updateController?.reportFailure(`${message}请重新检查更新，或手动下载最新安装包覆盖安装。`);
  console.warn(`[update] ${message}`);
  const show = () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    void dialog.showMessageBox(mainWindow, {
      type: 'warning',
      title: '更新未完成',
      message: '更新未完成，已保留当前版本',
      detail: `${message}\n\n请点击顶栏「检查更新」重试；如果应用无法正常使用，请重新运行安装包覆盖安装。`,
      buttons: ['知道了'],
      noLink: true,
    });
  };
  if (mainWindow?.isVisible()) show();
  else mainWindow?.once('ready-to-show', show);
}

function stopSidecar() {
  if (sidecarRestartTimer) {
    clearTimeout(sidecarRestartTimer);
    sidecarRestartTimer = null;
  }
  const child = sidecar;
  if (!child || child.exitCode !== null) return;
  sidecar = null;
  void terminateProcessTree(child, { graceMs: 2000 });
}

function splashPayload() {
  if (splashPayloadCache) return splashPayloadCache;
  const candidates = [
    path.join(process.resourcesPath, 'welcome', 'welcome.jpg'), // 打包后的 extraResources
    path.join(projectRoot, 'welcome', 'welcome.jpg'),           // 开发态
    path.join(__dirname, '..', 'welcome', 'welcome.jpg'),
  ];
  let image = '';
  const imagePath = candidates.find((candidate) => fs.existsSync(candidate));
  if (imagePath) {
    try {
      const buffer = fs.readFileSync(imagePath);
      image = `data:image/jpeg;base64,${buffer.toString('base64')}`;
    } catch (error) {
      console.error('[splash] welcome.jpg 读取失败:', imagePath, error.message);
    }
  } else {
    console.error('[splash] 未找到 welcome.jpg，已尝试:', candidates.join(' | '));
  }
  splashPayloadCache = { image, version: app.getVersion() };
  return splashPayloadCache;
}

function markMainReady() {
  if (mainReady) return;
  mainReady = true;
  const resolve = splashReadyResolve;
  splashReadyResolve = null;
  resolve?.();
}

function destroySplash() {
  if (splashFallbackTimer) {
    clearTimeout(splashFallbackTimer);
    splashFallbackTimer = null;
  }
  if (splashWindow && !splashWindow.isDestroyed()) splashWindow.destroy();
  splashWindow = null;
}

// 在 createSplash 之前注册：即使欢迎页创建后启动流程抛错，也不会永久置顶。
function scheduleSplashFallback() {
  if (splashFallbackTimer) return;
  splashFallbackTimer = setTimeout(() => {
    splashFallbackTimer = null;
    markMainReady();
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show();
    destroySplash();
  }, 20000);
  splashFallbackTimer.unref();
}

function createSplash() {
  splashWindow = new BrowserWindow({
    width: 800,
    height: 450,
    frame: false,
    resizable: false,
    movable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    center: true,
    show: false,
    backgroundColor: '#101014',
    webPreferences: {
      preload: path.join(__dirname, 'splash-preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      devTools: false,
    },
  });

  applyPermissionPolicy(splashWindow.webContents.session);
  splashWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  splashWindow.webContents.on('will-navigate', (event) => event.preventDefault());
  void splashWindow.loadFile(path.join(__dirname, 'splash.html'));
  splashWindow.once('ready-to-show', () => splashWindow?.show());
  splashWindow.on('closed', () => { splashWindow = null; });
}

function attachMainWindowDiagnostics(window) {
  attachLoadFailureHandlers(window.webContents, (failure) => {
    const title = failure.kind === 'render-process-gone' ? '界面进程异常退出' : '界面加载失败';
    dialog.showErrorBox(
      title,
      `${failure.message}\n\n请重新启动应用；若仍无法打开，请重新安装应用。`,
    );
  });
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1040,
    minHeight: 700,
    show: false,
    backgroundColor: '#101014',
    title: 'YuE2 · 音乐点歌台',
    icon: path.join(__dirname, '..', 'ico', 'YuE2_Station.ico'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      devTools: Boolean(rendererUrl),
    },
  });

  desktopLyrics?.setMainWindow(mainWindow);
  applyPermissionPolicy(mainWindow.webContents.session);
  attachMainWindowDiagnostics(mainWindow);
  // 主窗口渲染完成 → 放行 splash 收尾；若 splash 已不在，则直接显示主窗口
  mainWindow.once('ready-to-show', () => {
    markMainReady();
    if (!splashWindow || splashWindow.isDestroyed()) mainWindow.show();
  });
  mainWindow.on('closed', () => {
    mainWindow = null;
    desktopLyrics?.setMainWindow(null);
    desktopLyrics?.closeWindow();
  });
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isAllowedExternalUrl(url)) {
      void shell.openExternal(url);
    } else {
      console.warn(`[window-open] 已阻止打开外部链接：${url}`);
    }
    return { action: 'deny' };
  });
  const allowedUrl = rendererUrl || pathToFileURL(
    path.join(projectRoot, 'frontend', 'dist', 'index.html'),
  ).href;
  mainWindow.webContents.on('will-navigate', (event, targetUrl) => {
    if (targetUrl !== allowedUrl) event.preventDefault();
  });

  if (rendererUrl) {
    void mainWindow.loadURL(rendererUrl).catch((error) => {
      console.error('Unable to load renderer URL:', error.message);
    });
  } else {
    void mainWindow.loadFile(path.join(projectRoot, 'frontend', 'dist', 'index.html')).catch((error) => {
      console.error('Unable to load renderer file:', error.message);
    });
  }
}

// 非烟测模式一律启用单实例锁；烟测（含打包冒烟双重开关）才允许跳过。
const hasSingleInstance = isSmokeInstance || app.requestSingleInstanceLock();

if (!hasSingleInstance) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });
  app.whenReady().then(bootstrap).catch((error) => {
    failStartup(`应用启动失败：${error instanceof Error ? error.message : String(error)}`);
  });
}

async function bootstrap() {
  try {
    backendPort = await resolveBackendPort();
  } catch (error) {
    failStartup(`无法分配本机服务端口：${error.message}`);
    return;
  }
  backendUrl = `http://127.0.0.1:${backendPort}`;

  ipcMain.handle('app:get-runtime-info', (event) => {
    if (!assertSender(event)) return null;
    return {
      platform: process.platform,
      backend_url: backendUrl,
      api_token: apiToken,
      electron_version: process.versions.electron,
    };
  });

  ipcMain.handle('splash:get-data', (event) => {
    if (!assertSender(event, { allowSplash: true })) return null;
    return splashPayload();
  });
  ipcMain.handle('splash:wait-ready', (event) => {
    if (!assertSender(event, { allowSplash: true })) return null;
    return new Promise((resolve) => {
      if (mainReady) return resolve(true);
      splashReadyResolve = () => resolve(true);
    });
  });
  ipcMain.on('splash-done', (event) => {
    if (!assertSender(event, { allowSplash: true })) return;
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
      mainWindow.focus();
    }
    destroySplash();
  });

  desktopLyrics = new DesktopLyricsController({
    BrowserWindow,
    ipcMain,
    screen: require('electron').screen,
    projectRoot,
    rendererUrl,
    userDataPath: app.getPath('userData'),
  });
  desktopLyrics.registerIpc();

  updateController = new AutoUpdateController({
    app,
    ipcMain,
    getMainWindow: () => mainWindow,
    assertSender,
    portable: Boolean(portableDir),
    prepareInstall: () => stopSidecar(),
  });
  updateController.registerIpc();

  scheduleSplashFallback();
  createSplash();
  if (!startSidecar()) {
    failStartup('本机音乐服务组件缺失，请重新安装应用。');
    return;
  }
  if (!(await waitForBackend(backendUrl, 20000, { expectedNonce: expectedHealthNonce() }))) {
    failStartup(`本机音乐服务未能启动（端口 ${backendPort}）。请检查端口占用情况后重试。`);
    return;
  }
  createWindow();
  desktopLyrics.setMainWindow(mainWindow);
  updateController.startAutoCheck();
  reportPendingUpdateFailure();

  // 兜底：主窗口 15 秒内仍未就绪，也放行 splash 收尾
  const releaseTimer = setTimeout(markMainReady, 15000);
  releaseTimer.unref();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
}

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
app.on('before-quit', () => {
  app.isQuitting = true;
  destroySplash();
  // 桌面歌词位置/外观为防抖写盘，退出前同步落盘一次，避免丢失最后一次修改
  desktopLyrics?.shutdown?.();
  stopSidecar();
});
app.on('will-quit', stopSidecar);
