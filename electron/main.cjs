const { app, BrowserWindow, ipcMain, shell } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');
const { DesktopLyricsController } = require('./desktopLyrics.cjs');

const projectRoot = path.resolve(__dirname, '..');
const backendPort = process.env.KARAOKE_BACKEND_PORT || '8765';
const backendUrl = `http://127.0.0.1:${backendPort}`;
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
  if (sidecar || process.env.KARAOKE_BACKEND_EXTERNAL === '1') return;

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
      return;
    }
  }

  const child = spawn(executable, args, {
    cwd: app.isPackaged ? path.dirname(executable) : projectRoot,
    env: {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      KARAOKE_BACKEND_PORT: backendPort,
      KARAOKE_DATA_DIR: runtimeDataPath(),
      KARAOKE_ALIGNER_WORKER: app.isPackaged
        ? path.join(process.resourcesPath, 'aligner', 'align_worker.py')
        : path.join(projectRoot, 'aligner', 'align_worker.py'),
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
}

function stopSidecar() {
  const child = sidecar;
  if (!child || child.exitCode !== null) return;
  sidecar = null;
  child.kill('SIGTERM');
  const forceStop = setTimeout(() => {
    if (child.exitCode === null) child.kill('SIGKILL');
  }, 2000);
  forceStop.unref();
  child.once('exit', () => clearTimeout(forceStop));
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
    void mainWindow.loadURL(rendererUrl);
  } else {
    void mainWindow.loadFile(path.join(projectRoot, 'frontend', 'dist', 'index.html'));
  }
}

app.whenReady().then(() => {
  ipcMain.handle('app:get-runtime-info', () => ({
    platform: process.platform,
    backend_url: backendUrl,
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
  startSidecar();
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
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
app.on('before-quit', () => {
  if (splashWindow && !splashWindow.isDestroyed()) splashWindow.destroy();
  desktopLyrics?.dispose();
  stopSidecar();
});
app.on('will-quit', stopSidecar);
