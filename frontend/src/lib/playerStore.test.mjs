import test from 'node:test';
import assert from 'node:assert/strict';
import { get } from 'svelte/store';
import {
  bindAudio,
  createLatestRequestSlot,
  createLyricTimingSaveQueue,
  currentLyricIndex,
  formatLyricTimingInput,
  getActualPlaybackState,
  handleAssistantEvent,
  handlePlaybackEvent,
  load,
  lyricTimingChanged,
  lyricsState,
  parseLyricTimingInput,
  pause,
  playSongById,
  playerError,
  songs,
  stop,
} from './playerStore.ts';
import { clampPercent, createAlignmentPoller } from './alignmentSetupStore.ts';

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
  const librarySongs = [
    song('generating', { status: 'generating', audio_url: null }),
    song('failed', { status: 'failed', audio_url: null, error: 'failed' }),
    song('unknown', { status: 'unknown', audio_url: null, error: '提交结果未知' }),
  ];
  const originalFetch = globalThis.fetch;
  // 播放前会强制刷新一次，返回与本地一致的快照
  globalThis.fetch = async () =>
    new Response(JSON.stringify(librarySongs), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  load(librarySongs);

  try {
    assert.equal(await playSongById('generating'), false);
    assert.equal(getActualPlaybackState().song_id, null);
    assert.equal(getActualPlaybackState().playing, false);
    assert.match(get(playerError), /生成中/);

    assert.equal(await playSongById('failed'), false);
    assert.equal(getActualPlaybackState().song_id, null);
    assert.match(get(playerError), /失败/);

    assert.equal(await playSongById('unknown'), false);
    assert.match(get(playerError), /未知/);
  } finally {
    globalThis.fetch = originalFetch;
    unbind();
    load([]);
  }
});

test('有歌曲在播时助手播放新歌会正确切歌', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  try {
    load([song('first'), song('second')]);
    assert.equal(await playSongById('first'), true);
    assert.equal(getActualPlaybackState().playing, true);

    await handleAssistantEvent({
      type: 'playback',
      event: { type: 'play', song_id: 'second' },
    });
    assert.equal(getActualPlaybackState().song_id, 'second');
    assert.equal(getActualPlaybackState().playing, true);
    assert.equal(audio.paused, false);
    assert.match(audio.src, /\/api\/songs\/second\/audio$/);
  } finally {
    unbind();
    load([]);
  }
});

test('切歌过程中曲库刷新缺少目标歌曲不会打断播放', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  try {
    load([song('first'), song('second')]);
    assert.equal(await playSongById('first'), true);

    const switching = playSongById('second');
    // 模拟轮询先返回了不含新歌的旧快照
    load([song('first')]);

    assert.equal(await switching, true);
    assert.equal(getActualPlaybackState().song_id, 'second');
    assert.equal(getActualPlaybackState().playing, true);
    assert.equal(audio.paused, false);
    assert.equal(get(playerError), null);
  } finally {
    unbind();
    load([]);
  }
});

