const path = require('node:path');
const {
  EMPTY_PLAYBACK,
  WINDOW_HEIGHT,
  restoreWindowBounds,
  validatePlaybackState,
} = require('./desktopLyricsSettings.cjs');
const { DesktopLyricsStore } = require('./desktopLyricsStore.cjs');
const { attachLoadFailureHandlers } = require('./windowErrors.cjs');

// 共享窗口安全策略：主窗口、欢迎页与桌面歌词共用，抽成纯函数便于单元测试。
// 现有界面未使用任何需要授权的能力（无全屏、剪贴板读取、摄像头/麦克风等），
// 因此默认白名单为空，所有权限请求一律拒绝。
const DEFAULT_ALLOWED_PERMISSIONS = Object.freeze([]);
// 目前界面没有固定的外部链接；保持空白名单，未知外链一律拒绝并告警。
const EXTERNAL_URL_ALLOWLIST = Object.freeze([]);

function createPermissionHandler(allowedPermissions = DEFAULT_ALLOWED_PERMISSIONS) {
  const allowed = new Set(Array.isArray(allowedPermissions) ? allowedPermissions : []);
  return (webContents, permission, callback) => {
    if (typeof callback !== 'function') return;
    if (allowed.has(permission)) {
      callback(true);
      return;
    }
    console.warn(`[permissions] 已拒绝权限请求：${String(permission)}`);
    callback(false);
  };
}

function applyPermissionPolicy(session, allowedPermissions) {
  if (!session || typeof session.setPermissionRequestHandler !== 'function') return;
  session.setPermissionRequestHandler(createPermissionHandler(allowedPermissions));
}

