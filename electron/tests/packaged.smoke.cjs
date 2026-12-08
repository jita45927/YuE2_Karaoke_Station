const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { findFreePort } = require('../backendRuntime.cjs');

const projectRoot = path.resolve(__dirname, '..', '..');
const executable = process.argv[2] || path.join(
  projectRoot,
  'release',
  'win-unpacked',
  'YuE2 Karaoke Station.exe',
);
// 端口在 run() 中动态分配，避免与已安装版本或其他冒烟实例抢占固定端口
let port = 0;
let backendPort = 0;
let backendUrl = '';
const temporaryRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-packaged-smoke-'));
const userDataPath = path.join(temporaryRoot, 'user-data');
let browserConnection = null;

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function waitFor(check, label, timeout = 30000) {
  const deadline = Date.now() + timeout;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const result = await check();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await delay(150);
  }
  throw lastError || new Error(`等待超时：${label}`);
}

class CdpConnection {
  constructor(url) {
    this.url = url;
    this.socket = null;
    this.nextId = 1;
    this.pending = new Map();
  }

  async open() {
    this.socket = new WebSocket(this.url);
    this.socket.addEventListener('message', (event) => {
      const message = JSON.parse(String(event.data));
      if (!message.id) return;
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id);
      clearTimeout(pending.timeout);
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result || {});
    });
    await new Promise((resolve, reject) => {
      this.socket.addEventListener('open', resolve, { once: true });
      this.socket.addEventListener('error', reject, { once: true });
    });
    return this;
  }

  call(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP 超时：${method}`));
      }, 15000);
      this.pending.set(id, { resolve, reject, timeout });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.call('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description || '页面脚本执行失败');
    }
    return result.result?.value;
  }

  close() {
    if (this.socket && this.socket.readyState < WebSocket.CLOSING) this.socket.close();
  }
}

async function targets() {
  const response = await fetch(`http://127.0.0.1:${port}/json/list`, {
    signal: AbortSignal.timeout(1200),
  });
  return response.json();
}

async function connectPage(suffix) {
  const target = await waitFor(async () => {
    const pages = await targets();
    return pages.find((item) => item.type === 'page' && item.url.includes(suffix));
  }, `页面 ${suffix}`, 45000);
  return new CdpConnection(target.webSocketDebuggerUrl).open();
}

async function connectBrowser() {
  const response = await fetch(`http://127.0.0.1:${port}/json/version`, {
    signal: AbortSignal.timeout(1500),
  });
  const version = await response.json();
  return new CdpConnection(version.webSocketDebuggerUrl).open();
}

