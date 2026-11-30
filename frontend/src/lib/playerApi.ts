import type { Song } from './types.ts';

const DEFAULT_BACKEND_URL = 'http://127.0.0.1:8765';
let backendUrlPromise: Promise<string> | null = null;

export function getBackendUrl(): Promise<string> {
  if (!backendUrlPromise) {
    backendUrlPromise = (async () => {
      const fallback = import.meta.env?.VITE_BACKEND_URL || DEFAULT_BACKEND_URL;
      if (typeof window === 'undefined' || !window.karaoke) return fallback;
      try {
        return (await window.karaoke.getRuntimeInfo()).backend_url || fallback;
      } catch {
        return fallback;
      }
    })();
  }
  return backendUrlPromise;
}

export async function resolvePlayerResourceUrl(path: string): Promise<string> {
  const backendUrl = await getBackendUrl();
  return new URL(path, `${backendUrl.replace(/\/$/, '')}/`).toString();
}

async function responseError(response: Response, fallback: string): Promise<Error> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail) return new Error(body.detail);
  } catch {
    // Use the stable Chinese fallback when the response has no JSON detail.
  }
  return new Error(fallback);
}

export async function fetchSongs(signal?: AbortSignal): Promise<Song[]> {
  const response = await fetch(`${await getBackendUrl()}/api/songs`, { signal });
  if (!response.ok) throw await responseError(response, '曲库读取失败，请确认本机服务已启动');
  return (await response.json()) as Song[];
}

export async function fetchSongLyrics(song: Song, signal?: AbortSignal): Promise<Response> {
  if (!song.lyrics_url) throw new Error('同名 LRC 尚未生成');
  return fetch(await resolvePlayerResourceUrl(song.lyrics_url), { signal });
}

export async function retrySongLyrics(songId: string): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/retry`,
    { method: 'POST' },
  );
  if (!response.ok) throw await responseError(response, '歌词重试失败，请稍后再试');
}

export { responseError };
