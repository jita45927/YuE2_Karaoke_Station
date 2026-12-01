const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { CHANNELS, DesktopLyricsController } = require('../desktopLyrics.cjs');
const { DesktopLyricsStore } = require('../desktopLyricsStore.cjs');

class FakeWebContents extends EventEmitter {
  constructor() {
    super();
    this.messages = [];
    this.windowOpenHandler = null;
  }

  send(channel, payload) {
    this.messages.push({ channel, payload });
  }

  setWindowOpenHandler(handler) {
    this.windowOpenHandler = handler;
  }
}

class FakeBrowserWindow extends EventEmitter {
  static instances = [];

  constructor(options) {
    super();
    this.options = options;
    this.bounds = { x: options.x, y: options.y, width: options.width, height: options.height };
    this.webContents = new FakeWebContents();
    this.visible = false;
    this.destroyed = false;
    this.alwaysOnTop = null;
    this.ignoreMouseEvents = null;
    this.workspaceOptions = null;
    FakeBrowserWindow.instances.push(this);
  }

  setAlwaysOnTop(...args) { this.alwaysOnTop = args; }
  setVisibleOnAllWorkspaces(...args) { this.workspaceOptions = args; }
  setIgnoreMouseEvents(...args) { this.ignoreMouseEvents = args; }
  loadURL(url) { this.loaded = { url }; return Promise.resolve(); }
  loadFile(file) { this.loaded = { file }; return Promise.resolve(); }
  isVisible() { return this.visible; }
  isDestroyed() { return this.destroyed; }
  showInactive() { this.visible = true; }
  hide() { this.visible = false; }
  getBounds() { return { ...this.bounds }; }
  setBounds(bounds) { this.bounds = { ...bounds }; this.emit('move'); }
  setPosition(x, y) { this.bounds = { ...this.bounds, x, y }; this.emit('move'); }
  destroy() { this.visible = false; this.destroyed = true; this.emit('closed'); }
  close() { this.emit('close'); this.visible = false; this.destroyed = true; this.emit('closed'); }
}

class FakeIpcMain {
  constructor() { this.handlers = new Map(); }
  handle(channel, handler) { this.handlers.set(channel, handler); }
  removeHandler(channel) { this.handlers.delete(channel); }
}

function setup(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-lyrics-controller-'));
  const projectRoot = path.resolve(__dirname, '..', '..');
  const screen = new EventEmitter();
  const primary = { workArea: { x: 0, y: 0, width: 1920, height: 1040 } };
  screen.getAllDisplays = () => [primary];
  screen.getPrimaryDisplay = () => primary;
  const cursor = { x: 700, y: 900 };
  screen.getCursorScreenPoint = () => ({ ...cursor });
  const ipcMain = new FakeIpcMain();
  const controller = new DesktopLyricsController({
    BrowserWindow: FakeBrowserWindow,
    ipcMain,
    screen,
    projectRoot,
    rendererUrl: null,
    userDataPath: directory,
  });
  const mainWindow = { webContents: new FakeWebContents(), isDestroyed: () => false };
  controller.setMainWindow(mainWindow);
  controller.registerIpc();
  t.after(() => {
    controller.dispose();
    fs.rmSync(directory, { recursive: true, force: true });
  });
  return { controller, directory, ipcMain, mainWindow, screen, cursor };
}

function invoke(ipcMain, channel, sender, ...args) {
  const handler = ipcMain.handlers.get(channel);
  assert.ok(handler, `缺少 ${channel} handler`);
  return handler({ sender }, ...args);
}

test('窗口为透明无边框置顶独立渲染进程，隐藏后可重开', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  const snapshot = invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  assert.equal(snapshot.visible, true);
  assert.equal(window.options.transparent, true);
  assert.equal(window.options.frame, false);
  assert.equal(window.options.alwaysOnTop, true);
  assert.equal(window.options.skipTaskbar, true);
  assert.equal(window.options.webPreferences.contextIsolation, true);
  assert.equal(window.options.webPreferences.nodeIntegration, false);
  assert.equal(window.options.webPreferences.sandbox, true);
  assert.match(window.options.webPreferences.preload, /desktop-preload\.cjs$/);
  assert.match(window.loaded.file, /desktop-lyrics\.html$/);
  assert.deepEqual(window.alwaysOnTop, [true, 'screen-saver']);
  assert.deepEqual(window.workspaceOptions, [true, { visibleOnFullScreen: true }]);
  assert.deepEqual(window.webContents.windowOpenHandler(), { action: 'deny' });

  assert.equal(invoke(ipcMain, CHANNELS.hide, mainWindow.webContents).visible, false);
  assert.equal(invoke(ipcMain, CHANNELS.show, mainWindow.webContents).visible, true);
  assert.equal(FakeBrowserWindow.instances.filter((candidate) => candidate === window).length, 1);
});

