import { derived, get, readonly, writable } from 'svelte/store';
import { isAbortError, normalizeNetworkError } from './apiErrors.ts';
import { bindAudioGraph, releaseAudioGraph, unlockAudioGraph } from './audioGraph.ts';
import { fetchSongs, fetchSongLyrics, resolvePlayerResourceUrl, responseError } from './playerApi.ts';
import {
  clampVolume,
  getPlayableSongs,
  getSongForStep,
  getSongOnEnded,
  isPlayableSong,
  readPlayerPreferences,
  writePlayerPreferences,
} from './playbackModes.ts';
import type {
  AssistantSseEvent,
  LyricsLine,
  LyricsState,
  LyricsStatus,
  PlaybackEvent,
  PlaybackMode,
  PlaybackState,
  Song,
} from './types.ts';

export const PLAYER_PREFERENCES_STORAGE_KEY = 'yue2.player.preferences.v1';

function preferenceStorage(): Storage | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

const storage = preferenceStorage();
let initialPreferences = readPlayerPreferences(null);
try {
  initialPreferences = readPlayerPreferences(storage?.getItem(PLAYER_PREFERENCES_STORAGE_KEY) ?? null);
} catch {
  // Defaults keep playback usable when browser storage is unavailable.
}

export interface AlignmentNotice {
  song_id: string;
  title: string;
  message: string;
  at: number;
}

/** 歌词真实对齐不达标、被降级为估算时，在助手界面给出的提示。 */
export const alignmentNotices = writable<AlignmentNotice[]>([]);
const knownLyricsStatus = new Map<string, LyricsStatus>();

const songStore = writable<Song[]>([]);
const playbackStore = writable<PlaybackState>({
  song_id: null,
  playing: false,
  position_seconds: 0,
  duration_seconds: 0,
  volume: initialPreferences.volume,
  muted: false,
  mode: initialPreferences.mode,
});

function emptyLyrics(songId = '', status: LyricsStatus = 'missing'): LyricsState {
  return {
    song_id: songId,
    status,
    lines: [],
    low_confidence_line_indexes: [],
    error: null,
    updated_at: null,
  };
}

const lyricsStore = writable<LyricsState>(emptyLyrics());

export const songs = readonly(songStore);
export const playback = readonly(playbackStore);
export const libraryLoading = writable(false);
export const libraryError = writable<string | null>(null);
export const playerError = writable<string | null>(null);
export const lyricsState = readonly(lyricsStore);
export const lyricsLines = derived(lyricsStore, ($lyrics) => $lyrics.lines);
export const positionSeconds = derived(playbackStore, ($playback) => $playback.position_seconds);
export const currentSong = derived([songStore, playbackStore], ([$songs, $playback]) =>
  $songs.find((song) => song.id === $playback.song_id) ?? null,
);
export const hasPlayableSongs = derived(songStore, ($songs) => getPlayableSongs($songs).length > 0);
export const currentLyricIndex = derived(
  [lyricsStore, playbackStore],
  ([$lyrics, $playback]) => {
    if (!$playback.song_id || $lyrics.song_id !== $playback.song_id) return -1;
    let index = -1;
    for (let candidate = 0; candidate < $lyrics.lines.length; candidate += 1) {
      if ($lyrics.lines[candidate].start_seconds > $playback.position_seconds) break;
      index = candidate;
    }
    return index;
  },
);
export const currentLyricLine = derived(
  [lyricsStore, currentLyricIndex],
  ([$lyrics, $index]) => ($index >= 0 ? $lyrics.lines[$index] : null),
);

let audioElement: HTMLAudioElement | null = null;
let removeAudioListeners: (() => void) | null = null;
let playRequest = 0;
let desiredPlaying = false;
// 切歌过程中（含加载音频）为 true，避免曲库轮询的旧快照把播放状态清掉
let selectionInFlight = false;
// 当前 audio 元素实际装入的歌曲，用于识别旧歌曲的 ended 事件
let loadedSongId: string | null = null;
let lyricsRequest = 0;
let lyricsAbortController: AbortController | null = null;
let lyricsAttemptedUrl: string | null = null;
// 请求超时必须明显大于轮询间隔，慢盘第一次预热才不会被误判为失败
export const LIBRARY_REQUEST_TIMEOUT_MS = 10_000;
export const LIBRARY_TIMEOUT_MESSAGE = '曲库加载超时，正在重试';
// 最近一次发起 / 已应用的请求序号：旧响应不能覆盖新响应
let refreshStartedSeq = 0;
let refreshAppliedSeq = 0;
let manualRefreshPromise: Promise<Song[]> | null = null;
let backgroundRefreshPromise: Promise<Song[]> | null = null;