test('曲库状态落后时播放会先刷新再播放', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () =>
    new Response(JSON.stringify([song('late')]), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  try {
    load([song('late', { status: 'generating', audio_url: null })]);
    assert.equal(await playSongById('late'), true);
    assert.equal(getActualPlaybackState().song_id, 'late');
    assert.equal(getActualPlaybackState().playing, true);
    assert.equal(audio.paused, false);
  } finally {
    globalThis.fetch = originalFetch;
    unbind();
    load([]);
  }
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

test('重新对齐完成后自动重读当前歌曲 LRC', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url) => {
    assert.match(String(url), /\/api\/songs\/realign\/lyrics$/);
    calls += 1;
    const text = calls === 1 ? '[00:01.00]第一行\n' : '[00:03.00]第一行\n';
    return new Response(text, {
      status: 200,
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  };
  const lyricsSong = (lyricsStatus) =>
    song('realign', {
      lyrics_status: lyricsStatus,
      lyrics_url: '/api/songs/realign/lyrics',
    });

  try {
    load([lyricsSong('ready')]);
    await playSongById('realign');
    await flushAsyncWork();
    await flushAsyncWork();
    assert.deepEqual(
      get(lyricsState).lines.map((line) => line.start_seconds),
      [1],
    );

    // 排队期间 URL 不变，界面保留旧时间轴，不清空也不重读
    load([lyricsSong('pending')]);
    assert.equal(calls, 1);
    assert.deepEqual(
      get(lyricsState).lines.map((line) => line.start_seconds),
      [1],
    );

    // 完成后 LRC 已改写但 URL 不变，必须自动重读
    load([lyricsSong('ready')]);
    await flushAsyncWork();
    await flushAsyncWork();
    assert.equal(calls, 2);
    assert.deepEqual(
      get(lyricsState).lines.map((line) => line.start_seconds),
      [3],
    );
    assert.equal(get(lyricsState).status, 'ready');
  } finally {
    globalThis.fetch = originalFetch;
    unbind();
    load([]);
  }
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

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test('删除/插入前 flush 会先按旧索引提交挂起的时间修改', async () => {
  const calls = [];
  const queue = createLyricTimingSaveQueue({
    debounceMs: 5,
    save: async (item) => { calls.push({ ...item }); },
  });

  // 调时后立即触发结构变更：flush 应先把旧索引写入服务端
  queue.queue({ songId: 'song', index: 1, seconds: 5 });
  const ok = await queue.flush();
  assert.deepEqual(calls, [{ songId: 'song', index: 1, seconds: 5 }]);
  assert.deepEqual(ok.failed, []);
  assert.equal(queue.pendingCount, 0);

  // 防抖定时器已被清除，删除首行（索引整体前移）后不会再把旧索引写到新行
  await wait(20);
  assert.equal(calls.length, 1);
});

test('flush 中某一条保存失败不会丢弃其余改动，失败项保留待重试', async () => {
  const calls = [];
  let failOnce = true;
  const settled = [];
  const queue = createLyricTimingSaveQueue({
    debounceMs: 5,
    save: async (item) => {
      calls.push(item.index);
      if (item.index === 6 && failOnce) {
        failOnce = false;
        throw new Error('保存失败');
      }
    },
    onSettled: (result) => { settled.push(result.failed.map((item) => item.index)); },
  });

  queue.queue({ songId: 'song', index: 6, seconds: 1 });
  queue.queue({ songId: 'song', index: 5, seconds: 2 });
  queue.queue({ songId: 'song', index: 3, seconds: 3 });

  const first = await queue.flush();
  // 失败后仍逐项尝试剩余改动（按索引倒序）
  assert.deepEqual(calls, [6, 5, 3]);
  assert.deepEqual(first.failed.map((item) => item.index), [6]);
  assert.equal(queue.pendingCount, 1);
  assert.deepEqual(settled, [[6]]);

  // 下一次 flush 重试保留的失败项，成功后清空
  const second = await queue.flush();
  assert.deepEqual(calls, [6, 5, 3, 6]);
  assert.deepEqual(second.failed, []);
  assert.equal(queue.pendingCount, 0);
});

test('在途保存与后续 flush 串行执行，不并发写同一行', async () => {
  const calls = [];
  let active = 0;
  let maxActive = 0;
  const queue = createLyricTimingSaveQueue({
    debounceMs: 1000,
    save: async (item) => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      await wait(5);
      calls.push(item.index);
      active -= 1;
    },
  });

  queue.queue({ songId: 'song', index: 0, seconds: 1 });
  const first = queue.flush();
  // 在途期间又产生新的行改动，flush 必须复用同一批次而不是并发写入
  queue.queue({ songId: 'song', index: 2, seconds: 2 });
  const second = queue.flush();
  await Promise.all([first, second]);

  assert.equal(maxActive, 1);
  assert.deepEqual(calls.sort((left, right) => left - right), [0, 2]);
  assert.equal(queue.pendingCount, 0);
  queue.cancelTimer();
});

test('切歌途中暂停会复位选择在途标志，之后刷新仍能清理旧选择', async () => {
  const audio = new FakeAudio();
  const unbind = bindAudio(audio);
  let releasePlay = () => {};
  let playStarted = false;
  audio.play = () =>
    new Promise((resolve) => {
      playStarted = true;
      releasePlay = () => {
        audio.paused = false;
        audio.emit('play');
        resolve();
      };
    });

  try {
    load([song('switching')]);
    const pending = playSongById('switching');
    await flushAsyncWork();
    assert.equal(playStarted, true);

    // 切歌的 play() 仍挂起时暂停：旧令牌失效，标志必须立刻复位
    pause();
    releasePlay();
    assert.equal(await pending, false);

    // 若 selectionInFlight 仍为 true，这次刷新会误以为切歌仍在进行而保留旧播放
    load([]);
    assert.equal(getActualPlaybackState().song_id, null);
    assert.equal(getActualPlaybackState().playing, false);
  } finally {
    unbind();
    load([]);
  }
});

test('旧请求的 finally 不会清空新请求指针', () => {
  const slot = createLatestRequestSlot();
  const first = slot.begin();
  const second = slot.begin();
  assert.equal(first.signal.aborted, true);
  assert.equal(slot.isCurrent(first), false);
  assert.equal(slot.isCurrent(second), true);

  let pointer = second;
  // 旧请求收尾：只允许在仍是当前请求时清空指针
  if (slot.settle(first)) pointer = null;
  assert.equal(pointer, second);
  assert.equal(slot.isCurrent(second), true);

  assert.equal(slot.settle(second), true);
  assert.equal(slot.isCurrent(second), false);
});

test('歌词编辑初值保留原精度，值未变化时视为未提交', () => {
  assert.equal(formatLyricTimingInput(12.345), '0:12.345');
  assert.equal(formatLyricTimingInput(65.5), '1:05.5');
  assert.equal(formatLyricTimingInput(0), '0:00');
  assert.equal(parseLyricTimingInput('0:12.345'), 12.345);
  assert.equal(parseLyricTimingInput('12.345'), 12.345);
  assert.equal(parseLyricTimingInput('bad'), null);
  assert.equal(parseLyricTimingInput('   '), null);

  const current = 12.345;
  const unchanged = parseLyricTimingInput(formatLyricTimingInput(current));
  assert.equal(lyricTimingChanged(current, unchanged), false);
  assert.equal(lyricTimingChanged(current, 12.35), true);
});

test('进度百分比夹取非法值并按 0-100 限制', () => {
  assert.equal(clampPercent(undefined), 0);
  assert.equal(clampPercent(null), 0);
  assert.equal(clampPercent('bad'), 0);
  assert.equal(clampPercent(-5), 0);
  assert.equal(clampPercent(150), 100);
  assert.equal(clampPercent('42.5'), 42.5);
});

test('退订再重订后只有一条轮询链继续运行', async () => {
  const pending = [];
  let calls = 0;
  const state = {
    status: 'idle',
    phase: 'idle',
    message: '',
    detail: null,
    percent: null,
    error: null,
    updated_at: null,
  };
  const poller = createAlignmentPoller({
    fetchState: () => {
      calls += 1;
      return new Promise((resolve) => pending.push(resolve));
    },
    applyState: () => {},
    nextDelayMs: () => 5,
    requestTimeoutMs: 200,
  });

  try {
    const release = poller.ensure();
    assert.equal(calls, 1);
    release();

    const releaseAgain = poller.ensure();
    assert.equal(calls, 2);

    // 旧链的请求在重订后才返回：它不能清理新链，也不能再排一轮
    pending[0](state);
    await wait(30);
    assert.equal(calls, 2);

    // 新链自己完成后可以继续轮询
    pending[1](state);
    await wait(20);
    assert.equal(calls, 3);

    releaseAgain();
  } finally {
    poller.stop();
  }
});
