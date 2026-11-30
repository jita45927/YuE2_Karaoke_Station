import type { LyricsLine } from './types';

const TIMESTAMP = /\[(\d{1,4}):([0-5]\d)(?:[.:](\d{1,3}))?\]/g;

function fractionMilliseconds(fraction: string | undefined): number {
  if (!fraction) return 0;
  if (fraction.length === 1) return Number(fraction) * 100;
  if (fraction.length === 2) return Number(fraction) * 10;
  return Number(fraction);
}

/** 支持一行多个时间戳、两位/三位小数；忽略 ti/ar 等元数据标签。 */
export function parseLrc(source: string): LyricsLine[] {
  const estimatedDocument = /估算(?:歌词|时间|对齐)/.test(source);
  const lines: LyricsLine[] = [];
  for (const rawLine of source.replace(/^\uFEFF/, '').split(/\r?\n/)) {
    TIMESTAMP.lastIndex = 0;
    const timestamps: number[] = [];
    let match: RegExpExecArray | null;
    let textStart = 0;
    while ((match = TIMESTAMP.exec(rawLine)) !== null) {
      if (match.index !== textStart) break;
      timestamps.push(
        Number(match[1]) * 60 + Number(match[2]) + fractionMilliseconds(match[3]) / 1000,
      );
      textStart = TIMESTAMP.lastIndex;
    }
    if (timestamps.length === 0) continue;
    const text = rawLine.slice(textStart).trim();
    const estimated = estimatedDocument || /【估算|^\[?估算/.test(text);
    for (const startSeconds of timestamps) {
      lines.push({
        start_seconds: startSeconds,
        text,
        estimated,
        confidence: null,
      });
    }
  }
  return lines.sort((left, right) => left.start_seconds - right.start_seconds);
}

/** 返回最后一个不晚于播放位置的行；首行开始前返回 -1，seek 后同样适用。 */
export function findLyricLineIndex(lines: LyricsLine[], currentTime: number): number {
  if (!Number.isFinite(currentTime) || currentTime < 0 || lines.length === 0) return -1;
  let low = 0;
  let high = lines.length;
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if (lines[middle].start_seconds <= currentTime) low = middle + 1;
    else high = middle;
  }
  return low - 1;
}