function persistPreferences(): void {
  const state = get(playbackStore);
  try {
    storage?.setItem(
      PLAYER_PREFERENCES_STORAGE_KEY,
      writePlayerPreferences({ volume: state.volume, mode: state.mode }),
    );
  } catch {
    // Playback controls still work when persistence is blocked.
  }
}

function sortLibrary(library: Song[]): Song[] {
  return [...library].sort((left, right) => {
    const leftTime = Date.parse(left.created_at) || 0;
    const rightTime = Date.parse(right.created_at) || 0;
    return rightTime - leftTime;
  });
}

function clearSelection(): void {
  playRequest += 1;
  desiredPlaying = false;
  selectionInFlight = false;
  loadedSongId = null;
  lyricsRequest += 1;
  lyricsAbortController?.abort();
  lyricsAttemptedUrl = null;
  if (audioElement) {
    audioElement.pause();
    audioElement.removeAttribute('src');
    audioElement.load();
  }
  playbackStore.update((state) => ({
    ...state,
    song_id: null,
    playing: false,
    position_seconds: 0,
    duration_seconds: 0,
  }));
  lyricsStore.set(emptyLyrics());
}

const FINAL_LYRICS_STATUS: LyricsStatus[] = ['ready', 'estimated', 'instrumental'];

/** 从 pending/processing 变为最终状态，说明重新对齐刚完成，LRC 内容可能已经变化。 */
function alignmentJustFinished(previous: LyricsStatus | undefined, next: LyricsStatus): boolean {
  return previous !== undefined && previous !== next && FINAL_LYRICS_STATUS.includes(next);
}

function detectAlignmentDowngrades(library: Song[]): void {
  const fresh: AlignmentNotice[] = [];
  for (const song of library) {
    const previous = knownLyricsStatus.get(song.id);
    knownLyricsStatus.set(song.id, song.lyrics_status);
    if (previous === undefined || song.lyrics_status !== 'estimated' || previous === 'estimated') {
      continue;
    }
    fresh.push({
      song_id: song.id,
      title: song.title,
      message:
        song.lyrics_error ||
        '真实语音识别覆盖率未达门槛，已降级为估算时间；可让助手读取 LRC 后手动调整，或改用更大的对齐模型重试。',
      at: Date.now(),
    });
  }
  if (fresh.length === 0) return;
  alignmentNotices.update((list) =>
    [
      ...fresh,
      ...list.filter((notice) => !fresh.some((item) => item.song_id === notice.song_id)),
    ].slice(0, 3),
  );
}

export function load(library: Song[]): void {
  const currentId = get(playbackStore).song_id;
  // detectAlignmentDowngrades 会刷新状态快照，先留下上一轮状态，用来判断重新对齐是否刚完成
  const previousStatus = currentId ? knownLyricsStatus.get(currentId) : undefined;
  detectAlignmentDowngrades(library);
  const sorted = sortLibrary(library);
  songStore.set(sorted);
  if (!currentId) return;

  const current = sorted.find((song) => song.id === currentId);
  if (!current || !isPlayableSong(current)) {
    // 切歌途中曲库快照可能暂时缺目标歌曲，不能因此清掉正在加载的播放
    if (selectionInFlight) return;
    clearSelection();
    return;
  }
  if (current.lyrics_url) {
    if (current.lyrics_url !== lyricsAttemptedUrl) {
      void loadLyricsForSong(current);
    } else if (alignmentJustFinished(previousStatus, current.lyrics_status)) {
      // 重新对齐完成后 LRC 的 URL 不变，必须主动重读，否则界面一直显示旧时间轴
      void reloadLyrics();
    }
  } else {
    const currentLyrics = get(lyricsStore);
    if (
      currentLyrics.song_id !== current.id ||
      currentLyrics.status !== current.lyrics_status ||
      currentLyrics.lines.length > 0
    ) {
      lyricsStore.set(emptyLyrics(current.id, current.lyrics_status));
    }
  }
}