async function launch() {
  const env = {
    ...process.env,
    KARAOKE_BACKEND_PORT: String(backendPort),
    KARAOKE_SMOKE: '1',
    KARAOKE_SMOKE_ALLOW_PACKAGED: '1',
  };
  delete env.ELECTRON_RENDERER_URL;
  delete env.KARAOKE_BACKEND_EXTERNAL;
  delete env.KARAOKE_DATA_DIR;
  const child = spawn(executable, [
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${userDataPath}`,
  ], {
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: false,
  });
  child.stdout.on('data', (chunk) => console.log(`[packaged] ${chunk.toString().trim()}`));
  child.stderr.on('data', (chunk) => console.error(`[packaged] ${chunk.toString().trim()}`));
  return child;
}

function seedLibrary() {
  const songId = 'packaged-smoke-song';
  const target = path.join(userDataPath, 'data', 'music', songId);
  fs.mkdirSync(target, { recursive: true });
  const frame = Buffer.concat([Buffer.from('fffb9000', 'hex'), Buffer.alloc(413)]);
  fs.writeFileSync(path.join(target, '便携曲库恢复验证.mp3'), frame);
  fs.writeFileSync(path.join(target, '便携曲库恢复验证.lrc'), '[00:00.00]便携歌词已恢复\n', 'utf8');
  fs.writeFileSync(path.join(target, 'lyrics.txt'), '便携歌词已恢复\n', 'utf8');
  const now = new Date().toISOString();
  fs.writeFileSync(path.join(target, 'manifest.json'), JSON.stringify({
    version: 1,
    id: songId,
    title: '便携曲库恢复验证',
    created_at: now,
    updated_at: now,
    status: 'ready',
    lyrics_status: 'ready',
    duration_seconds: 0.026,
    audio: '便携曲库恢复验证.mp3',
    lyrics: {
      status: 'ready',
      updated_at: now,
      lines: [{ start_seconds: 0, text: '便携歌词已恢复', estimated: false, confidence: 1 }],
      low_confidence_line_indexes: [],
    },
    files: [],
  }), 'utf8');
}

async function fillAndSaveSettings(page) {
  // 设置读取完成前保存按钮处于禁用状态，必须等它可用再点击
  await waitFor(
    () => page.evaluate("Boolean(document.querySelector('.save-button') && !document.querySelector('.save-button').disabled)"),
    '设置加载完成',
  );
  await page.evaluate(`(() => {
    const values = {
      'RunningHub Workflow ID': 'mock-workflow',
      'RunningHub API Key': 'packaged-mock-runninghub-key',
      'OpenAI Base URL': 'https://llm.invalid/v1',
      'OpenAI 模型': 'packaged-mock-model',
      'OpenAI API Key': 'packaged-mock-llm-key',
    };
    for (const [label, value] of Object.entries(values)) {
      const input = document.querySelector('[aria-label="' + label + '"]');
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    document.querySelector('.save-button').click();
  })()`);
  await waitFor(
    () => page.evaluate("Boolean(document.querySelector('.settings-message.success'))"),
    '服务设置保存',
  );
  const publicBody = await page.evaluate(`fetch('${backendUrl}/api/settings').then(async response => ({
    body: await response.text(), status: response.status
  }))`);
  assert.equal(publicBody.status, 200);
  const publicSettings = JSON.parse(publicBody.body);
  assert.equal(publicSettings.has_runninghub_key, true);
  assert.equal(publicSettings.has_llm_key, true);
  assert.equal(publicBody.body.includes('packaged-mock-runninghub-key'), false);
  assert.equal(publicBody.body.includes('packaged-mock-llm-key'), false);
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"RunningHub API Key\"]').value"), '');
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"OpenAI API Key\"]').value"), '');
}

async function setPreferences(page) {
  await page.evaluate(`(() => {
    document.querySelector('[aria-label="关闭设置"]').click();
    document.querySelector('button[aria-label^="播放模式："]').click();
    const volume = document.querySelector('[aria-label="音量大小"]');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(volume, '0.37');
    volume.dispatchEvent(new Event('input', { bubbles: true }));
    const equalizer = document.querySelector('[aria-label="均衡器预设"]');
    equalizer.value = 'rock';
    equalizer.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  const preferences = await page.evaluate(`JSON.parse(localStorage.getItem('yue2.player.preferences.v1'))`);
  assert.equal(preferences.mode, 'repeat-one');
  assert.equal(preferences.volume, 0.37);
  assert.equal(
    await page.evaluate("JSON.parse(localStorage.getItem('yue2.player.eq-preset.v1')).preset"),
    'rock',
  );
}

async function verifyDesktopLyrics() {
  const main = await connectPage('index.html');
  // 主窗口每 80ms 用真实播放状态同步桌面歌词，因此必须播放种子歌曲，
  // 直接注入 syncState 会被下一次真实同步覆盖。
  await main.evaluate(`[...document.querySelectorAll('.song-title')]
    .find((node) => node.textContent === '便携曲库恢复验证')
    .closest('button').click()`);
  await waitFor(
    () => main.evaluate("[...document.querySelectorAll('.lyrics-viewport li span')].some(node => node.textContent === '便携歌词已恢复')"),
    '种子歌曲歌词载入',
  );
  // 主界面按钮应能直接显示/隐藏桌面歌词，无需进入设置
  assert.equal(
    await main.evaluate("document.querySelector('.lyrics-button')?.getAttribute('aria-label') ?? ''"),
    '显示桌面歌词',
  );
  await main.evaluate("document.querySelector('.lyrics-button').click()");
  await waitFor(
    () => main.evaluate("document.querySelector('.lyrics-button')?.getAttribute('aria-label') === '隐藏桌面歌词'"),
    '主界面桌面歌词按钮切换',
  );
  await main.evaluate(`window.karaoke.desktopLyrics.updateAppearance({ fontSize: 45 })`);
  const lyrics = await connectPage('desktop-lyrics.html');
  await waitFor(
    () => lyrics.evaluate("document.querySelector('[data-testid=current-line]')?.textContent?.trim() === '便携歌词已恢复'"),
    '便携包桌面歌词同步',
  );
  assert.equal(
    await lyrics.evaluate("document.querySelector('main').style.getPropertyValue('--lyrics-size')"),
    '45px',
  );
  lyrics.close();
  main.close();
}

async function stopApp() {
  try {
    browserConnection = await connectBrowser();
    await browserConnection.call('Browser.close');
  } catch {
    // 启动失败时没有可关闭的浏览器；临时目录会在进程结束后尽力清理。
  } finally {
    browserConnection?.close();
    browserConnection = null;
  }
  await waitFor(async () => {
    try {
      await fetch(`${backendUrl}/api/health`, { signal: AbortSignal.timeout(500) });
      return false;
    } catch {
      return true;
    }
  }, '后端 sidecar 退出', 30000);
}

async function run() {
  assert.equal(process.platform, 'win32', '便携包 smoke 必须在 Windows 上运行');
  assert.ok(fs.existsSync(executable), `便携包不存在：${executable}`);

  // CDP 与后端端口优先使用显式环境变量，否则各取一个系统空闲端口且保证两者不同
  const configuredCdpPort = Number(process.env.KARAOKE_SMOKE_CDP_PORT);
  port = configuredCdpPort > 0 ? configuredCdpPort : await findFreePort();
  const configuredBackendPort = Number(process.env.KARAOKE_SMOKE_BACKEND_PORT);
  backendPort = configuredBackendPort > 0 ? configuredBackendPort : await findFreePort();
  while (backendPort === port) backendPort = await findFreePort();
  backendUrl = `http://127.0.0.1:${backendPort}`;

  seedLibrary();

  await launch();
  let page = await connectPage('index.html');
  await waitFor(
    () => page.evaluate("Boolean(document.querySelector('.chat-panel') && document.querySelector('.lyrics-panel'))"),
    '生产主窗口集成',
  );
  assert.equal(await page.evaluate("typeof window.require"), 'undefined');
  await waitFor(() => page.evaluate(`(async () => {
    const runtime = await window.karaoke.getRuntimeInfo();
    const response = await fetch(runtime.backend_url + '/api/health');
    if (!response.ok) throw new Error('后端健康检查 HTTP ' + response.status);
    return (await response.json()).status === 'ok';
  })()`), '生产后端 sidecar');
  await waitFor(
    () => page.evaluate("document.querySelector('.service-status.online') !== null"),
    '主窗口服务连接状态',
  );
  await waitFor(
    () => page.evaluate("[...document.querySelectorAll('.song-title')].some(node => node.textContent === '便携曲库恢复验证')"),
    '全新目录曲库读取',
  );
  await page.evaluate("document.querySelector('[aria-label=\"应用设置\"]').click()");
  await waitFor(() => page.evaluate("Boolean(document.querySelector('.settings-dialog'))"), '设置窗口');
  assert.equal(await page.evaluate("Boolean(document.querySelector('.desktop-lyrics-controls'))"), true);
  await fillAndSaveSettings(page);
  await setPreferences(page);
  await verifyDesktopLyrics();
  page.close();
  await stopApp();

  await launch();
  page = await connectPage('index.html');
  await waitFor(
    () => page.evaluate("[...document.querySelectorAll('.song-title')].some(node => node.textContent === '便携曲库恢复验证')"),
    '重启后的曲库恢复',
  );
  assert.match(
    await page.evaluate("document.querySelector('button[aria-label^=\"播放模式：\"]').getAttribute('aria-label')"),
    /单曲循环/,
  );
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"音量大小\"]').value"), '0.37');
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"均衡器预设\"]').value"), 'rock');
  await page.evaluate("document.querySelector('[aria-label=\"应用设置\"]').click()");
  await waitFor(
    () => page.evaluate("document.querySelectorAll('.service-settings small.configured').length === 2"),
    '重启后的 has_key 状态',
  );
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"RunningHub API Key\"]').value"), '');
  assert.equal(await page.evaluate("document.querySelector('[aria-label=\"OpenAI API Key\"]').value"), '');
  await page.evaluate("document.querySelector('[aria-label=\"关闭设置\"]').click()");
  const restored = await page.evaluate('window.karaoke.desktopLyrics.show()');
  assert.equal(restored.appearance.fontSize, 45);
  assert.ok(fs.existsSync(path.join(userDataPath, 'data', 'settings.json')));
  page.close();
  await stopApp();

  console.log(JSON.stringify({
    ok: true,
    executable,
    checks: [
      '全新用户目录启动生产渲染与 Electron 后端 sidecar',
      'ChatPanel、LyricsPanel、设置和桌面歌词控制已挂载',
      '设置保存且公开响应不回显密钥，密钥框保持为空',
      '曲库、音量、播放模式和均衡器偏好重启恢复',
      '桌面歌词同步、外观修改与重启恢复',
      '运行数据写入可写用户数据目录',
    ],
    credentials: '仅使用临时 mock 值，未访问付费服务',
  }, null, 2));
}

const timeout = setTimeout(() => {
  console.error('便携包 smoke 总超时');
  process.exitCode = 1;
  void stopApp().finally(() => process.exit(1));
}, 180000);

run()
  .catch((error) => {
    process.exitCode = 1;
    console.error(error);
  })
  .finally(async () => {
    clearTimeout(timeout);
    await stopApp();
    try { fs.rmSync(temporaryRoot, { recursive: true, force: true }); } catch { /* 可由系统稍后清理临时目录。 */ }
  });
