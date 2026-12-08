import test from 'node:test';
import assert from 'node:assert/strict';

import { withApiToken } from './apiToken.ts';

test('无令牌时媒体 URL 原样返回', async () => {
  const url = 'http://127.0.0.1:8765/api/songs/song-1/audio';
  assert.equal(await withApiToken(url), url);
});

test('有令牌且无查询串时使用 ?', async () => {
  globalThis.window = {
    karaoke: {
      getRuntimeInfo: async () => ({
        backend_url: 'http://127.0.0.1:8765',
        api_token: 'secret-token',
        platform: 'win32',
        electron_version: '0.0.0',
      }),
    },
  };
  const result = await withApiToken('http://127.0.0.1:8765/api/songs/song-1/audio');
  assert.equal(result, 'http://127.0.0.1:8765/api/songs/song-1/audio?token=secret-token');
});

test('有令牌且已有查询串时使用 &', async () => {
  const result = await withApiToken('http://127.0.0.1:8765/api/songs/song-1/audio?cache=1');
  assert.equal(
    result,
    'http://127.0.0.1:8765/api/songs/song-1/audio?cache=1&token=secret-token',
  );
  delete globalThis.window;
});
