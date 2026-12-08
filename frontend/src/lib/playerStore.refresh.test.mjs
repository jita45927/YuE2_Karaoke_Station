import test from 'node:test';
import assert from 'node:assert/strict';
import { get } from 'svelte/store';

import { alignmentNotices, libraryError, libraryLoading, load, refreshLibrary, songs } from './playerStore.ts';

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

function jsonResponse(body) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

test('慢请求期间连续刷新只发一次请求并共享结果', async () => {
  const original = globalThis.fetch;
  let calls = 0;
  let requestSignal = null;
  let release = () => {};

  globalThis.fetch = (_url, init) => {
    calls += 1;
    requestSignal = init?.signal ?? null;
    return new Promise((resolve) => {
      release = () => resolve(jsonResponse([song('slow-song')]));
    });
  };

  try {
    const first = refreshLibrary();
    const second = refreshLibrary();
    // getBackendUrl 是异步的，等一次微任务后请求才会真正发起
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls, 1);
    assert.equal(requestSignal.aborted, false);

    release();
    const [firstResult, secondResult] = await Promise.all([first, second]);
    assert.deepEqual(firstResult.map((item) => item.id), ['slow-song']);
    assert.deepEqual(secondResult.map((item) => item.id), ['slow-song']);
    assert.deepEqual(get(songs).map((item) => item.id), ['slow-song']);
    assert.equal(get(libraryError), null);
  } finally {
    globalThis.fetch = original;
  }
});

test('请求结束后再次刷新会发起新请求', async () => {
  const original = globalThis.fetch;
  let calls = 0;

  globalThis.fetch = async () => {
    calls += 1;
    return jsonResponse([song(`song-${calls}`)]);
  };

  try {
    await refreshLibrary();
    await refreshLibrary();
    assert.equal(calls, 2);
    assert.deepEqual(get(songs).map((item) => item.id), ['song-2']);
  } finally {
    globalThis.fetch = original;
  }
});

test('歌词降级为估算时给出助手提示且不重复', () => {
  load([song('notice-song-1', { lyrics_status: 'pending' })]);
  load([
    song('notice-song-1', {
      lyrics_status: 'estimated',
      lyrics_error: '真实歌词对齐覆盖率仅 29.7%',
    }),
  ]);
  const notices = get(alignmentNotices).filter((item) => item.song_id === 'notice-song-1');
  assert.equal(notices.length, 1);
  assert.match(notices[0].message, /29\.7%/);

  load([
    song('notice-song-1', {
      lyrics_status: 'estimated',
      lyrics_error: '真实歌词对齐覆盖率仅 29.7%',
    }),
  ]);
  assert.equal(
    get(alignmentNotices).filter((item) => item.song_id === 'notice-song-1').length,
    1,
  );
  alignmentNotices.update((list) => list.filter((item) => item.song_id !== 'notice-song-1'));
});

test('后端不可达时曲库错误显示统一中文提示', async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => {
    throw new TypeError('Failed to fetch');
  };

  try {
    await refreshLibrary();
    assert.equal(get(libraryError), '无法连接本机服务，请确认服务已启动后重试');
  } finally {
    globalThis.fetch = original;
    libraryError.set(null);
  }
});

test('后台轮询不切换加载状态，避免空曲库闪烁', async () => {
  const original = globalThis.fetch;
  let release = () => {};
  globalThis.fetch = () =>
    new Promise((resolve) => {
      release = () => resolve(jsonResponse([]));
    });

  try {
    const pending = refreshLibrary({ background: true });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(get(libraryLoading), false);

    release();
    await pending;
    assert.equal(get(libraryLoading), false);
    assert.deepEqual(get(songs), []);
  } finally {
    globalThis.fetch = original;
  }
});

test('首次加载仍显示加载状态', async () => {
  const original = globalThis.fetch;
  let release = () => {};
  globalThis.fetch = () =>
    new Promise((resolve) => {
      release = () => resolve(jsonResponse([]));
    });

  try {
    const pending = refreshLibrary();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(get(libraryLoading), true);

    release();
    await pending;
    assert.equal(get(libraryLoading), false);
  } finally {
    globalThis.fetch = original;
  }
});
