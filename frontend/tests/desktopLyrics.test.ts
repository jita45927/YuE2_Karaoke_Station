import test from 'node:test';
import assert from 'node:assert/strict';
import {
  syncDesktopLyrics,
  toDesktopLyricsState,
} from '../src/lib/desktopLyrics.ts';
import type { LyricsState, PlaybackState } from '../src/lib/types.ts';

const playback: PlaybackState = {
  song_id: 'song-1',
  playing: true,
  position_seconds: 12,
  duration_seconds: 30,
  volume: 1,
  muted: false,
  mode: 'sequential',
};

const lyrics: LyricsState = {
  song_id: 'song-1',
  status: 'ready',
  lines: [
    { start_seconds: 0, text: '第一行', estimated: false, confidence: 0.9 },
    { start_seconds: 10, text: '第二行', estimated: false, confidence: 0.8 },
    { start_seconds: 20, text: '第三行', estimated: false, confidence: 0.7 },
  ],
  low_confidence_line_indexes: [],
  error: null,
  updated_at: null,
};

test('播放位置只映射当前行和相邻下一行', () => {
  assert.deepEqual(toDesktopLyricsState(playback, lyrics), {
    song_id: 'song-1',
    status: 'ready',
    playing: true,
    position_seconds: 12,
    current_line: { text: '第二行', start_seconds: 10 },
    next_line: { text: '第三行', start_seconds: 20 },
    lyrics_pending: false,
  });
  assert.deepEqual(
    toDesktopLyricsState({ ...playback, position_seconds: 23 }, lyrics).current_line,
    { text: '第三行', start_seconds: 20 },
  );
  assert.equal(toDesktopLyricsState({ ...playback, position_seconds: 23 }, lyrics).next_line, null);
});

test('首行开始前发送即将播放的一行，seek 后重新定位', () => {
  const beforeFirst = toDesktopLyricsState({ ...playback, position_seconds: -1 }, lyrics);
  assert.equal(beforeFirst.current_line, null);
  assert.deepEqual(beforeFirst.next_line, { text: '第一行', start_seconds: 0 });
  const seeked = toDesktopLyricsState({ ...playback, position_seconds: 5 }, lyrics);
  assert.deepEqual(seeked.current_line, { text: '第一行', start_seconds: 0 });
  assert.deepEqual(seeked.next_line, { text: '第二行', start_seconds: 10 });
});

test('歌词缺失或歌曲状态错位不影响播放状态，也不会泄漏旧歌词', () => {
  const missing = toDesktopLyricsState(
    { ...playback, playing: false },
    { ...lyrics, status: 'failed', lines: [], error: '识别失败' },
  );
  assert.equal(missing.status, 'failed');
  assert.equal(missing.playing, false);
  assert.equal(missing.current_line, null);
  assert.equal(missing.next_line, null);

  const stale = toDesktopLyricsState(playback, { ...lyrics, song_id: 'other-song' });
  assert.equal(stale.song_id, 'song-1');
  assert.equal(stale.status, 'missing');
  assert.equal(stale.current_line, null);
  assert.equal(stale.next_line, null);
  // 旧歌歌词残留时标记为切歌过渡，桌面歌词保持空白
  assert.equal(stale.lyrics_pending, true);
  assert.equal(missing.lyrics_pending, false);
});

test('桥接同步只发送精简负载，浏览器无桥接时为安全空操作', async () => {
  assert.equal(await syncDesktopLyrics(playback, lyrics), null);
  let received: unknown = null;
  const snapshot = { marker: 'ok' };
  Object.assign(globalThis, {
    window: {
      karaoke: {
        desktopLyrics: {
          syncState: async (state: unknown) => {
            received = state;
            return snapshot;
          },
        },
      },
    },
  });
  try {
    assert.equal(await syncDesktopLyrics(playback, lyrics), snapshot);
    assert.deepEqual(received, toDesktopLyricsState(playback, lyrics));
    assert.equal('lines' in (received as Record<string, unknown>), false);
    assert.equal('audio_url' in (received as Record<string, unknown>), false);
  } finally {
    delete (globalThis as { window?: unknown }).window;
  }
});
