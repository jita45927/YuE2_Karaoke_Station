const assert = require('node:assert/strict');
const os = require('node:os');
const test = require('node:test');

const { AutoUpdateController, CHANNELS } = require('../updateController.cjs');

const SHA256 = 'a'.repeat(64);

function manifest(overrides = {}) {
  return {
    version: '1.0.0-dev.11',
    notes: '修复若干问题',
    released_at: '2026-12-12',
    installers: {
      'win32-x64': {
        name: 'YuE2-Karaoke-Station-1.0.0-dev.11-setup.exe',
        urls: ['https://gitee.com/matt8469/yu-e2_-karaoke_-station/releases/download/v1.0.0-dev.11/setup.exe'],
        sha256: SHA256,
        size: 1024,
      },
    },
    ...overrides,
  };
}

function createHarness({ version = '1.0.0-dev.10', fetchImpl, isPackaged = true, manifestUrls } = {}) {
  const handlers = new Map();
  const messages = [];
  const app = {
    isPackaged,
    getVersion: () => version,
    getPath: () => os.tmpdir(),
    quit: () => {},
  };
  const ipcMain = { handle: (channel, fn) => handlers.set(channel, fn) };
  const window = {
    isDestroyed: () => false,
    webContents: { send: (channel, payload) => messages.push({ channel, payload }) },
  };
  const controller = new AutoUpdateController({
    app,
    ipcMain,
    getMainWindow: () => window,
    assertSender: () => true,
    fetchImpl,
    spawnImpl: () => {
      throw new Error('测试中不应启动安装程序');
    },
    manifestUrls: manifestUrls || ['https://gitee.com/manifest.json'],
    now: () => 12345,
    allowUnpackaged: false,
  });
  controller.registerIpc();
  return { controller, handlers, messages };
}

function okResponse(payload) {
  return { ok: true, status: 200, json: async () => payload };
}

test('发现新版本时进入 available 并广播状态', async () => {
  const { controller, messages } = createHarness({ fetchImpl: async () => okResponse(manifest()) });
  const state = await controller.check();
  assert.equal(state.status, 'available');
  assert.equal(state.latest_version, '1.0.0-dev.11');
  assert.equal(state.installer_name, 'YuE2-Karaoke-Station-1.0.0-dev.11-setup.exe');
  assert.equal(state.error, '');
  assert.ok(messages.some((item) => item.channel === CHANNELS.status && item.payload.status === 'available'));
});

test('清单首选地址失败时回落到备用地址', async () => {
  const urls = ['https://gitee.com/primary.json', 'https://raw.githubusercontent.com/fallback.json'];
  let calls = 0;
  const { controller } = createHarness({
    manifestUrls: urls,
    fetchImpl: async () => {
      calls += 1;
      if (calls === 1) throw new Error('network down');
      return okResponse(manifest());
    },
  });
  const state = await controller.check();
  assert.equal(state.status, 'available');
  assert.equal(state.source, urls[1]);
});

test('版本相同时标记为已是最新', async () => {
  const { controller } = createHarness({
    version: '1.0.0-dev.11',
    fetchImpl: async () => okResponse(manifest()),
  });
  const state = await controller.check();
  assert.equal(state.status, 'up-to-date');
});

test('所有清单地址都失败时返回错误', async () => {
  const { controller } = createHarness({
    fetchImpl: async () => ({ ok: false, status: 503 }),
  });
  const state = await controller.check();
  assert.equal(state.status, 'error');
  assert.match(state.error, /检查更新失败/);
});

test('开发模式不检查更新', async () => {
  const { controller } = createHarness({
    isPackaged: false,
    fetchImpl: async () => okResponse(manifest()),
  });
  const state = await controller.check();
  assert.equal(state.status, 'unsupported');
});

test('未发现更新时直接下载不会改变状态', async () => {
  const { controller } = createHarness({ fetchImpl: async () => okResponse(manifest()) });
  const state = await controller.download();
  assert.equal(state.status, 'idle');
});

test('安装包地址不在白名单时拒绝下载', async () => {
  const evil = manifest();
  evil.installers['win32-x64'].urls = ['https://evil.example/setup.exe'];
  const { controller } = createHarness({ fetchImpl: async () => okResponse(evil) });
  await controller.check();
  const state = await controller.download();
  assert.equal(state.status, 'error');
  assert.match(state.error, /不在受信任范围/);
});

test('未下载完成时不会启动安装程序', async () => {
  const { controller } = createHarness({ fetchImpl: async () => okResponse(manifest()) });
  await controller.check();
  const state = controller.install();
  assert.equal(state.status, 'available');
});

test('IPC 处理器返回当前状态', async () => {
  const { handlers } = createHarness({ fetchImpl: async () => okResponse(manifest()) });
  const state = await handlers.get(CHANNELS.getState)({});
  assert.equal(state.current_version, '1.0.0-dev.10');
  assert.equal(state.supported, true);
});
