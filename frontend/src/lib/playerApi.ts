import type {
  GenerationJob,
  Song,
  SystemStats,
  UsagePeriod,
  UsageStatsResponse,
} from './types.ts';
import { withApiToken } from './apiToken.ts';

const DEFAULT_BACKEND_URL = 'http://127.0.0.1:8765';
let backendUrlPromise: Promise<string> | null = null;

/**
 * 状态变更请求必须标注 JSON，后端据此拒绝跨站“简单请求”。
 * 没有请求体的 POST 用空对象占位，确保 Content-Type 生效。
 */
export const JSON_HEADERS: Record<string, string> = { 'Content-Type': 'application/json' };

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
  const resolved = new URL(path, `${backendUrl.replace(/\/$/, '')}/`).toString();
  return withApiToken(resolved);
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

export async function fetchUsageStats(
  period: UsagePeriod,
  signal?: AbortSignal,
): Promise<UsageStatsResponse> {
  const response = await fetch(
    `${await getBackendUrl()}/api/usage/stats?period=${encodeURIComponent(period)}`,
    { signal },
  );
  if (!response.ok) throw await responseError(response, 'API 用量统计读取失败，请稍后再试');
  return (await response.json()) as UsageStatsResponse;
}

export async function fetchSystemStats(signal?: AbortSignal): Promise<SystemStats> {
  const response = await fetch(`${await getBackendUrl()}/api/system/stats`, { signal });
  if (!response.ok) throw await responseError(response, '资源占用读取失败');
  return (await response.json()) as SystemStats;
}

export async function fetchSongLyrics(song: Song, signal?: AbortSignal): Promise<Response> {
  if (!song.lyrics_url) throw new Error('同名 LRC 尚未生成');
  // LRC 内容会在同一 URL 下被重新对齐或手动调时改写，必须绕过浏览器缓存
  return fetch(await resolvePlayerResourceUrl(song.lyrics_url), { signal, cache: 'no-store' });
}

export async function retrySongLyrics(songId: string): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/retry`,
    { method: 'POST', headers: JSON_HEADERS, body: '{}' },
  );
  if (!response.ok) throw await responseError(response, '歌词重试失败，请稍后再试');
}

export async function updateLyricTiming(
  songId: string,
  lineIndex: number,
  seconds: number,
): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/timing`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ line_index: lineIndex, start_seconds: seconds }),
    },
  );
  if (!response.ok) throw await responseError(response, '歌词时间调整失败');
}

export async function updateLyricText(
  songId: string,
  lineIndex: number,
  text: string,
): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/text`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ line_index: lineIndex, text }),
    },
  );
  if (!response.ok) throw await responseError(response, '歌词修改保存失败');
}

export async function deleteLyricLine(songId: string, lineIndex: number): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/lines/${encodeURIComponent(lineIndex)}`,
    { method: 'DELETE', headers: JSON_HEADERS },
  );
  if (!response.ok) throw await responseError(response, '歌词行删除失败');
}

export async function insertLyricLine(
  songId: string,
  afterIndex: number,
  text: string,
): Promise<void> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/lyrics/lines`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ after_index: afterIndex, text }),
    },
  );
  if (!response.ok) throw await responseError(response, '歌词行插入失败');
}

export async function regenerateSong(songId: string): Promise<GenerationJob> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/regenerate`,
    { method: 'POST', headers: JSON_HEADERS, body: '{}' },
  );
  if (!response.ok) throw await responseError(response, '重新生成失败');
  return (await response.json()) as GenerationJob;
}

export async function retryDownload(songId: string): Promise<GenerationJob> {
  const response = await fetch(
    `${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}/retry-download`,
    { method: 'POST', headers: JSON_HEADERS, body: '{}' },
  );
  if (!response.ok) throw await responseError(response, '重试下载失败');
  return (await response.json()) as GenerationJob;
}

export async function deleteSong(songId: string): Promise<void> {
  const response = await fetch(`${await getBackendUrl()}/api/songs/${encodeURIComponent(songId)}`, {
    method: 'DELETE',
    headers: JSON_HEADERS,
  });
  if (!response.ok) throw await responseError(response, '歌曲删除失败');
}

export async function importSong(
  title: string,
  audio: File,
  lrc: File | null = null,
): Promise<Song> {
  const form = new FormData();
  form.append('title', title || audio.name);
  form.append('audio', audio);
  if (lrc) form.append('lrc', lrc);
  const response = await fetch(`${await getBackendUrl()}/api/songs/import`, {
    method: 'POST',
    body: form,
  });
  if (!response.ok) throw await responseError(response, '歌曲导入失败');
  return (await response.json()) as Song;
}

export async function purgeFailedJobs(): Promise<{ ok: boolean; removed_jobs: number }> {
  const response = await fetch(`${await getBackendUrl()}/api/generation/jobs/purge-failed`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: '{}',
  });
  if (!response.ok) throw await responseError(response, '清理失败任务失败');
  return (await response.json()) as { ok: boolean; removed_jobs: number };
}

export async function openSongsFolder(): Promise<{ ok: boolean; path: string }> {
  const response = await fetch(`${await getBackendUrl()}/api/songs/folder/open`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: '{}',
  });
  if (!response.ok) throw await responseError(response, '无法打开音乐文件夹');
  return (await response.json()) as { ok: boolean; path: string };
}

export async function getSongsFolder(): Promise<{ ok: boolean; path: string }> {
  const response = await fetch(`${await getBackendUrl()}/api/songs/folder`);
  if (!response.ok) throw await responseError(response, '无法获取文件夹路径');
  return (await response.json()) as { ok: boolean; path: string };
}

export async function exportSongs(): Promise<{
  ok: boolean;
  cancelled?: boolean;
  exported: number;
  skipped: number;
  total_bytes: number;
  target: string;
  errors: string[];
}> {
  const response = await fetch(`${await getBackendUrl()}/api/songs/export`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: '{}',
  });
  if (!response.ok) throw await responseError(response, '导出失败');
  return (await response.json()) as {
    ok: boolean;
    cancelled?: boolean;
    exported: number;
    skipped: number;
    total_bytes: number;
    target: string;
    errors: string[];
  };
}

export { responseError };