export interface LyricTimingSave {
  songId: string;
  index: number;
  seconds: number;
}

export interface LyricTimingSaveQueueResult {
  failed: LyricTimingSave[];
}

export interface LyricTimingSaveQueueOptions {
  save: (item: LyricTimingSave) => Promise<void>;
  debounceMs?: number;
  /** 单项保存失败时立即回调，便于逐项上报。 */
  onError?: (error: unknown) => void;
  /** 一轮保存结束（含失败重试前）后的回调，用于提示错误并刷新界面。 */
  onSettled?: (result: LyricTimingSaveQueueResult) => void | Promise<void>;
}

export interface LyricTimingSaveQueue {
  queue(item: LyricTimingSave): void;
  flush(): Promise<LyricTimingSaveQueueResult>;
  cancelTimer(): void;
  readonly pendingCount: number;
  readonly saving: boolean;
}

function lyricTimingSaveKey(item: LyricTimingSave): string {
  return `${item.songId}:${item.index}`;
}

/** 歌词编辑框初值：保留最多 3 位小数，避免 12.345 被显示成 12.3 后回车截断写回。 */
export function formatLyricTimingInput(seconds: number): string {
  const safe = Number.isFinite(seconds) ? Math.max(0, seconds) : 0;
  const minutes = Math.floor(safe / 60);
  const rest = safe - minutes * 60;
  const [integerPart, fractionPart] = rest.toFixed(3).replace(/\.?0+$/, '').split('.');
  const restLabel = `${integerPart.padStart(2, '0')}${fractionPart ? `.${fractionPart}` : ''}`;
  return `${minutes}:${restLabel}`;
}

/** 解析“分:秒”或纯秒数；非法输入返回 null。 */
export function parseLyricTimingInput(text: string): number | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const match = trimmed.match(/^(\d+):(\d{1,2}(?:\.\d+)?)$/);
  if (match) {
    const seconds = Number(match[1]) * 60 + Number(match[2]);
    return Number.isFinite(seconds) ? seconds : null;
  }
  const raw = Number(trimmed);
  return Number.isFinite(raw) && raw >= 0 ? raw : null;
}

/** 时间差小于 1 微秒视为未修改，防止直接回车把显示精度写回。 */
export function lyricTimingChanged(current: number, next: number): boolean {
  return Math.abs(current - next) > 1e-6;
}

export interface LatestRequestSlot {
  /** 开始新请求：中止上一条并返回本次令牌。 */
  begin(): AbortController;
  isCurrent(controller: AbortController): boolean;
  /** 仅当令牌仍是当前请求时清空指针，旧请求的 finally 不能影响新请求。 */
  settle(controller: AbortController): boolean;
  abort(): void;
}

/** 单槽请求登记：保证旧请求的收尾不会清空新请求的指针。 */
export function createLatestRequestSlot(): LatestRequestSlot {
  let current: AbortController | null = null;
  return {
    begin(): AbortController {
      current?.abort();
      current = new AbortController();
      return current;
    },
    isCurrent(controller: AbortController): boolean {
      return current === controller;
    },
    settle(controller: AbortController): boolean {
      if (current !== controller) return false;
      current = null;
      return true;
    },
    abort(): void {
      current?.abort();
      current = null;
    },
  };
}

/**
 * 歌词时间保存队列：同一行（songId + index）只保留最新值，250ms 尾随防抖、串行提交。
 * 单次 flush 内逐项继续尝试剩余项；失败项保留在队列中等待下次 flush 重试，
 * 不会像旧的整批 clear 那样丢弃后续改动，也不会与在途请求并发写同一行。
 */