function isAllowedExternalUrl(targetUrl, allowedHosts = EXTERNAL_URL_ALLOWLIST) {
  let parsed;
  try {
    parsed = new URL(String(targetUrl));
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return false;
  // 带账号密码的 URL 不可信，直接拒绝
  if (parsed.username || parsed.password) return false;
  const hostname = parsed.hostname.toLowerCase();
  if (!hostname) return false;
  const allowed = new Set(
    (Array.isArray(allowedHosts) ? allowedHosts : [])
      .map((host) => String(host || '').trim().toLowerCase())
      .filter(Boolean),
  );
  if (allowed.has(hostname)) return true;
  for (const entry of allowed) {
    if (hostname.endsWith(`.${entry}`)) return true;
  }
  return false;
}

const CHANNELS = Object.freeze({
  getSnapshot: 'desktop-lyrics:get-snapshot',
  show: 'desktop-lyrics:show',
  hide: 'desktop-lyrics:hide',
  setLocked: 'desktop-lyrics:set-locked',
  updateAppearance: 'desktop-lyrics:update-appearance',
  syncState: 'desktop-lyrics:sync-state',
  getRendererSnapshot: 'desktop-lyrics:get-renderer-snapshot',
  dragStart: 'desktop-lyrics:drag-start',
  dragEnd: 'desktop-lyrics:drag-end',
  setPassthrough: 'desktop-lyrics:set-passthrough',
  togglePlayback: 'desktop-lyrics:toggle-playback',
  togglePlaybackRequest: 'desktop-lyrics:toggle-playback-request',
  setBoundsGuide: 'desktop-lyrics:set-bounds-guide',
  boundsGuide: 'desktop-lyrics:bounds-guide',
  settingsChanged: 'desktop-lyrics:settings-changed',
  rendererUpdate: 'desktop-lyrics:renderer-update',
});

function copyPlayback(state) {
  return {
    ...state,
    current_line: state.current_line ? { ...state.current_line } : null,
    next_line: state.next_line ? { ...state.next_line } : null,
  };
}

class DesktopLyricsController {
  constructor({ BrowserWindow, ipcMain, screen, projectRoot, rendererUrl, userDataPath }) {
    this.BrowserWindow = BrowserWindow;
    this.ipcMain = ipcMain;
    this.screen = screen;
    this.projectRoot = projectRoot;
    this.rendererUrl = rendererUrl;
    this.store = new DesktopLyricsStore(path.join(userDataPath, 'desktop-lyrics.json'));
    this.window = null;
    this.mainWindow = null;
    this.playback = copyPlayback(EMPTY_PLAYBACK);
    this.moveTimer = null;
    this.dragTimer = null;
    this.dragOffset = null;
    this.lastCursor = null;
    this.idleSince = 0;
    // 退出流程中主动销毁窗口，加载中止属于预期，不应再当作加载失败记录
    this.closing = false;
    this.registeredChannels = [];
    this.displayChangeHandler = () => this.restoreVisibleBounds();
  }

  setMainWindow(window) {
    this.mainWindow = window;
  }

  isUsable(window) {
    return Boolean(window && (typeof window.isDestroyed !== 'function' || !window.isDestroyed()));
  }

  assertMainSender(event) {
    if (!this.isUsable(this.mainWindow) || event.sender !== this.mainWindow.webContents) {
      throw new Error('仅主窗口可以控制桌面歌词');
    }
  }

  assertDesktopSender(event) {
    if (!this.isUsable(this.window) || event.sender !== this.window.webContents) {
      throw new Error('仅桌面歌词窗口可以读取渲染状态');
    }
  }

  registerIpc() {
    if (this.registeredChannels.length > 0) return;
    const handlers = new Map([
      [CHANNELS.getSnapshot, (event) => { this.assertMainSender(event); return this.snapshot(); }],
      [CHANNELS.show, (event) => { this.assertMainSender(event); return this.show(); }],
      [CHANNELS.hide, (event) => { this.assertMainSender(event); return this.hide(); }],
      [CHANNELS.setLocked, (event, locked) => {
        this.assertMainSender(event);
        return this.setLocked(locked);
      }],
      [CHANNELS.updateAppearance, (event, patch) => {
        this.assertMainSender(event);
        return this.updateAppearance(patch);
      }],
      [CHANNELS.syncState, (event, state) => {
        this.assertMainSender(event);
        return this.syncState(state);
      }],
      [CHANNELS.setBoundsGuide, (event, visible) => {
        this.assertMainSender(event);
        return this.setBoundsGuide(visible);
      }],
      [CHANNELS.getRendererSnapshot, (event) => {
        this.assertDesktopSender(event);
        return this.snapshot();
      }],
      [CHANNELS.dragStart, (event) => {
        this.assertDesktopSender(event);
        return this.beginDrag();
      }],
      [CHANNELS.dragEnd, (event) => {
        this.assertDesktopSender(event);
        this.endDrag();
        return true;
      }],
      [CHANNELS.setPassthrough, (event, ignore) => {
        this.assertDesktopSender(event);
        return this.setPassthrough(ignore);
      }],
      [CHANNELS.togglePlayback, (event) => {
        this.assertDesktopSender(event);
        this.requestTogglePlayback();
        return true;
      }],
    ]);
    for (const [channel, handler] of handlers) {
      this.ipcMain.handle(channel, handler);
      this.registeredChannels.push(channel);
    }
    this.screen.on('display-added', this.displayChangeHandler);
    this.screen.on('display-removed', this.displayChangeHandler);
    this.screen.on('display-metrics-changed', this.displayChangeHandler);
  }

  unregisterIpc() {
    for (const channel of this.registeredChannels) this.ipcMain.removeHandler(channel);
    this.registeredChannels = [];
    this.screen.removeListener('display-added', this.displayChangeHandler);
    this.screen.removeListener('display-removed', this.displayChangeHandler);
    this.screen.removeListener('display-metrics-changed', this.displayChangeHandler);
  }

  rendererTarget() {
    if (this.rendererUrl) {
      return { url: new URL('/desktop-lyrics.html', this.rendererUrl).href };
    }
    return { file: path.join(this.projectRoot, 'frontend', 'dist', 'desktop-lyrics.html') };
  }

  restoredBounds() {
    const displays = this.screen.getAllDisplays();
    return restoreWindowBounds(
      this.store.settings.position,
      displays.map((display) => display.workArea),
      this.screen.getPrimaryDisplay().workArea,
      { width: this.store.settings.appearance.windowWidth, height: WINDOW_HEIGHT },
    );
  }

  createWindow() {
    if (this.isUsable(this.window)) return this.window;
    this.closing = false;
    const bounds = this.restoredBounds();
    const target = this.rendererTarget();
    const window = new this.BrowserWindow({
      ...bounds,
      minWidth: 360,
      minHeight: 120,
      transparent: true,
      frame: false,
      thickFrame: false,
      resizable: false,
      maximizable: false,
      minimizable: false,
      fullscreenable: false,
      hasShadow: false,
      alwaysOnTop: true,
      skipTaskbar: true,
      show: false,
      title: 'YuE2 · 桌面歌词',
      webPreferences: {
        preload: path.join(this.projectRoot, 'electron', 'desktop-preload.cjs'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        webSecurity: true,
        devTools: Boolean(this.rendererUrl),
      },
    });
    this.window = window;
    applyPermissionPolicy(window.webContents?.session);
    const detachErrors = attachLoadFailureHandlers(
      window.webContents,
      (failure) => this.handleWindowFailure(window, failure),
    );
    window.setAlwaysOnTop(true, 'screen-saver');
    window.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    window.webContents.on('will-navigate', (event) => event.preventDefault());
    window.on('move', () => this.schedulePositionSave());
    window.on('close', () => this.flushPosition());
    window.once('closed', () => {
      detachErrors();
      if (this.window === window) this.window = null;
      // 窗口已销毁，仅同步刷新设置文件，保证最后一次位置不丢
      this.store.flush();
      this.notifyMain();
    });
    // 窗口始终穿透：单击落到下方窗口，拖动由渲染进程检测按键后通过 IPC 驱动
    window.setIgnoreMouseEvents(true, { forward: true });
    this.store.setPosition(bounds.x, bounds.y);

    const loading = target.url ? window.loadURL(target.url) : window.loadFile(target.file);
    void loading.catch((error) => {
      // 退出或主动关闭导致加载中断时窗口已不可用，无需记录为加载失败
      if (this.closing || window.isDestroyed()) return;
      console.error('Unable to load desktop lyrics:', error.message);
      if (!String(error.message).includes('ERR_ABORTED')) {
        this.handleWindowFailure(window, { message: error.message });
      }
    });
    return window;
  }

  // 页面加载或渲染进程失败后销毁坏窗口，下一次 show() 会重新创建。
  handleWindowFailure(window, failure) {
    if (this.window !== window) return;
    this.window = null;
    this.endDrag();
    if (this.isUsable(window)) {
      try {
        if (typeof window.destroy === 'function') window.destroy();
        else window.close();
      } catch (error) {
        console.error('Unable to destroy desktop lyrics window:', error.message);
      }
    }
    console.error('[desktop-lyrics] 歌词窗口已销毁以便重建:', failure?.message || '未知原因');
    this.notifyMain();
  }

  // 圆点单击播放/暂停：由歌词窗口发起，转发给主窗口处理
  requestTogglePlayback() {
    if (this.isUsable(this.mainWindow)) {
      this.mainWindow.webContents.send(CHANNELS.togglePlaybackRequest);
    }
  }

  // 默认整窗穿透；光标靠近拖动圆点时由渲染进程临时关闭穿透以接收拖动
  setPassthrough(ignore) {
    if (!this.isUsable(this.window)) return false;
    const next = Boolean(ignore);
    this.window.setIgnoreMouseEvents(next, { forward: next });
    return true;
  }

  // 穿透窗口无法收到鼠标按下，渲染进程在转发来的 mousemove 中检测左键后调用这里：
  // 主进程轮询真实光标位置并跟随移动，实现"单击穿透、拖动可拖"
  beginDrag() {
    if (this.store.settings.locked || !this.isUsable(this.window)) return false;
    const cursor = this.screen.getCursorScreenPoint();
    const { x, y } = this.window.getBounds();
    this.dragOffset = { x: cursor.x - x, y: cursor.y - y };
    this.lastCursor = cursor;
    this.idleSince = Date.now();
    if (!this.dragTimer) {
      this.dragTimer = setInterval(() => this.tickDrag(), 16);
      if (typeof this.dragTimer.unref === 'function') this.dragTimer.unref();
    }
    return true;
  }

  tickDrag() {
    if (!this.isUsable(this.window)) {
      this.endDrag();
      return;
    }
    const cursor = this.screen.getCursorScreenPoint();
    if (cursor.x !== this.lastCursor.x || cursor.y !== this.lastCursor.y) {
      this.lastCursor = cursor;
      this.idleSince = Date.now();
      this.window.setPosition(cursor.x - this.dragOffset.x, cursor.y - this.dragOffset.y);
      return;
    }
    // 光标长时间静止（多半已松开）时收尾，避免定时器常驻
    if (Date.now() - this.idleSince > 500) this.endDrag();
  }

  endDrag() {
    if (this.dragTimer) {
      clearInterval(this.dragTimer);
      this.dragTimer = null;
    }
    this.dragOffset = null;
    this.flushPosition();
  }

  schedulePositionSave() {
    if (!this.isUsable(this.window)) return;
    if (this.moveTimer) clearTimeout(this.moveTimer);
    this.moveTimer = setTimeout(() => {
      this.moveTimer = null;
      this.flushPosition();
    }, 250);
    if (typeof this.moveTimer.unref === 'function') this.moveTimer.unref();
  }

  flushPosition() {
    if (this.moveTimer) {
      clearTimeout(this.moveTimer);
      this.moveTimer = null;
    }
    if (!this.isUsable(this.window)) {
      this.store.flush();
      return;
    }
    const { x, y } = this.window.getBounds();
    const saved = this.store.settings.position;
    if (saved.x !== x || saved.y !== y) this.store.setPosition(x, y);
    // 拖动结束、隐藏或窗口关闭时立即落盘，其余高频移动由 store 防抖合并
    this.store.flush();
  }

  restoreVisibleBounds() {
    if (!this.isUsable(this.window)) return;
    const bounds = this.restoredBounds();
    this.window.setBounds(bounds);
    this.store.setPosition(bounds.x, bounds.y);
  }

  snapshot() {
    return {
      visible: this.isUsable(this.window) && this.window.isVisible(),
      locked: this.store.settings.locked,
      position: { ...this.store.settings.position },
      appearance: { ...this.store.settings.appearance },
      state: copyPlayback(this.playback),
    };
  }

  broadcast() {
    const snapshot = this.snapshot();
    if (this.isUsable(this.window)) this.window.webContents.send(CHANNELS.rendererUpdate, snapshot);
    this.notifyMain(snapshot);
    return snapshot;
  }

  notifyMain(snapshot = this.snapshot()) {
    if (this.isUsable(this.mainWindow)) {
      this.mainWindow.webContents.send(CHANNELS.settingsChanged, snapshot);
    }
  }

  show() {
    const window = this.createWindow();
    if (!window.isVisible()) window.showInactive();
    return this.broadcast();
  }

  hide() {
    this.flushPosition();
    if (this.isUsable(this.window)) this.window.hide();
    return this.broadcast();
  }

  setLocked(locked) {
    this.store.setLocked(locked);
    if (locked) this.endDrag();
    return this.broadcast();
  }

  updateAppearance(patch) {
    this.store.updateAppearance(patch);
    this.applyWindowWidth();
    return this.broadcast();
  }

  // 调整歌词框宽度期间显示辅助边框，松开滑块后隐藏；不持久化
  setBoundsGuide(visible) {
    if (!this.isUsable(this.window)) return false;
    this.window.webContents.send(CHANNELS.boundsGuide, visible === true);
    return true;
  }

  // 宽度变化时按对齐方式决定伸缩方向：居中左右同时变，左对齐向右变，右对齐向左变
  applyWindowWidth() {
    if (!this.isUsable(this.window)) return;
    const { windowWidth: desiredWidth, alignment } = this.store.settings.appearance;
    const bounds = this.window.getBounds();
    if (bounds.width === desiredWidth) return;
    const display = this.screen.getDisplayMatching(bounds);
    const area = display?.workArea;
    const width = area ? Math.min(desiredWidth, area.width) : desiredWidth;
    let x;
    if (alignment === 'left') {
      x = bounds.x;
    } else if (alignment === 'right') {
      x = bounds.x + bounds.width - width;
    } else {
      x = Math.round(bounds.x + (bounds.width - width) / 2);
    }
    if (area) {
      const maxX = Math.max(area.x, area.x + area.width - width);
      x = Math.min(Math.max(x, area.x), maxX);
    }
    this.window.setBounds({ x, y: bounds.y, width, height: bounds.height });
    this.store.setPosition(x, bounds.y);
  }

  syncState(state) {
    this.playback = validatePlaybackState(state);
    // 播放进度高频同步（约 12Hz），只推给歌词窗口，
    // 避免主窗口控件被反复重渲染
    const snapshot = this.snapshot();
    if (this.isUsable(this.window)) {
      this.window.webContents.send(CHANNELS.rendererUpdate, snapshot);
    }
    return snapshot;
  }

  closeWindow() {
    this.closing = true;
    this.endDrag();
    if (this.isUsable(this.window)) this.window.close();
    this.window = null;
  }

  // 退出前同步落盘：设置文件写盘已防抖，此处清空待写状态并立即写入
  flush() {
    return this.store.flush();
  }

  // 应用退出专用：保留 IPC 注册直到进程结束，避免主窗口尾随轮询出现“无处理器”报错
  shutdown() {
    this.closeWindow();
    this.flush();
  }

  dispose() {
    this.closeWindow();
    this.flush();
    this.unregisterIpc();
  }
}

module.exports = {
  CHANNELS,
  DesktopLyricsController,
  DEFAULT_ALLOWED_PERMISSIONS,
  EXTERNAL_URL_ALLOWLIST,
  applyPermissionPolicy,
  createPermissionHandler,
  isAllowedExternalUrl,
};
