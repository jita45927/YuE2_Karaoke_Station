const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const {
  AutoUpdateController,
  CHANNELS,
  clearPendingUpdate,
  isUpdateFailure,
  pendingUpdatePath,
  readPendingUpdate,
} = require('../updateController.cjs');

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

function createHarness({
  version = '1.0.0-dev.10',
  fetchImpl,
  isPackaged = true,
  manifestUrls,
  portable = false,
  userDataDir,
  spawnImpl,
  prepareInstall,
  quitDelayMs = 10,
} = {}) {
  const handlers = new Map();
  const messages = [];
  const userDataPath = userDataDir || fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-update-'));
  let quitCount = 0;
  const app = {
    isPackaged,
    getVersion: () => version,
    getPath: () => userDataPath,
    quit: () => { quitCount += 1; },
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
    spawnImpl: spawnImpl || (() => {
      throw new Error('测试中不应启动安装程序');
    }),
    prepareInstall,
    quitDelayMs,
    manifestUrls: manifestUrls || ['https://gitee.com/manifest.json'],
    now: () => 12345,
    allowUnpackaged: false,
    portable,
  });
  controller.registerIpc();
  return { controller, handlers, messages, userDataPath, quitCount: () => quitCount };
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

test('便携版不参与自动更新，避免静默安装到默认目录产生第二份安装', async () => {
  const { controller } = createHarness({
    portable: true,
    fetchImpl: async () => okResponse(manifest()),
  });
  assert.equal(controller.supported, false);
  const state = await controller.check();
  assert.equal(state.status, 'unsupported');
  assert.match(state.error, /便携版/);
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

test('待确认更新记录可读写，并按版本判断安装是否失败', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-pending-'));
  assert.equal(readPendingUpdate(dir), null);
  fs.writeFileSync(
    pendingUpdatePath(dir),
    JSON.stringify({ target_version: '1.0.0', installer_name: 'setup.exe' }),
    'utf8',
  );
  const pending = readPendingUpdate(dir);
  assert.equal(pending.target_version, '1.0.0');
  assert.equal(isUpdateFailure('1.0.0-dev.16', pending), true);
  assert.equal(isUpdateFailure('1.0.0', pending), false);
  clearPendingUpdate(dir);
  assert.equal(readPendingUpdate(dir), null);
});

test('启动安装前写入待确认记录、终止 sidecar 并退出应用', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-install-'));
  const installer = path.join(dir, 'setup.exe');
  fs.writeFileSync(installer, 'stub');
  let spawned = null;
  let prepared = false;
  const { controller, quitCount } = createHarness({
    fetchImpl: async () => okResponse(manifest()),
    prepareInstall: () => { prepared = true; },
    spawnImpl: (file, args) => {
      spawned = { file, args };
      return { unref: () => {} };
    },
    userDataDir: dir,
  });
  await controller.check();
  controller.state = { ...controller.state, status: 'ready' };
  controller.manifest = { version: '1.0.0-dev.11' };
  controller.installerPath = installer;

  const state = controller.install();
  assert.equal(state.status, 'installing');
  assert.equal(prepared, true);
  assert.equal(spawned.file, installer);
  assert.deepEqual(spawned.args, ['--updated', '/S', '--force-run']);
  assert.equal(readPendingUpdate(dir).target_version, '1.0.0-dev.11');

  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(quitCount(), 1);
});

test('无法启动安装程序时清理待确认记录并保留应用', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-install-fail-'));
  const installer = path.join(dir, 'setup.exe');
  fs.writeFileSync(installer, 'stub');
  const { controller, quitCount } = createHarness({
    fetchImpl: async () => okResponse(manifest()),
    spawnImpl: () => { throw new Error('elevation required'); },
    userDataDir: dir,
  });
  await controller.check();
  controller.state = { ...controller.state, status: 'ready' };
  controller.manifest = { version: '1.0.0-dev.11' };
  controller.installerPath = installer;

  const state = controller.install();
  assert.equal(state.status, 'error');
  assert.match(state.error, /无法启动安装程序/);
  assert.equal(readPendingUpdate(dir), null);
  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(quitCount(), 0);
});