export function createLyricTimingSaveQueue(
  options: LyricTimingSaveQueueOptions,
): LyricTimingSaveQueue {
  const debounceMs = options.debounceMs ?? 250;
  const pending = new Map<string, LyricTimingSave>();
  let timer: ReturnType<typeof setTimeout> | null = null;
  let running: Promise<LyricTimingSaveQueueResult> | null = null;

  function cancelTimer(): void {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  async function drain(): Promise<LyricTimingSaveQueueResult> {
    const attempted = new Set<LyricTimingSave>();
    const failed: LyricTimingSave[] = [];
    while (true) {
      const batch = [...pending.entries()]
        .filter(([, item]) => !attempted.has(item))
        .sort((left, right) => right[1].index - left[1].index);
      if (batch.length === 0) break;
      for (const [key, item] of batch) {
        attempted.add(item);
        try {
          await options.save(item);
          // 写入成功且期间没有产生更新的值时才移出队列
          if (pending.get(key) === item) pending.delete(key);
        } catch (error) {
          // 保留失败项，继续尝试本批其余改动；新值入队后会在下一轮覆盖重试
          if (!failed.some((entry) => lyricTimingSaveKey(entry) === key)) failed.push(item);
          options.onError?.(error);
        }
      }
    }
    const result = { failed };
    await options.onSettled?.(result);
    return result;
  }

  async function flush(): Promise<LyricTimingSaveQueueResult> {
    cancelTimer();
    // 串行化：已有批次在跑时复用，新改动会被该批次循环吸收，绝不并发写同一行
    if (running) return running;
    const task = drain();
    running = task;
    try {
      return await task;
    } finally {
      if (running === task) running = null;
    }
  }

  return {
    queue(item: LyricTimingSave): void {
      pending.set(lyricTimingSaveKey(item), item);
      cancelTimer();
      timer = setTimeout(() => {
        timer = null;
        void flush();
      }, debounceMs);
    },
    flush,
    cancelTimer,
    get pendingCount(): number {
      return pending.size;
    },
    get saving(): boolean {
      return running !== null;
    },
  };
}


export interface RefreshLibraryOptions {
  background?: boolean;
  /** 覆盖请求超时阈值，便于测试注入；默认 10s。 */
  timeoutMs?: number;
}

export function refreshLibrary(options: RefreshLibraryOptions = {}): Promise<Song[]> {
  const background = Boolean(options.background);
  if (background) {
    // 手动请求本身就是最新快照，后台轮询直接复用它；否则复用同类型在途请求，避免叠加并发
    if (manualRefreshPromise) return manualRefreshPromise;
    if (backgroundRefreshPromise) return backgroundRefreshPromise;
  } else if (manualRefreshPromise) {
    return manualRefreshPromise;
  }
  return startRefresh(background, options.timeoutMs ?? LIBRARY_REQUEST_TIMEOUT_MS);
}

function startRefresh(background: boolean, timeoutMs: number): Promise<Song[]> {
  const request = ++refreshStartedSeq;
  const controller = new AbortController();
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  // 定时轮询保持静默，避免空曲库在“加载中”与空状态之间反复切换；手动刷新复用同一加载状态作为反馈
  if (!background) libraryLoading.set(true);

  const task = (async (): Promise<Song[]> => {
    try {
      const library = await fetchSongs(controller.signal);
      // 超时后即使 fetch 不响应 abort 也要按超时处理，不能静默写入旧数据
      if (timedOut || controller.signal.aborted) throw new DOMException('请求超时', 'AbortError');
      // 逆序返回的旧快照不能覆盖已经应用的新快照
      if (request < refreshAppliedSeq) return get(songStore);
      refreshAppliedSeq = request;
      load(library);
      libraryError.set(null);
      return get(songStore);
    } catch (error) {
      // 只有最新发起的请求才允许写错误，旧请求失败不能覆盖新结果
      if (request === refreshStartedSeq) {
        if (timedOut) {
          libraryError.set(LIBRARY_TIMEOUT_MESSAGE);
          console.warn('[playerStore] 曲库加载超时', error);
        } else if (!isAbortError(error)) {
          libraryError.set(normalizeNetworkError(error).message);
          console.warn('[playerStore] 曲库刷新失败', error);
        }
      }
      // 失败时保留上一次成功的列表，只暴露错误
      return get(songStore);
    } finally {
      clearTimeout(timeoutId);
      if (!background) libraryLoading.set(false);
      // 同一类型同一时刻只允许一个在途请求，结束时直接清理自身引用
      if (background) backgroundRefreshPromise = null;
      else manualRefreshPromise = null;
    }
  })();

  if (background) backgroundRefreshPromise = task;
  else manualRefreshPromise = task;
  return task;
}

/** 手动调时或重新对齐完成后，静默重新读取当前歌曲的 LRC，避免列表闪烁。 */
export async function reloadLyrics(): Promise<void> {
  const songId = get(playbackStore).song_id;
  if (!songId) return;
  const song = get(songStore).find((candidate) => candidate.id === songId);
  if (!song?.lyrics_url) return;
  try {
    const response = await fetchSongLyrics(song);
    if (!response.ok) return;
    const lines = parseLrc(await response.text(), song);
    if (get(playbackStore).song_id !== songId) return;
    lyricsStore.update((state) => ({
      ...state,
      status: song.lyrics_status,
      lines,
      updated_at: song.updated_at,
    }));
  } catch {
    // 保留当前歌词，面板会显示本次保存的提示
  }
}

export function applySongUpdate(song: Song): void {
  const library = get(songStore).filter((candidate) => candidate.id !== song.id);
  load([...library, song]);
  // 助手可能改写了同名 LRC 但 URL 不变，当前歌曲需要强制重新读取内容
  if (
    get(playbackStore).song_id === song.id &&
    song.lyrics_url &&
    song.lyrics_url === lyricsAttemptedUrl
  ) {
    void loadLyricsForSong(song, true);
  }
}

export function startLibrarySync(intervalMs = 3000): () => void {
  void refreshLibrary();
  const interval = setInterval(() => void refreshLibrary({ background: true }), intervalMs);
  return () => clearInterval(interval);
}

function parseLrc(text: string, song: Song): LyricsLine[] {
  const timestampPattern = /\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]/g;
  const lines: LyricsLine[] = [];
  for (const sourceLine of text.replace(/^\uFEFF/, '').split(/\r?\n/)) {
    const matches = [...sourceLine.matchAll(timestampPattern)];
    if (matches.length === 0) continue;
    const lineText = sourceLine.replace(timestampPattern, '').trim();
    if (!lineText) continue;
    for (const match of matches) {
      lines.push({
        start_seconds: Number(match[1]) * 60 + Number(match[2]),
        text: lineText,
        estimated: song.lyrics_status === 'estimated',
        confidence: null,
      });
    }
  }
  return lines.sort((left, right) => left.start_seconds - right.start_seconds);
}

