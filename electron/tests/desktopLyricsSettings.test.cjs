const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {
  DEFAULT_APPEARANCE,
  normalizeSettings,
  restoreWindowBounds,
  validateAppearancePatch,
  validatePlaybackState,
} = require('../desktopLyricsSettings.cjs');
const { DesktopLyricsStore } = require('../desktopLyricsStore.cjs');

const primary = { x: 0, y: 0, width: 1920, height: 1040 };

function temporaryDirectory() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'yue2-lyrics-settings-'));
}

test('损坏设置回退默认值，合法外观和锁定状态被保留', () => {
  assert.deepEqual(normalizeSettings(null).appearance, DEFAULT_APPEARANCE);
  const normalized = normalizeSettings({
    position: { x: 120.4, y: -30.2 },
    appearance: {
      fontSize: 43.6,
      color: '#A1B2C3',
      opacity: 0.45,
      strokeWidth: 3.5,
      strokeColor: '#010203',
      shadow: false,
      shadowBlur: 20,
    },
    locked: true,
  });
  assert.deepEqual(normalized.position, { x: 120, y: -30 });
  assert.deepEqual(normalized.appearance, {
    fontSize: 44,
    color: '#a1b2c3',
    opacity: 0.45,
    strokeWidth: 3.5,
    strokeColor: '#010203',
    shadow: false,
    shadowBlur: 20,
    windowWidth: 700,
    alignment: 'center',
  });
  assert.equal(normalized.locked, true);

  const incomplete = normalizeSettings({ position: { x: 100 }, appearance: { opacity: 99 } });
  assert.deepEqual(incomplete.position, { x: null, y: null });
  assert.equal(incomplete.appearance.opacity, DEFAULT_APPEARANCE.opacity);
});

test('外观 IPC 参数逐字段校验并拒绝未知字段', () => {
  assert.deepEqual(validateAppearancePatch({ fontSize: 36.7, color: '#ABCDEF' }), {
    fontSize: 37,
    color: '#abcdef',
  });
  assert.deepEqual(validateAppearancePatch({ windowWidth: 900.6, alignment: 'left' }), {
    windowWidth: 901,
    alignment: 'left',
  });
  assert.throws(() => validateAppearancePatch({ windowWidth: 100 }), /360 到 1600/);
  assert.throws(() => validateAppearancePatch({ alignment: 'justify' }), /left、center 或 right/);
  assert.throws(() => validateAppearancePatch(null), /对象/);
  assert.throws(() => validateAppearancePatch({ fontSize: 500 }), /18 到 45/);
  assert.throws(() => validateAppearancePatch({ opacity: Number.NaN }), /0.15 到 1/);
  assert.throws(() => validateAppearancePatch({ color: 'red' }), /#RRGGBB/);
  assert.throws(() => validateAppearancePatch({ shadow: 1 }), /布尔值/);
  assert.throws(() => validateAppearancePatch({ audioUrl: 'file:///secret.mp3' }), /不支持/);
});

test('播放状态 IPC 只保留当前行和下一行，不传递音频或完整歌词数组', () => {
  const validated = validatePlaybackState({
    song_id: 'song-1',
    status: 'ready',
    playing: true,
    position_seconds: 12.5,
    current_line: { text: '当前行', start_seconds: 10, confidence: 0.2 },
    next_line: { text: '下一行', start_seconds: 15 },
    lines: [{ text: '不应保留', start_seconds: 0 }],
    audio_url: 'file:///audio.mp3',
  });
  assert.deepEqual(validated, {
    song_id: 'song-1',
    status: 'ready',
    playing: true,
    position_seconds: 12.5,
    current_line: { text: '当前行', start_seconds: 10 },
    next_line: { text: '下一行', start_seconds: 15 },
    lyrics_pending: false,
  });
  assert.throws(() => validatePlaybackState({ ...validated, status: 'unknown' }), /歌词状态/);
  assert.throws(() => validatePlaybackState({ ...validated, playing: 'yes' }), /布尔值/);
  assert.throws(() => validatePlaybackState({ ...validated, current_line: { text: 1, start_seconds: 2 } }), /text/);
});

test('无保存位置时位于主屏底部，越屏位置被纠正到可见工作区', () => {
  const initial = restoreWindowBounds({ x: null, y: null }, [primary], primary);
  assert.deepEqual(initial, { x: 610, y: 846, width: 700, height: 130 });

  const restored = restoreWindowBounds({ x: 9000, y: -8000 }, [primary], primary);
  assert.deepEqual(restored, { x: 1220, y: 0, width: 700, height: 130 });

  const secondary = { x: 1920, y: 0, width: 1600, height: 900 };
  const onSecondary = restoreWindowBounds({ x: 2000, y: 100 }, [primary, secondary], primary);
  assert.deepEqual(onSecondary, { x: 2000, y: 100, width: 700, height: 130 });

  const smallerScreen = { x: 0, y: 0, width: 800, height: 600 };
  const clampedSize = restoreWindowBounds(null, [smallerScreen], smallerScreen);
  assert.deepEqual(clampedSize, { x: 50, y: 406, width: 700, height: 130 });
});

test('位置、外观和锁定原子持久化并可供新实例恢复', (t) => {
  const directory = temporaryDirectory();
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'nested', 'desktop-lyrics.json');
  const store = new DesktopLyricsStore(file);
  store.setPosition(321, 234);
  store.updateAppearance({ fontSize: 44, color: '#FFEEAA', opacity: 0.66, shadow: false });
  store.setLocked(true);
  store.flush();

  const restored = new DesktopLyricsStore(file).snapshot();
  assert.deepEqual(restored.position, { x: 321, y: 234 });
  assert.equal(restored.appearance.fontSize, 44);
  assert.equal(restored.appearance.color, '#ffeeaa');
  assert.equal(restored.appearance.opacity, 0.66);
  assert.equal(restored.appearance.shadow, false);
  assert.equal(restored.locked, true);
  assert.throws(() => store.setPosition(Infinity, 0), /有限数字/);
  assert.throws(() => store.setLocked('true'), /布尔值/);
});

