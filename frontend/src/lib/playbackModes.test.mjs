import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_PLAYER_PREFERENCES,
  formatPlaybackTime,
  getPlayableSongs,
  getSongForStep,
  getSongOnEnded,
  readPlayerPreferences,
  writePlayerPreferences,
} from './playbackModes.ts';

function song(id, overrides = {}) {
  return {
    id,
    status: 'ready',
    audio_url: `/api/songs/${id}/audio`,
    ...overrides,
  };
}

const library = [song('newest'), song('middle'), song('oldest')];

test('曲库只把已就绪且有音频的项目纳入播放队列', () => {
  const candidates = [
    song('ready'),
    song('generating', { status: 'generating', audio_url: null }),
    song('failed', { status: 'failed', audio_url: null }),
    song('missing-audio', { audio_url: null }),
  ];
  assert.deepEqual(getPlayableSongs(candidates).map((item) => item.id), ['ready']);
});

test('空列表和空播放队列在所有模式下都安全停止', () => {
  for (const mode of ['sequential', 'repeat-one', 'shuffle']) {
    assert.equal(getSongOnEnded([], null, mode), null);
    assert.equal(getSongForStep([], null, 1, mode), null);
    assert.equal(getSongOnEnded([song('pending', { status: 'generating' })], null, mode), null);
  }
});

test('顺序播放自然结束后前进，并在列表末尾停止', () => {
  assert.equal(getSongOnEnded(library, 'newest', 'sequential'), 'middle');
  assert.equal(getSongOnEnded(library, 'middle', 'sequential'), 'oldest');
  assert.equal(getSongOnEnded(library, 'oldest', 'sequential'), null);
});

test('手动上一首和下一首不越界，未选歌时选择边界歌曲', () => {
  assert.equal(getSongForStep(library, 'newest', 1, 'sequential'), 'middle');
  assert.equal(getSongForStep(library, 'middle', -1, 'sequential'), 'newest');
  assert.equal(getSongForStep(library, 'newest', -1, 'sequential'), null);
  assert.equal(getSongForStep(library, null, 1, 'sequential'), 'newest');
  assert.equal(getSongForStep(library, null, -1, 'sequential'), 'oldest');
});

test('单曲循环只重播自然结束的当前曲，手动切歌仍向前', () => {
  assert.equal(getSongOnEnded(library, 'middle', 'repeat-one'), 'middle');
  assert.equal(getSongForStep(library, 'middle', 1, 'repeat-one'), 'oldest');
});

test('随机播放多首时避免立即重复，单首时允许重播', () => {
  for (const randomValue of [0, 0.25, 0.75, 0.999999, 1, -1, Number.NaN]) {
    const next = getSongOnEnded(library, 'middle', 'shuffle', () => randomValue);
    assert.ok(next === 'newest' || next === 'oldest');
    assert.notEqual(next, 'middle');
  }
  assert.equal(getSongOnEnded([song('only')], 'only', 'shuffle', () => 0.8), 'only');
});

test('音量与模式偏好序列化后可恢复，异常存储回退到默认值', () => {
  const serialized = writePlayerPreferences({ volume: 0.35, mode: 'shuffle' });
  assert.deepEqual(readPlayerPreferences(serialized), { volume: 0.35, mode: 'shuffle' });
  assert.deepEqual(readPlayerPreferences('{broken'), DEFAULT_PLAYER_PREFERENCES);
  assert.deepEqual(readPlayerPreferences('{"volume":4,"mode":"unknown"}'), {
    volume: 1,
    mode: 'sequential',
  });
  assert.deepEqual(readPlayerPreferences('{"volume":-2,"mode":"repeat-one"}'), {
    volume: 0,
    mode: 'repeat-one',
  });
});

test('时间显示处理空值、进位和非法输入', () => {
  assert.equal(formatPlaybackTime(0), '00:00');
  assert.equal(formatPlaybackTime(65.9), '01:05');
  assert.equal(formatPlaybackTime(3600), '60:00');
  assert.equal(formatPlaybackTime(Number.NaN), '--:--');
  assert.equal(formatPlaybackTime(-1), '--:--');
});