function lyricsStatusFromResponse(value: unknown, fallback: LyricsStatus): LyricsStatus {
  const statuses: LyricsStatus[] = [
    'missing',
    'pending',
    'processing',
    'ready',
    'estimated',
    'instrumental',
    'failed',
  ];
  return statuses.includes(value as LyricsStatus) ? (value as LyricsStatus) : fallback;
}

async function loadLyricsForSong(song: Song, force = false): Promise<void> {
  if (!force && song.lyrics_url === lyricsAttemptedUrl) return;

  const request = ++lyricsRequest;
  lyricsAbortController?.abort();
  lyricsAbortController = null;
  lyricsAttemptedUrl = song.lyrics_url;

  if (!song.lyrics_url) {
    lyricsStore.set(emptyLyrics(song.id, song.lyrics_status));
    return;
  }

  const controller = new AbortController();
  lyricsAbortController = controller;
  const waitingStatus: LyricsStatus = ['ready', 'estimated', 'instrumental'].includes(
    song.lyrics_status,
  )
    ? 'processing'
    : song.lyrics_status;
  lyricsStore.set(emptyLyrics(song.id, waitingStatus));

  try {
    const response = await fetchSongLyrics(song, controller.signal);
    if (request !== lyricsRequest) return;
    if (response.status === 404) {
      let status = song.lyrics_status;
      let message = '同名 LRC 尚未生成';
      try {
        const body = (await response.json()) as { lyrics_status?: unknown; detail?: unknown };
        status = lyricsStatusFromResponse(body.lyrics_status, status);
        if (typeof body.detail === 'string') message = body.detail;
      } catch {
        // Keep the song's existing lyrics status.
      }
      lyricsStore.set({ ...emptyLyrics(song.id, status), error: message });
      return;
    }
    if (!response.ok) throw await responseError(response, '歌词读取失败');
    const lines = parseLrc(await response.text(), song);
    if (request !== lyricsRequest) return;
    lyricsStore.set({
      ...emptyLyrics(song.id, song.lyrics_status),
      lines,
      updated_at: song.updated_at,
    });
  } catch (error) {
    if (request !== lyricsRequest || (error instanceof DOMException && error.name === 'AbortError')) {
      return;
    }
    lyricsStore.set({
      ...emptyLyrics(song.id, 'failed'),
      error: error instanceof Error ? error.message : '歌词读取失败',
    });
  } finally {
    if (request === lyricsRequest) lyricsAbortController = null;
  }
}

