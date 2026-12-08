import test from 'node:test';
import assert from 'node:assert/strict';
import { get } from 'svelte/store';

import { alignmentNotices, libraryError, libraryLoading, load, refreshLibrary, songs } from './playerStore.ts';
import { LIBRARY_REQUEST_TIMEOUT_MS, LIBRARY_TIMEOUT_MESSAGE } from './playerStore.ts';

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

test('5 秒慢请求低于 10 秒超时阈值时正常加载', async (t) => {
  const original = globalThis.fetch;
  t.mock.timers.enable({ apis: ['setTimeout'] });
  globalThis.fetch = () =>
    new Promise((resolve) => {
      setTimeout(() => resolve(jsonResponse([song('slow-but-ok')])), 5000);
    });

  try {
    const pending = refreshLibrary();
    // 让 getBackendUrl 的微任务先完成，真正发出请求
    await new Promise((resolve) => setImmediate(resolve));
    // 请求耗时 5s，仍低于 10s 阈值，不应触发超时
    t.mock.timers.tick(5000);
    const result = await pending;
    assert.deepEqual(result.map((item) => item.id), ['slow-but-ok']);
    assert.equal(get(libraryError), null);
  } finally {
    globalThis.fetch = original;
    t.mock.timers.reset();
    libraryError.set(null);
  }
});

test('超过 10 秒阈值时中断请求、写入可见错误，下一次成功清除错误', async (t) => {
  const original = globalThis.fetch;
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let aborted = false;
  globalThis.fetch = (_url, init) =>
    new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve(jsonResponse([song('too-late')])), 15000);
      init?.signal?.addEventListener('abort', () => {
        aborted = true;
        clearTimeout(timer);
        reject(new DOMException('Aborted', 'AbortError'));
      });
    });

  try {
    const pending = refreshLibrary();
    await new Promise((resolve) => setImmediate(resolve));
    t.mock.timers.tick(LIBRARY_REQUEST_TIMEOUT_MS);
    await pending;

    assert.equal(aborted, true);
    assert.equal(get(libraryError), LIBRARY_TIMEOUT_MESSAGE);
    assert.equal(get(songs).some((item) => item.id === 'too-late'), false);

    // 下一次轮询成功必须清除错误
    globalThis.fetch = async () => jsonResponse([song('recovered')]);
    await refreshLibrary({ background: true });
    assert.equal(get(libraryError), null);
    assert.deepEqual(get(songs).map((item) => item.id), ['recovered']);
  } finally {
    globalThis.fetch = original;
    t.mock.timers.reset();
    libraryError.set(null);
  }
});

test('轮询失败保留上次成功列表并暴露错误，成功后清除', async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => jsonResponse([song('kept')]);

  try {
    await refreshLibrary();
    assert.deepEqual(get(songs).map((item) => item.id), ['kept']);

    globalThis.fetch = async () => {
      throw new TypeError('Failed to fetch');
    };
    await refreshLibrary({ background: true });
    assert.deepEqual(get(songs).map((item) => item.id), ['kept']);
    assert.equal(get(libraryError), '无法连接本机服务，请确认服务已启动后重试');

    globalThis.fetch = async () => jsonResponse([song('kept'), song('fresh')]);
    await refreshLibrary({ background: true });
    assert.equal(get(libraryError), null);
    assert.deepEqual(get(songs).map((item) => item.id).sort(), ['fresh', 'kept']);
  } finally {
    globalThis.fetch = original;
    libraryError.set(null);
  }
});

test('手动刷新不复用背景在途请求，且旧响应不会覆盖手动结果', async () => {
  const original = globalThis.fetch;
  const resolvers = [];
  globalThis.fetch = () =>
    new Promise((resolve) => {
      resolvers.push(resolve);
    });

  try {
    const background = refreshLibrary({ background: true });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(resolvers.length, 1);

    const manual = refreshLibrary();
    await new Promise((resolve) => setImmediate(resolve));
    // 手动刷新必须并行发起新请求，不能被背景在途请求吞掉
    assert.equal(resolvers.length, 2);
    assert.equal(get(libraryLoading), true);

    resolvers[1](jsonResponse([song('manual')]));
    await manual;
    assert.equal(get(libraryLoading), false);
    assert.deepEqual(get(songs).map((item) => item.id), ['manual']);

    // 较早发出的背景请求晚返回，不能覆盖手动请求的新结果
    resolvers[0](jsonResponse([song('stale')]));
    await background;
    assert.deepEqual(get(songs).map((item) => item.id), ['manual']);
    assert.equal(get(libraryError), null);
  } finally {
    globalThis.fetch = original;
    libraryLoading.set(false);
    libraryError.set(null);
  }
});

test('背景轮询在途时再次轮询不叠加并发请求', async () => {
  const original = globalThis.fetch;
  let calls = 0;
  let release = () => {};
  globalThis.fetch = () => {
    calls += 1;
    return new Promise((resolve) => {
      release = () => resolve(jsonResponse([]));
    });
  };

  try {
    const first = refreshLibrary({ background: true });
    const second = refreshLibrary({ background: true });
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls, 1);

    release();
    await Promise.all([first, second]);
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = original;
  }
});
