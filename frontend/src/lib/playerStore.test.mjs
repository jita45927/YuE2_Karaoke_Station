import test from 'node:test';
import assert from 'node:assert/strict';
import { get } from 'svelte/store';
import {
  bindAudio,
  currentLyricIndex,
  getActualPlaybackState,
  handleAssistantEvent,
  handlePlaybackEvent,
  load,
  lyricsState,
  playSongById,
  playerError,
  songs,
  stop,
} from './playerStore.ts';

function song(id, overrides = {}) {
  const now = new Date().toISOString();
  return {
    id,
    title: id,
    status: 'ready',
    lyrics_status: 'missing',
    duration_seconds: 120,
    audio_url: `/api/songs/${id}/audio`,
    lyrics_url: null,
    created_at: now,
    updated_at: now,
    error: null,
    ...overrides,
  };
}

class FakeAudio {
  constructor() {
    this.listeners = new Map();
    this.src = '';
    this.currentTime = 0;
    this.duration = 120;
    this.volume = 1;
    this.muted = false;
    this.paused = true;
    this.ended = false;
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? new Set();
    listeners.add(listener);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type, listener) {
    this.listeners.get(type)?.delete(listener);
  }

  emit(type) {
    for (const listener of this.listeners.get(type) ?? []) listener();
  }

  removeAttribute(name) {
    if (name === 'src') this.src = '';
  }

  load() {}

  async play() {
    this.paused = false;
    this.ended = false;
    this.emit('play');
  }

  pause() {
    if (this.paused) return;
    this.paused = true;
    this.emit('pause');
  }
}

function flushAsyncWork() {
  return new Promise((resolve) => setImmediate(resolve));
}

test('助手歌曲事件更新统一曲库，播放事件驱动真实 audio 状态', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  load([]);
  await handleAssistantEvent({ type: 'song.updated', song: song('assistant-song') });
  assert.deepEqual(get(songs).map((item) => item.id), ['assistant-song']);

  await handleAssistantEvent({
    type: 'playback',
    event: { type: 'play', song_id: 'assistant-song' },
  });
  assert.equal(getActualPlaybackState().song_id, 'assistant-song');
  assert.equal(getActualPlaybackState().playing, true);
  assert.equal(audio.paused, false);
  assert.match(audio.src, /\/api\/songs\/assistant-song\/audio$/);

  await handlePlaybackEvent({ type: 'pause' });
  assert.equal(getActualPlaybackState().playing, false);
  assert.equal(audio.paused, true);

  await handlePlaybackEvent({ type: 'seek', position_seconds: 45 });
  await handlePlaybackEvent({ type: 'volume', volume: 0.25 });
  await handlePlaybackEvent({ type: 'mute', muted: true });
  await handlePlaybackEvent({ type: 'mode', mode: 'shuffle' });
  assert.deepEqual(getActualPlaybackState(), {
    song_id: 'assistant-song',
    playing: false,
    position_seconds: 45,
    duration_seconds: 120,
    volume: 0.25,
    muted: true,
    mode: 'shuffle',
  });

  await handlePlaybackEvent({ type: 'stop' });
  assert.equal(getActualPlaybackState().position_seconds, 0);
  unbind();
  load([]);
});

test('生成中和失败项目不会进入播放状态', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  load([
    song('generating', { status: 'generating', audio_url: null }),
    song('failed', { status: 'failed', audio_url: null, error: 'failed' }),
    song('unknown', { status: 'unknown', audio_url: null, error: '提交结果未知' }),
  ]);

  assert.equal(await playSongById('generating'), false);
  assert.equal(getActualPlaybackState().song_id, null);
  assert.equal(getActualPlaybackState().playing, false);
  assert.match(get(playerError), /生成中/);

  assert.equal(await playSongById('failed'), false);
  assert.equal(getActualPlaybackState().song_id, null);
  assert.match(get(playerError), /失败/);

  assert.equal(await playSongById('unknown'), false);
  assert.match(get(playerError), /未知/);
  unbind();
  load([]);
});

test('顺序模式自然结束自动切歌，末尾停止且不伪报播放', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  load([song('first'), song('last')]);
  await handlePlaybackEvent({ type: 'mode', mode: 'sequential' });
  await playSongById('first');

  audio.currentTime = audio.duration;
  audio.ended = true;
  audio.paused = true;
  audio.emit('ended');
  await flushAsyncWork();
  await flushAsyncWork();
  assert.equal(getActualPlaybackState().song_id, 'last');
  assert.equal(getActualPlaybackState().playing, true);

  audio.currentTime = audio.duration;
  audio.ended = true;
  audio.paused = true;
  audio.emit('ended');
  await flushAsyncWork();
  assert.equal(getActualPlaybackState().song_id, 'last');
  assert.equal(getActualPlaybackState().playing, false);
  stop();
  unbind();
  load([]);
});

test('刷新移除当前歌曲时清理选择、位置和歌词所属歌曲', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  load([song('selected')]);
  await playSongById('selected');
  load([]);
  assert.equal(getActualPlaybackState().song_id, null);
  assert.equal(getActualPlaybackState().playing, false);
  assert.equal(getActualPlaybackState().position_seconds, 0);
  assert.equal(audio.src, '');
  unbind();
});

test('点击歌曲同时载入 LRC，刷新时同步无 URL 的歌词处理状态', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    assert.match(String(url), /\/api\/songs\/with-lyrics\/lyrics$/);
    return new Response('[00:00.50]第一行\n[00:02.00][00:04.5]第二行\n', {
      status: 200,
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  };

  try {
    load([
      song('with-lyrics', {
        lyrics_status: 'ready',
        lyrics_url: '/api/songs/with-lyrics/lyrics',
      }),
    ]);
    await playSongById('with-lyrics');
    await flushAsyncWork();
    await flushAsyncWork();

    const lyrics = get(lyricsState);
    assert.equal(lyrics.song_id, 'with-lyrics');
    assert.equal(lyrics.status, 'ready');
    assert.deepEqual(
      lyrics.lines.map((line) => [line.start_seconds, line.text]),
      [
        [0.5, '第一行'],
        [2, '第二行'],
        [4.5, '第二行'],
      ],
    );

    await handlePlaybackEvent({ type: 'seek', position_seconds: 3 });
    assert.equal(get(currentLyricIndex), 1);

    load([
      song('with-lyrics', {
        lyrics_status: 'processing',
        lyrics_url: null,
      }),
    ]);
    assert.equal(get(lyricsState).status, 'processing');
    assert.deepEqual(get(lyricsState).lines, []);
  } finally {
    globalThis.fetch = originalFetch;
    unbind();
    load([]);
  }
});