function syncAudioTime(): void {
  if (!audioElement) return;
  const duration = Number.isFinite(audioElement.duration) ? audioElement.duration : 0;
  playbackStore.update((state) => ({
    ...state,
    position_seconds: audioElement?.currentTime ?? 0,
    duration_seconds: duration || state.duration_seconds,
  }));
}

async function selectSongById(songId: string, shouldPlay: boolean): Promise<boolean> {
  void unlockAudioGraph();
  let song = get(songStore).find((candidate) => candidate.id === songId);
  // 曲库轮询可能落后于后端：状态刚变成可播放时先刷新再判断，不能直接判失败
  if (!song || !isPlayableSong(song)) {
    await refreshLibrary();
    song = get(songStore).find((candidate) => candidate.id === songId);
  }
  if (!song) {
    playerError.set('未找到要播放的歌曲');
    return false;
  }
  if (!isPlayableSong(song)) {
    const notPlayableMessage = song.status === 'generating'
      ? '歌曲仍在生成中，完成后即可播放'
      : song.status === 'unknown'
        ? '任务提交结果未知，请先核对生成任务状态'
        : '歌曲生成失败，无法播放';
    playerError.set(notPlayableMessage);
    return false;
  }

  const request = ++playRequest;
  desiredPlaying = shouldPlay;
  selectionInFlight = true;
  playerError.set(null);
  audioElement?.pause();
  playbackStore.update((state) => ({
    ...state,
    song_id: song.id,
    playing: false,
    position_seconds: 0,
    duration_seconds: song.duration_seconds ?? 0,
  }));
  void loadLyricsForSong(song, true);

  if (!audioElement) {
    selectionInFlight = false;
    desiredPlaying = false;
    if (shouldPlay) playerError.set('播放器尚未就绪，请重试');
    return false;
  }

  try {
    audioElement.src = await resolvePlayerResourceUrl(song.audio_url!);
    if (request !== playRequest) return false;
    loadedSongId = song.id;
    audioElement.currentTime = 0;
    audioElement.volume = get(playbackStore).volume;
    audioElement.muted = get(playbackStore).muted;
    audioElement.load();
    if (!shouldPlay) return true;
    await playWithRetry(audioElement, request);
    if (request !== playRequest) return false;
    playbackStore.update((state) => ({ ...state, playing: true }));
    return true;
  } catch (error) {
    if (request !== playRequest) return false;
    desiredPlaying = false;
    playbackStore.update((state) => ({ ...state, playing: false }));
    playerError.set(error instanceof Error && error.name !== 'AbortError' ? error.message : '音频播放失败，请重试');
    return false;
  } finally {
    if (request === playRequest) selectionInFlight = false;
  }
}

// 切歌时旧播放被暂停可能让 play() 以 AbortError 结束，稍等再重试一次即可恢复
async function playWithRetry(element: HTMLAudioElement, request: number): Promise<void> {
  try {
    await element.play();
  } catch (error) {
    const transient = error instanceof DOMException &&
      (error.name === 'AbortError' || error.name === 'NotAllowedError');
    if (!transient || request !== playRequest) throw error;
    await new Promise((resolve) => setTimeout(resolve, 120));
    if (request !== playRequest) return;
    await element.play();
  }
}

export function playSongById(songId: string): Promise<boolean> {
  return selectSongById(songId, true);
}

export async function toggleSongById(songId: string): Promise<boolean> {
  const state = get(playbackStore);
  if (state.song_id !== songId) {
    // 不同歌曲 → 切歌并自动播放
    return playSongById(songId);
  }
  // 同一首歌 → toggle 播放/暂停
  if (state.playing || desiredPlaying) {
    pause();
    return false;
  }
  return resume();
}