test('IPC 校验发送者和参数，窗口始终鼠标穿透且锁定后禁止拖动', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  const outsider = new FakeWebContents();
  assert.throws(() => invoke(ipcMain, CHANNELS.show, outsider), /仅主窗口/);
  assert.throws(() => invoke(ipcMain, CHANNELS.getRendererSnapshot, outsider), /仅桌面歌词窗口/);
  assert.throws(() => invoke(ipcMain, CHANNELS.setPassthrough, outsider, false), /仅桌面歌词窗口/);
  assert.throws(() => invoke(ipcMain, CHANNELS.setLocked, mainWindow.webContents, 'yes'), /布尔值/);
  assert.throws(() => invoke(ipcMain, CHANNELS.updateAppearance, mainWindow.webContents, { opacity: 4 }), /0.15 到 1/);

  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  assert.equal(invoke(ipcMain, CHANNELS.getRendererSnapshot, window.webContents).locked, false);
  assert.deepEqual(window.ignoreMouseEvents, [true, { forward: true }]);
  assert.equal(invoke(ipcMain, CHANNELS.setLocked, mainWindow.webContents, true).locked, true);
  assert.deepEqual(window.ignoreMouseEvents, [true, { forward: true }]);
  assert.equal(invoke(ipcMain, CHANNELS.dragStart, window.webContents), false);
  assert.equal(invoke(ipcMain, CHANNELS.setLocked, mainWindow.webContents, false).locked, false);
  assert.deepEqual(window.ignoreMouseEvents, [true, { forward: true }]);

  // 光标靠近拖动圆点时临时关闭穿透，离开后恢复
  assert.equal(invoke(ipcMain, CHANNELS.setPassthrough, window.webContents, false), true);
  assert.deepEqual(window.ignoreMouseEvents, [false, { forward: false }]);
  assert.equal(invoke(ipcMain, CHANNELS.setPassthrough, window.webContents, true), true);
  assert.deepEqual(window.ignoreMouseEvents, [true, { forward: true }]);
});

test('拖动由渲染进程检测按键后驱动，窗口跟随光标移动并持久化', (t) => {
  const { controller, ipcMain, mainWindow, cursor } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  const start = window.getBounds();
  assert.equal(invoke(ipcMain, CHANNELS.dragStart, window.webContents), true);
  cursor.x += 40;
  cursor.y -= 25;
  controller.tickDrag();
  assert.deepEqual(window.getBounds(), {
    x: start.x + 40,
    y: start.y - 25,
    width: start.width,
    height: start.height,
  });
  assert.equal(invoke(ipcMain, CHANNELS.dragEnd, window.webContents), true);
  assert.deepEqual(controller.store.settings.position, { x: start.x + 40, y: start.y - 25 });
});

test('圆点单击请求转发给主窗口切换播放', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  assert.throws(
    () => invoke(ipcMain, CHANNELS.togglePlayback, new FakeWebContents()),
    /仅桌面歌词窗口/,
  );
  assert.equal(invoke(ipcMain, CHANNELS.togglePlayback, window.webContents), true);
  assert.ok(mainWindow.webContents.messages.some(
    (message) => message.channel === CHANNELS.togglePlaybackRequest,
  ));
});

