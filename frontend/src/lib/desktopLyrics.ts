import { findLyricLineIndex } from './lrc.ts';
import type {
  DesktopLyricsAppearancePatch,
  DesktopLyricsBridge,
  DesktopLyricsPlaybackState,
  DesktopLyricsSnapshot,
  LyricsState,
  PlaybackState,
} from './types.ts';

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