export async function playLatest(): Promise<boolean> {
  if (get(songStore).length === 0) await refreshLibrary();
  const latest = getPlayableSongs(get(songStore))[0];
  if (!latest) {
    playerError.set('暂无可播放歌曲');
    return false;
  }
  return playSongById(latest.id);
}

async function resume(): Promise<boolean> {
  const current = get(currentSong);
  if (!current) return playLatest();
  if (!audioElement?.src) return playSongById(current.id);

  const request = ++playRequest;
  desiredPlaying = true;
  playerError.set(null);
  void unlockAudioGraph();
  try {
    if (audioElement.ended || audioElement.currentTime >= audioElement.duration) {
      audioElement.currentTime = 0;
    }
    await audioElement.play();
    if (request !== playRequest) return false;
    playbackStore.update((state) => ({ ...state, playing: true }));
    return true;
  } catch (error) {
    if (request !== playRequest) return false;
    desiredPlaying = false;
    playbackStore.update((state) => ({ ...state, playing: false }));
    playerError.set(error instanceof Error ? error.message : '音频播放失败，请重试');
    return false;
  }
}

export function pause(): void {
  playRequest += 1;
  desiredPlaying = false;
  // 切歌途中暂停会让在途选择的旧令牌失效，其 finally 不再复位该标志，必须在这里复位
  selectionInFlight = false;
  audioElement?.pause();
  playbackStore.update((state) => ({ ...state, playing: false }));
}

export function stop(): void {
  pause();
  if (audioElement) audioElement.currentTime = 0;
  playbackStore.update((state) => ({ ...state, position_seconds: 0 }));
}

export function togglePlayback(): Promise<boolean> {
  if (get(playbackStore).playing || desiredPlaying) {
    pause();
    return Promise.resolve(false);
  }
  return resume();
}

export function previous(): Promise<boolean> {
  const songId = getSongForStep(
    get(songStore),
    get(playbackStore).song_id,
    -1,
    get(playbackStore).mode,
  );
  return songId ? playSongById(songId) : Promise.resolve(false);
}

export function next(): Promise<boolean> {
  const songId = getSongForStep(
    get(songStore),
    get(playbackStore).song_id,
    1,
    get(playbackStore).mode,
  );
  return songId ? playSongById(songId) : Promise.resolve(false);
}

export function seek(positionSeconds: number): void {
  if (!audioElement || !get(playbackStore).song_id || !Number.isFinite(positionSeconds)) return;
  const duration = Number.isFinite(audioElement.duration)
    ? audioElement.duration
    : get(playbackStore).duration_seconds;
  const position = Math.min(Math.max(positionSeconds, 0), Math.max(duration, 0));
  audioElement.currentTime = position;
  playbackStore.update((state) => ({ ...state, position_seconds: position }));
}

export function setVolume(volume: number): void {
  const normalized = clampVolume(volume, get(playbackStore).volume);
  if (audioElement) audioElement.volume = normalized;
  playbackStore.update((state) => ({ ...state, volume: normalized }));
  persistPreferences();
}

export function setMuted(muted: boolean): void {
  if (audioElement) audioElement.muted = muted;
  playbackStore.update((state) => ({ ...state, muted }));
}

export function toggleMute(): void {
  setMuted(!get(playbackStore).muted);
}

export function setMode(mode: PlaybackMode): void {
  playbackStore.update((state) => ({ ...state, mode }));
  persistPreferences();
}

export function cycleMode(): void {
  const modes: PlaybackMode[] = ['sequential', 'repeat-one', 'shuffle'];
  const current = get(playbackStore).mode;
  setMode(modes[(modes.indexOf(current) + 1) % modes.length]);
}

export function getActualPlaybackState(): PlaybackState {
  return { ...get(playbackStore) };
}

// 音频真实播放位置（比 timeupdate 驱动的 store 更实时），供桌面歌词高频同步
export function getLivePlaybackPosition(): number | null {
  if (!audioElement || !audioElement.src || audioElement.readyState < 1) return null;
  return audioElement.currentTime;
}

