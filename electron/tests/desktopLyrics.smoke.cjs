const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { app, BrowserWindow, ipcMain, screen } = require('electron');
const { DesktopLyricsController } = require('../desktopLyrics.cjs');

const projectRoot = path.resolve(__dirname, '..', '..');
const userDataPath = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-desktop-lyrics-smoke-'));
app.setPath('userData', userDataPath);

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function waitFor(check, label, timeout = 12000) {
  const deadline = Date.now() + timeout;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const result = await check();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await delay(100);
  }
  throw lastError || new Error(`等待超时：${label}`);
}

function createController() {
  return new DesktopLyricsController({
    BrowserWindow,
    ipcMain,
    screen,
    projectRoot,
    rendererUrl: null,
    userDataPath,
  });
}

async function run() {
  assert.equal(process.platform, 'win32', '此 smoke 必须在 Windows 上运行');
  const distMain = path.join(projectRoot, 'frontend', 'dist', 'index.html');
  const distLyrics = path.join(projectRoot, 'frontend', 'dist', 'desktop-lyrics.html');
  assert.ok(fs.existsSync(distMain) && fs.existsSync(distLyrics), '请先运行 npm run build');

  let controller = createController();
  controller.registerIpc();
  ipcMain.handle('app:get-runtime-info', () => ({
    platform: process.platform,
    backend_url: 'http://127.0.0.1:8765',
    electron_version: process.versions.electron,
  }));
  const mainWindow = new BrowserWindow({
    width: 1100,
    height: 760,
    show: false,
    webPreferences: {
      preload: path.join(projectRoot, 'electron', 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
    },
  });
  controller.setMainWindow(mainWindow);
  await mainWindow.loadFile(distMain);
  await waitFor(
    () => mainWindow.webContents.executeJavaScript('Boolean(window.karaoke?.desktopLyrics)'),
    '主窗口预加载桥接',
  );

  const showResult = await mainWindow.webContents.executeJavaScript(
    'window.karaoke.desktopLyrics.show()',
  );
  assert.equal(showResult.visible, true);
  const lyricsWindow = controller.window;
  lyricsWindow.webContents.on('did-fail-load', (_event, code, description) => {
    console.error(`[desktop-lyrics renderer] 加载失败 ${code}: ${description}`);
  });
  assert.ok(lyricsWindow && !lyricsWindow.isDestroyed(), '桌面歌词窗口未创建');
  assert.equal(lyricsWindow.isVisible(), true);
  assert.equal(lyricsWindow.isAlwaysOnTop(), true);
  await waitFor(async () => {
    if (!controller.window || controller.window !== lyricsWindow) return false;
    return lyricsWindow.webContents.executeJavaScript(
      "Boolean(document.querySelector('[data-testid=desktop-lyrics-window]'))",
    );
  }, '独立歌词渲染器');
  assert.equal(
    await lyricsWindow.webContents.executeJavaScript('getComputedStyle(document.body).backgroundColor'),
    'rgba(0, 0, 0, 0)',
  );

  const state = {
    song_id: 'smoke-song',
    status: 'ready',
    playing: true,
    position_seconds: 12,
    current_line: { text: '真实 IPC 当前行', start_seconds: 10 },
    next_line: { text: '真实 IPC 下一行', start_seconds: 15 },
  };
  await mainWindow.webContents.executeJavaScript(
    `window.karaoke.desktopLyrics.syncState(${JSON.stringify(state)})`,
  );
  await waitFor(
    () => lyricsWindow.webContents.executeJavaScript(
      "document.querySelector('[data-testid=current-line]')?.textContent?.trim() === '真实 IPC 当前行'",
    ),
    '当前行同步',
  );
  assert.equal(
    await lyricsWindow.webContents.executeJavaScript(
      "document.querySelector('[data-testid=next-line]')?.textContent?.trim()",
    ),
    '真实 IPC 下一行',
  );

  await mainWindow.webContents.executeJavaScript(
    `window.karaoke.desktopLyrics.updateAppearance(${JSON.stringify({
      fontSize: 44,
      color: '#a1b2c3',
      opacity: 0.61,
      strokeWidth: 3,
      strokeColor: '#102030',
      shadow: false,
      shadowBlur: 18,
    })})`,
  );
  await waitFor(
    () => lyricsWindow.webContents.executeJavaScript(
      "document.querySelector('main')?.style.getPropertyValue('--lyrics-size') === '44px'",
    ),
    '外观即时同步',
  );
  assert.equal(
    await lyricsWindow.webContents.executeJavaScript(
      "document.querySelector('main')?.style.getPropertyValue('--lyrics-color')",
    ),
    '#a1b2c3',
  );

  await mainWindow.webContents.executeJavaScript('window.karaoke.desktopLyrics.setLocked(true)');
  assert.equal(
    await lyricsWindow.webContents.executeJavaScript('window.desktopLyrics.startDrag()'),
    false,
  );
  const originalBounds = lyricsWindow.getBounds();
  const targetPosition = {
    x: Math.max(screen.getPrimaryDisplay().workArea.x, originalBounds.x - 35),
    y: Math.max(screen.getPrimaryDisplay().workArea.y, originalBounds.y - 25),
  };
  lyricsWindow.setPosition(targetPosition.x, targetPosition.y);
  await delay(400);
  assert.deepEqual(controller.store.settings.position, targetPosition);
  await mainWindow.webContents.executeJavaScript('window.karaoke.desktopLyrics.hide()');
  assert.equal(lyricsWindow.isVisible(), false);
  await mainWindow.webContents.executeJavaScript('window.karaoke.desktopLyrics.show()');
  assert.equal(lyricsWindow.isVisible(), true);

  await assert.rejects(
    mainWindow.webContents.executeJavaScript(
      `window.karaoke.desktopLyrics.updateAppearance({ opacity: 9 })`,
    ),
    /0\.15 到 1/,
  );

  controller.dispose();
  controller = createController();
  controller.setMainWindow(mainWindow);
  controller.registerIpc();
  const restoredSnapshot = await mainWindow.webContents.executeJavaScript(
    'window.karaoke.desktopLyrics.show()',
  );
  assert.equal(restoredSnapshot.appearance.fontSize, 44);
  assert.equal(restoredSnapshot.appearance.color, '#a1b2c3');
  assert.equal(restoredSnapshot.appearance.opacity, 0.61);
  assert.equal(restoredSnapshot.appearance.shadow, false);
  assert.equal(restoredSnapshot.locked, true);
  assert.deepEqual(restoredSnapshot.position, targetPosition);
  assert.equal(
    await controller.window.webContents.executeJavaScript('window.desktopLyrics.startDrag()'),
    false,
  );
  assert.equal(controller.window.isAlwaysOnTop(), true);
  await waitFor(
    () => controller.window.webContents.executeJavaScript(
      "Boolean(document.querySelector('[data-testid=desktop-lyrics-window]'))",
    ),
    '重开后的独立歌词渲染器',
  );

  const unlocked = await mainWindow.webContents.executeJavaScript(
    'window.karaoke.desktopLyrics.setLocked(false)',
  );
  assert.equal(unlocked.locked, false);
  assert.equal(
    await controller.window.webContents.executeJavaScript('window.desktopLyrics.startDrag()'),
    true,
  );
  await controller.window.webContents.executeJavaScript('window.desktopLyrics.endDrag()');

  controller.window.setPosition(50000, -50000);
  controller.flushPosition();
  controller.restoreVisibleBounds();
  const visibleBounds = controller.window.getBounds();
  const workArea = screen.getPrimaryDisplay().workArea;
  assert.ok(visibleBounds.x >= workArea.x && visibleBounds.y >= workArea.y);
  assert.ok(visibleBounds.x + visibleBounds.width <= workArea.x + workArea.width);
  assert.ok(visibleBounds.y + visibleBounds.height <= workArea.y + workArea.height);

  controller.dispose();
  mainWindow.close();
  ipcMain.removeHandler('app:get-runtime-info');
  console.log(JSON.stringify({
    ok: true,
    platform: process.platform,
    checks: [
      '真实主窗口 preload 与最小 IPC 调用',
      '独立窗口创建、可见和 alwaysOnTop',
      '透明 body 与独立歌词 DOM',
      '当前行/下一行和外观同步',
      '锁定/穿透状态及主窗口解锁',
      '程序化移动持久化、隐藏/重开',
      '新控制器恢复位置/外观/锁定',
      '越屏坐标恢复到主屏工作区',
      '非法外观 IPC 参数拒绝',
    ],
    visualInspection: '未进行人工视觉覆盖或真实鼠标拖动验证',
  }, null, 2));
}

const timeout = setTimeout(() => {
  console.error('桌面歌词 smoke 总超时');
  process.exitCode = 1;
  app.exit(1);
}, 45000);
timeout.unref();

app.whenReady()
  .then(run)
  .catch((error) => {
    process.exitCode = 1;
    console.error(error);
  })
  .finally(() => {
    clearTimeout(timeout);
    try { fs.rmSync(userDataPath, { recursive: true, force: true }); } catch { /* Electron 退出后也可清理临时目录。 */ }
    if (process.exitCode) app.exit(process.exitCode);
    else app.quit();
  });
