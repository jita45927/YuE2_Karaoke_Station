const { app, BrowserWindow, ipcMain, shell, dialog } = require('electron');
const crypto = require('node:crypto');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');
const { DesktopLyricsController } = require('./desktopLyrics.cjs');
const { findFreePort, waitForBackend } = require('./backendRuntime.cjs');
const { terminateProcessTree } = require('./processTree.cjs');
const { attachLoadFailureHandlers } = require('./windowErrors.cjs');
const { resolveUserDataPath } = require('./runtimePaths.cjs');

const projectRoot = path.resolve(__dirname, '..');
// 每次启动生成一次性令牌，仅通过 sidecar 环境变量与 preload IPC 传递。
const apiToken = crypto.randomBytes(32).toString('hex');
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
const rendererUrl = process.env.ELECTRON_RENDERER_URL;
let mainWindow = null;
let splashWindow = null;
let desktopLyrics = null;
let sidecar = null;
let mainReady = false;
let splashReadyResolve = null;
let splashPayloadCache = null;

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

function startSidecar() {
  if (sidecar || process.env.KARAOKE_BACKEND_EXTERNAL === '1') return true;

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
      return false;
    }
  }

  const child = spawn(executable, args, {
    cwd: app.isPackaged ? path.dirname(executable) : projectRoot,
    env: {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      KARAOKE_BACKEND_PORT: backendPort,
      KARAOKE_API_TOKEN: apiToken,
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
  child.on('exit', () => {
    if (sidecar === child) sidecar = null;
  });
  return true;
}

async function resolveBackendPort() {
  const configured = String(process.env.KARAOKE_BACKEND_PORT || '').trim();
  if (configured) return configured;
  // 开发态用 `electron .` 启动时（process.defaultApp 为 true），部分 Electron 版本
  // 的 app.isPackaged 也会返回 true；此时必须固定用 8765，和 dev:backend 保持一致。
  if (process.defaultApp || !app.isPackaged) return '8765';
  return String(await findFreePort());
}

function failStartup(message) {
  console.error(message);
  dialog.showErrorBox('启动失败', message);
  app.quit();
}

function stopSidecar() {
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
  if (splashWindow && !splashWindow.isDestroyed()) splashWindow.destroy();
  splashWindow = null;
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
      sandbox: false,
      devTools: false,
    },
  });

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
    if (url.startsWith('https://') || url.startsWith('http://')) {
      void shell.openExternal(url);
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

const isDevInstance = Boolean(process.env.ELECTRON_RENDERER_URL);
const isSmokeInstance = process.env.KARAOKE_SMOKE === '1';
const hasSingleInstance = isDevInstance || isSmokeInstance || app.requestSingleInstanceLock();

if (!hasSingleInstance) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });
  app.whenReady().then(bootstrap);
}

async function bootstrap() {
  try {
    backendPort = await resolveBackendPort();
  } catch (error) {
    failStartup(`无法分配本机服务端口：${error.message}`);
    return;
  }
  backendUrl = `http://127.0.0.1:${backendPort}`;

  ipcMain.handle('app:get-runtime-info', () => ({
    platform: process.platform,
    backend_url: backendUrl,
    api_token: apiToken,
    electron_version: process.versions.electron,
  }));

  ipcMain.handle('splash:get-data', () => splashPayload());
  ipcMain.handle('splash:wait-ready', () => new Promise((resolve) => {
    if (mainReady) return resolve(true);
    splashReadyResolve = () => resolve(true);
  }));
  ipcMain.on('splash-done', () => {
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

  createSplash();
  if (!startSidecar()) {
    failStartup('本机音乐服务组件缺失，请重新安装应用。');
    return;
  }
  if (!(await waitForBackend(backendUrl, 20000))) {
    failStartup(`本机音乐服务未能启动（端口 ${backendPort}）。请检查端口占用情况后重试。`);
    return;
  }
  createWindow();
  desktopLyrics.setMainWindow(mainWindow);

  // 兜底：主窗口 15 秒内仍未就绪，也放行 splash 收尾
  const releaseTimer = setTimeout(markMainReady, 15000);
  releaseTimer.unref();
  // 兜底：20 秒后 splash 仍在，强制收掉并显示主窗口，避免卡在欢迎画面
  const hardCloseTimer = setTimeout(() => {
    if (splashWindow && !splashWindow.isDestroyed()) {
      markMainReady();
      if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show();
      destroySplash();
    }
  }, 20000);
  hardCloseTimer.unref();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
}

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
app.on('before-quit', () => {
  if (splashWindow && !splashWindow.isDestroyed()) splashWindow.destroy();
  // 桌面歌词位置/外观为防抖写盘，退出前同步落盘一次，避免丢失最后一次修改
  desktopLyrics?.shutdown?.();
  stopSidecar();
});
app.on('will-quit', stopSidecar);