test('位置和外观合并写盘：防抖期间不落盘，超时或 flush 后立即可读', async (t) => {
  const directory = temporaryDirectory();
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'desktop-lyrics.json');
  const store = new DesktopLyricsStore(file);

  store.setPosition(10, 20);
  store.updateAppearance({ fontSize: 40 });
  // 防抖窗口内不应写盘，内存状态已更新
  assert.equal(fs.existsSync(file), false);
  assert.deepEqual(store.settings.position, { x: 10, y: 20 });

  // 等待超过 200ms 尾随窗口后，定时器写出新值
  await new Promise((resolve) => setTimeout(resolve, 300));
  const debounced = new DesktopLyricsStore(file).snapshot();
  assert.deepEqual(debounced.position, { x: 10, y: 20 });
  assert.equal(debounced.appearance.fontSize, 40);

  // 再次修改后立即读文件仍是旧值；flush() 同步落盘后可读到新值
  store.setPosition(30, 40);
  assert.deepEqual(new DesktopLyricsStore(file).snapshot().position, { x: 10, y: 20 });
  assert.equal(store.flush(), true);
  assert.deepEqual(new DesktopLyricsStore(file).snapshot().position, { x: 30, y: 40 });
});

test('写盘失败时保留内存状态且不向调用方抛错', (t) => {
  const directory = temporaryDirectory();
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const blocker = path.join(directory, 'blocked');
  fs.writeFileSync(blocker, 'not-a-directory');
  const store = new DesktopLyricsStore(path.join(blocker, 'desktop-lyrics.json'));

  assert.doesNotThrow(() => store.setPosition(12, 34));
  assert.doesNotThrow(() => store.updateAppearance({ fontSize: 30 }));
  assert.doesNotThrow(() => store.setLocked(true));
  assert.deepEqual(store.settings.position, { x: 12, y: 34 });
  assert.equal(store.settings.appearance.fontSize, 30);
  assert.equal(store.settings.locked, true);
  assert.ok(store.lastSaveError instanceof Error);
  // 立即落盘一次并清空待写定时器，避免测试结束后残留写盘计划
  assert.equal(store.flush(), false);
});
