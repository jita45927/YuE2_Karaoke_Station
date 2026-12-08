import type { SpectrumStyleId } from './spectrumStyles.ts';

export interface SpectrumPalette {
  accent: string;
  soft: string;
  rgb: string;
}

export interface SpectrumFrame {
  context: CanvasRenderingContext2D;
  width: number;
  height: number;
  ratio: number;
  levels: readonly number[];
  palette: SpectrumPalette;
  style: SpectrumStyleId;
  time: number;
}

export function rgba(rgb: string, alpha: number): string {
  return `rgba(${rgb}, ${alpha})`;
}

/** 顶部带圆角的柱子（底部贴住画面边缘）。 */
export function roundedBar(
  context: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
): void {
  const r = Math.max(0, Math.min(radius, width / 2, height / 2));
  context.beginPath();
  context.moveTo(x, y + height);
  context.lineTo(x, y + r);
  context.quadraticCurveTo(x, y, x + r, y);
  context.lineTo(x + width - r, y);
  context.quadraticCurveTo(x + width, y, x + width, y + r);
  context.lineTo(x + width, y + height);
  context.closePath();
  context.fill();
}

/** 在相邻频段之间线性插值，得到的曲线不会出现台阶。 */
export function sampleLevel(levels: readonly number[], position: number): number {
  const clamped = Math.max(0, Math.min(levels.length - 1, position));
  const left = Math.floor(clamped);
  const right = Math.min(levels.length - 1, left + 1);
  const blend = clamped - left;
  return levels[left] + (levels[right] - levels[left]) * blend;
}

/** 用二次曲线穿过采样点，得到平滑开放的折线。 */
export function traceWave(
  context: CanvasRenderingContext2D,
  points: readonly { x: number; y: number }[],
): void {
  if (points.length === 0) return;
  context.moveTo(points[0].x, points[0].y);
  for (let index = 1; index < points.length - 1; index += 1) {
    const current = points[index];
    const next = points[index + 1];
    context.quadraticCurveTo(current.x, current.y, (current.x + next.x) / 2, (current.y + next.y) / 2);
  }
  const last = points[points.length - 1];
  context.lineTo(last.x, last.y);
}

/** 闭合平滑曲线：以相邻点中点为锚，二次曲线穿过每个采样点，首尾无缝衔接。 */
export function traceClosedSmooth(
  context: CanvasRenderingContext2D,
  points: readonly { x: number; y: number }[],
): void {
  if (points.length === 0) return;
  const mid = (first: { x: number; y: number }, second: { x: number; y: number }) => ({
    x: (first.x + second.x) / 2,
    y: (first.y + second.y) / 2,
  });
  const start = mid(points[points.length - 1], points[0]);
  context.beginPath();
  context.moveTo(start.x, start.y);
  for (let index = 0; index < points.length; index += 1) {
    const current = points[index];
    const anchor = mid(current, points[(index + 1) % points.length]);
    context.quadraticCurveTo(current.x, current.y, anchor.x, anchor.y);
  }
  context.closePath();
}
