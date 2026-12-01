import { findLyricLineIndex } from './lrc.ts';
import type {
  DesktopLyricsAppearancePatch,
  DesktopLyricsBridge,
  DesktopLyricsPlaybackState,
  DesktopLyricsSnapshot,
  LyricsState,
  PlaybackState,
} from './types.ts';

// 单行扫色时长：按字数估算自然演唱长度，长间奏时不要被下一行拉长
export function karaokeLineSpanSeconds(
  startSeconds: number,
  text: string,
  nextStartSeconds: number | null | undefined,
): number {
  const start = Number.isFinite(startSeconds) ? Math.max(0, startSeconds) : 0;
  const natural = Math.max(1.2, Math.min(6, Array.from(text || '').length * 0.34));
  const next = Number(nextStartSeconds);
  const span = Number.isFinite(next) && next > start ? Math.min(next - start, natural) : natural;
  return Math.max(span, 0.4);
}

export function getDesktopLyricsBridge(): DesktopLyricsBridge | null {
  if (typeof window === 'undefined') return null;
  return window.karaoke?.desktopLyrics ?? null;
}

export function toDesktopLyricsState(
  playback: PlaybackState,
  lyrics: LyricsState,
): DesktopLyricsPlaybackState {
  const songId = playback.song_id;
  const usableLyrics = songId && lyrics.song_id === songId ? lyrics : null;
  const lines = usableLyrics?.lines ?? [];
  const currentIndex = findLyricLineIndex(lines, playback.position_seconds);
  const current = currentIndex >= 0 ? lines[currentIndex] : null;
  const next = lines[currentIndex + 1] ?? null;
  return {
    song_id: songId,
    status: usableLyrics?.status ?? 'missing',
    playing: playback.playing,
    position_seconds: Number.isFinite(playback.position_seconds)
      ? Math.max(0, playback.position_seconds)
      : 0,
    current_line: current
      ? { text: current.text, start_seconds: current.start_seconds }
      : null,
    next_line: next ? { text: next.text, start_seconds: next.start_seconds } : null,
    lyrics_pending: Boolean(songId) && !usableLyrics,
  };
}

export async function syncDesktopLyrics(
  playback: PlaybackState,
  lyrics: LyricsState,
): Promise<DesktopLyricsSnapshot | null> {
  const bridge = getDesktopLyricsBridge();
  if (!bridge) return null;
  return bridge.syncState(toDesktopLyricsState(playback, lyrics));
}

export function showDesktopLyrics(): Promise<DesktopLyricsSnapshot | null> {
  return getDesktopLyricsBridge()?.show() ?? Promise.resolve(null);
}

export function hideDesktopLyrics(): Promise<DesktopLyricsSnapshot | null> {
  return getDesktopLyricsBridge()?.hide() ?? Promise.resolve(null);
}

export function setDesktopLyricsLocked(locked: boolean): Promise<DesktopLyricsSnapshot | null> {
  return getDesktopLyricsBridge()?.setLocked(locked) ?? Promise.resolve(null);
}

export function updateDesktopLyricsAppearance(
  patch: DesktopLyricsAppearancePatch,
): Promise<DesktopLyricsSnapshot | null> {
  return getDesktopLyricsBridge()?.updateAppearance(patch) ?? Promise.resolve(null);
}
