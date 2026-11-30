import type { PlaybackMode, Song } from './types.ts';

export type SongStep = 1 | -1;

export interface StoredPlayerPreferences {
  volume: number;
  mode: PlaybackMode;
}

export const DEFAULT_PLAYER_PREFERENCES: StoredPlayerPreferences = {
  volume: 0.7,
  mode: 'sequential',
};

export function isPlayableSong(song: Pick<Song, 'status' | 'audio_url'>): boolean {
  return song.status === 'ready' && Boolean(song.audio_url);
}

export function getPlayableSongs<T extends Pick<Song, 'id' | 'status' | 'audio_url'>>(
  songs: readonly T[],
): T[] {
  return songs.filter(isPlayableSong);
}

function getOrderedStep(
  songs: readonly Pick<Song, 'id' | 'status' | 'audio_url'>[],
  currentSongId: string | null,
  direction: SongStep,
): string | null {
  const playable = getPlayableSongs(songs);
  if (playable.length === 0) return null;

  const currentIndex = playable.findIndex((song) => song.id === currentSongId);
  if (currentIndex < 0) return direction === 1 ? playable[0].id : playable.at(-1)!.id;

  const nextIndex = currentIndex + direction;
  return playable[nextIndex]?.id ?? null;
}

function getRandomSong(
  songs: readonly Pick<Song, 'id' | 'status' | 'audio_url'>[],
  currentSongId: string | null,
  random: () => number,
): string | null {
  const playable = getPlayableSongs(songs);
  if (playable.length === 0) return null;

  const candidates =
    playable.length > 1 ? playable.filter((song) => song.id !== currentSongId) : playable;
  const sampled = random();
  const randomValue = Number.isFinite(sampled) ? Math.min(Math.max(sampled, 0), 0.999999999) : 0;
  return candidates[Math.floor(randomValue * candidates.length)]?.id ?? null;
}

export function getSongOnEnded(
  songs: readonly Pick<Song, 'id' | 'status' | 'audio_url'>[],
  currentSongId: string | null,
  mode: PlaybackMode,
  random: () => number = Math.random,
): string | null {
  if (mode === 'repeat-one') {
    const current = getPlayableSongs(songs).find((song) => song.id === currentSongId);
    return current?.id ?? null;
  }
  if (mode === 'shuffle') return getRandomSong(songs, currentSongId, random);
  return getOrderedStep(songs, currentSongId, 1);
}

export function getSongForStep(
  songs: readonly Pick<Song, 'id' | 'status' | 'audio_url'>[],
  currentSongId: string | null,
  direction: SongStep,
  mode: PlaybackMode,
  random: () => number = Math.random,
): string | null {
  if (mode === 'shuffle') return getRandomSong(songs, currentSongId, random);
  return getOrderedStep(songs, currentSongId, direction);
}

export function clampVolume(volume: number, fallback = DEFAULT_PLAYER_PREFERENCES.volume): number {
  return Number.isFinite(volume) ? Math.min(Math.max(volume, 0), 1) : fallback;
}

export function readPlayerPreferences(raw: string | null): StoredPlayerPreferences {
  if (!raw) return { ...DEFAULT_PLAYER_PREFERENCES };
  try {
    const value = JSON.parse(raw) as { volume?: unknown; mode?: unknown };
    return {
      volume:
        typeof value.volume === 'number'
          ? clampVolume(value.volume)
          : DEFAULT_PLAYER_PREFERENCES.volume,
      mode:
        value.mode === 'repeat-one' || value.mode === 'sequential' || value.mode === 'shuffle'
          ? value.mode
          : DEFAULT_PLAYER_PREFERENCES.mode,
    };
  } catch {
    return { ...DEFAULT_PLAYER_PREFERENCES };
  }
}

export function writePlayerPreferences(preferences: StoredPlayerPreferences): string {
  return JSON.stringify({
    volume: clampVolume(preferences.volume),
    mode: preferences.mode,
  });
}

export function formatPlaybackTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '--:--';
  const rounded = Math.floor(seconds);
  const minutes = Math.floor(rounded / 60);
  const remainder = rounded % 60;
  return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
}