export async function handlePlaybackEvent(event: PlaybackEvent): Promise<void> {
  switch (event.type) {
    case 'play':
      if (event.song_id) await playSongById(event.song_id);
      else await resume();
      break;
    case 'pause':
      pause();
      break;
    case 'stop':
      stop();
      break;
    case 'previous':
      await previous();
      break;
    case 'next':
      await next();
      break;
    case 'seek':
      seek(event.position_seconds);
      break;
    case 'volume':
      setVolume(event.volume);
      break;
    case 'mute':
      setMuted(event.muted);
      break;
    case 'mode':
      setMode(event.mode);
      break;
    case 'state':
      setVolume(event.state.volume);
      setMuted(event.state.muted);
      setMode(event.state.mode);
      if (!event.state.song_id) {
        clearSelection();
      } else {
        if (event.state.song_id !== get(playbackStore).song_id) {
          await selectSongById(event.state.song_id, event.state.playing);
        } else if (event.state.playing) {
          await resume();
        } else {
          pause();
        }
        seek(event.state.position_seconds);
      }
      break;
  }
}

export async function handleAssistantEvent(event: AssistantSseEvent | PlaybackEvent): Promise<void> {
  if (event.type === 'song.updated') {
    applySongUpdate(event.song);
    return;
  }
  if (event.type === 'generation.updated') {
    await refreshLibrary({ background: true });
    return;
  }
  if (event.type === 'playback') {
    await handlePlaybackEvent(event.event);
    return;
  }
  if (
    event.type === 'play' ||
    event.type === 'pause' ||
    event.type === 'stop' ||
    event.type === 'previous' ||
    event.type === 'next' ||
    event.type === 'seek' ||
    event.type === 'volume' ||
    event.type === 'mute' ||
    event.type === 'mode' ||
    event.type === 'state'
  ) {
    await handlePlaybackEvent(event);
  }
}

function handleEnded(): void {
  if (!audioElement) return;
  const songId = get(playbackStore).song_id;
  // 已经切到别的歌曲时，旧音频的 ended 不能把播放抢走
  if (!songId || songId !== loadedSongId) return;
  playRequest += 1;
  desiredPlaying = false;
  playbackStore.update((state) => ({
    ...state,
    playing: false,
    position_seconds: Number.isFinite(audioElement?.duration)
      ? (audioElement?.duration ?? state.position_seconds)
      : state.position_seconds,
  }));
  const nextSongId = getSongOnEnded(
    get(songStore),
    get(playbackStore).song_id,
    get(playbackStore).mode,
  );
  if (nextSongId) void playSongById(nextSongId);
}

export function bindAudio(element: HTMLAudioElement): () => void {
  removeAudioListeners?.();
  audioElement = element;
  element.volume = get(playbackStore).volume;
  element.muted = get(playbackStore).muted;
  bindAudioGraph(element);

  const onPlay = () => {
    playerError.set(null);
    playbackStore.update((state) => ({ ...state, playing: true }));
  };
  const onPause = () => playbackStore.update((state) => ({ ...state, playing: false }));
  const onMetadata = () => {
    element.volume = get(playbackStore).volume;
    element.muted = get(playbackStore).muted;
    syncAudioTime();
  };
  const onError = () => {
    if (!get(playbackStore).song_id) return;
    desiredPlaying = false;
    playbackStore.update((state) => ({ ...state, playing: false }));
    playerError.set('音频加载失败，请稍后重试');
  };

  element.addEventListener('play', onPlay);
  element.addEventListener('pause', onPause);
  element.addEventListener('timeupdate', syncAudioTime);
  element.addEventListener('loadedmetadata', onMetadata);
  element.addEventListener('durationchange', onMetadata);
  element.addEventListener('ended', handleEnded);
  element.addEventListener('error', onError);

  const unbind = () => {
    element.removeEventListener('play', onPlay);
    element.removeEventListener('pause', onPause);
    element.removeEventListener('timeupdate', syncAudioTime);
    element.removeEventListener('loadedmetadata', onMetadata);
    element.removeEventListener('durationchange', onMetadata);
    element.removeEventListener('ended', handleEnded);
    element.removeEventListener('error', onError);
    if (audioElement === element) {
      element.pause();
      audioElement = null;
      releaseAudioGraph();
    }
  };
  removeAudioListeners = unbind;
  return () => {
    unbind();
    if (removeAudioListeners === unbind) removeAudioListeners = null;
  };
}