test('状态同步只发送精简当前/下一行并保留无歌词播放状态', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const state = {
    song_id: 'song-1',
    status: 'ready',
    playing: true,
    position_seconds: 18,
    current_line: { text: '现在', start_seconds: 16 },
    next_line: { text: '随后', start_seconds: 22 },
    lyrics_pending: false,
  };
  const snapshot = invoke(ipcMain, CHANNELS.syncState, mainWindow.webContents, {
    ...state,
    lines: [{ text: '完整数组不得发送', start_seconds: 0 }],
    audio_url: 'file:///not-sent.mp3',
  });
  assert.deepEqual(snapshot.state, state);
  const update = controller.window.webContents.messages
    .filter((message) => message.channel === CHANNELS.rendererUpdate)
    .at(-1);
  assert.deepEqual(update.payload.state, state);
  assert.equal('audio_url' in update.payload.state, false);
  assert.equal('lines' in update.payload.state, false);

  assert.throws(() => invoke(ipcMain, CHANNELS.syncState, mainWindow.webContents, {
    ...state,
    current_line: { text: null, start_seconds: 16 },
  }), /text/);
  const noLyrics = invoke(ipcMain, CHANNELS.syncState, mainWindow.webContents, {
    ...state,
    status: 'failed',
    current_line: null,
    next_line: null,
  });
  assert.equal(noLyrics.state.playing, true);
  assert.equal(noLyrics.state.status, 'failed');
});

test('歌词页加载失败时销毁坏窗口，下一次显示重新创建', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const first = controller.window;
  first.webContents.emit('did-fail-load', {}, -3, 'ERR_ABORTED', 'file:///x', true);
  assert.equal(controller.window, first);

  first.webContents.emit('did-fail-load', {}, -6, 'ERR_FILE_NOT_FOUND', 'file:///x', true);
  assert.equal(controller.window, null);
  assert.equal(first.destroyed, true);

  const snapshot = invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  assert.equal(snapshot.visible, true);
  assert.notEqual(controller.window, first);
  assert.match(controller.window.loaded.file, /desktop-lyrics\.html$/);
});

test('退出流程 shutdown 关闭窗口但保留 IPC 注册', (t) => {
  const { controller, ipcMain, mainWindow } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  assert.equal(ipcMain.handlers.size > 0, true);

  controller.shutdown();

  assert.equal(controller.window, null);
  assert.equal(window.destroyed, true);
  // 主窗口可能在退出瞬间仍轮询 syncState，处理器需保留到进程结束
  assert.equal(ipcMain.handlers.size > 0, true);
  assert.ok(ipcMain.handlers.get(CHANNELS.syncState));
});

test('位置写盘失败时拖动仍更新内存状态且不抛错', (t) => {
  const { controller, directory, ipcMain, mainWindow } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const blocker = path.join(directory, 'blocked');
  fs.writeFileSync(blocker, 'not-a-directory');
  controller.store.filePath = path.join(blocker, 'desktop-lyrics.json');

  const window = controller.window;
  window.setBounds({ x: 30, y: 40, width: 700, height: 130 });
  assert.doesNotThrow(() => controller.flushPosition());
  assert.deepEqual(controller.store.settings.position, { x: 30, y: 40 });
});

test('移动、外观、锁定和越屏纠正持久化，新控制器可恢复', (t) => {
  const { controller, directory, ipcMain, mainWindow, screen } = setup(t);
  invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  const window = controller.window;
  invoke(ipcMain, CHANNELS.updateAppearance, mainWindow.webContents, {
    fontSize: 44,
    color: '#A0B0C0',
    opacity: 0.55,
    strokeWidth: 4,
    shadow: false,
    shadowBlur: 25,
  });
  invoke(ipcMain, CHANNELS.setLocked, mainWindow.webContents, true);
  window.setBounds({ x: 120, y: 140, width: 700, height: 130 });
  controller.flushPosition();

  const saved = new DesktopLyricsStore(path.join(directory, 'desktop-lyrics.json')).snapshot();
  assert.deepEqual(saved.position, { x: 120, y: 140 });
  assert.equal(saved.appearance.fontSize, 44);
  assert.equal(saved.appearance.shadow, false);
  assert.equal(saved.locked, true);

  window.setBounds({ x: 8000, y: -4000, width: 700, height: 130 });
  controller.flushPosition();
  screen.emit('display-removed');
  assert.deepEqual(window.getBounds(), { x: 1220, y: 0, width: 700, height: 130 });
  assert.deepEqual(controller.store.settings.position, { x: 1220, y: 0 });

  controller.closeWindow();
  const reopened = invoke(ipcMain, CHANNELS.show, mainWindow.webContents);
  assert.equal(reopened.appearance.fontSize, 44);
  assert.equal(reopened.locked, true);
  assert.deepEqual(controller.window.ignoreMouseEvents, [true, { forward: true }]);
  assert.deepEqual(controller.window.getBounds(), { x: 1220, y: 0, width: 700, height: 130 });
});
