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
let desktopLyrics = null;
let sidecar = null;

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

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1040,
    minHeight: 700,
    show: false,
    backgroundColor: '#101014',
    title: 'YuE2 · 音乐点歌台',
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
  mainWindow.once('ready-to-show', () => mainWindow?.show());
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

  desktopLyrics = new DesktopLyricsController({
    BrowserWindow,
    ipcMain,
    screen: require('electron').screen,
    projectRoot,
    rendererUrl,
    userDataPath: app.getPath('userData'),
  });
  desktopLyrics.registerIpc();
  startSidecar();
  createWindow();
  desktopLyrics.setMainWindow(mainWindow);
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
app.on('before-quit', () => {
  desktopLyrics?.dispose();
  stopSidecar();
});
app.on('will-quit', stopSidecar);
