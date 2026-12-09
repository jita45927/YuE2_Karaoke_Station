import { rgba, sampleLevel, traceWave } from './spectrumDrawing.ts';
import type { SpectrumFrame } from './spectrumDrawing.ts';
import {
  drawBlackHole,
  drawInfinity,
  drawNeon,
  drawPeak,
  drawPolyhedron,
  drawRing,
  drawSpark,
  drawWaveLayers,
} from './spectrumFancyStyles.ts';

export type { SpectrumFrame, SpectrumPalette } from './spectrumDrawing.ts';

export const SPECTRUM_BAR_COUNT = 24;

/** 按对数频率分布把 20Hz~16kHz 的能量压成 barCount 个 0~1 的等级。 */
export function computeBandLevels(frequencies: Uint8Array, barCount: number): number[] {
  const levels = new Array<number>(barCount).fill(0);
  if (barCount <= 0 || frequencies.length === 0) return levels;
  // 以 Nyquist 归一化的频率边界：0.002 ≈ 44Hz，0.72 ≈ 15.9kHz
  const lowFraction = 0.002;
  const highFraction = 0.72;
  const fractionRatio = highFraction / lowFraction;
  const edgeFraction = (index: number) =>
    lowFraction * Math.pow(fractionRatio, index / barCount);
  for (let index = 0; index < barCount; index += 1) {
    const start = Math.min(
      frequencies.length - 1,
      Math.floor(edgeFraction(index) * frequencies.length),
    );
    const end = Math.max(
      start + 1,
      Math.min(frequencies.length, Math.floor(edgeFraction(index + 1) * frequencies.length)),
    );
    let sum = 0;
    for (let bin = start; bin < end; bin += 1) sum += frequencies[bin];
    // 低频能量天然强、高频弱：压低低频并抬升高频，避免左侧顶满、右侧空荡
    const gain = 0.5 + (0.7 * index) / Math.max(1, barCount - 1);
    let level = Math.pow((sum / Math.max(end - start, 1) / 255) * gain, 1.2);
    // 软膝压缩峰值，任何频段都不会长时间贴顶，保留顶部余量
    if (level > 0.72) level = 0.72 + (level - 0.72) * 0.45;
    levels[index] = Math.min(0.95, level);
  }
  return levels;
}

function drawBars({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  // 经典风格保持原本的简洁观感：纯强调色、平直柱形、无渐变无圆角
  const slot = width / levels.length;
  const barWidth = Math.max(1, slot * 0.55);
  context.fillStyle = palette.accent;
  for (let index = 0; index < levels.length; index += 1) {
    const barHeight = Math.max(ratio, levels[index] * (height - 2 * ratio));
    context.fillRect(index * slot + (slot - barWidth) / 2, height - barHeight, barWidth, barHeight);
  }
}

function drawMirror({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const slot = width / levels.length;
  const barWidth = Math.max(1, slot * 0.55);
  const center = height / 2;
  const maxHeight = center - 2 * ratio;
  const gradient = context.createLinearGradient(0, 0, 0, height);
  gradient.addColorStop(0, palette.soft);
  gradient.addColorStop(0.5, palette.accent);
  gradient.addColorStop(1, palette.soft);
  context.fillStyle = gradient;
  for (let index = 0; index < levels.length; index += 1) {
    const half = Math.max(ratio * 0.5, levels[index] * maxHeight);
    const x = index * slot + (slot - barWidth) / 2;
    // 两端都保持圆形端帽
    context.beginPath();
    context.roundRect(x, center - half, barWidth, half * 2, barWidth / 2);
    context.fill();
  }
}

function drawWave({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const center = height / 2;
  const maxHeight = center - 2 * ratio;
  const samples = Math.max(64, levels.length * 6);
  const top: { x: number; y: number }[] = [];
  for (let index = 0; index < samples; index += 1) {
    const x = (index / (samples - 1)) * width;
    const amplitude = Math.max(
      ratio * 0.4,
      sampleLevel(levels, (index / (samples - 1)) * (levels.length - 1)) * maxHeight,
    );
    top.push({ x, y: center - amplitude });
  }

  context.beginPath();
  traceWave(context, top);
  for (let index = top.length - 1; index >= 0; index -= 1) {
    context.lineTo(top[index].x, center + (center - top[index].y));
  }
  context.closePath();
  const fill = context.createLinearGradient(0, 0, 0, height);
  fill.addColorStop(0, rgba(palette.rgb, 0.06));
  fill.addColorStop(0.5, rgba(palette.rgb, 0.26));
  fill.addColorStop(1, rgba(palette.rgb, 0.06));
  context.fillStyle = fill;
  context.fill();

  const stroke = context.createLinearGradient(0, 0, width, 0);
  stroke.addColorStop(0, palette.soft);
  stroke.addColorStop(0.5, palette.accent);
  stroke.addColorStop(1, palette.soft);
  context.strokeStyle = stroke;
  context.lineWidth = Math.max(1.4, 1.6 * ratio);
  context.lineJoin = 'round';
  context.shadowColor = rgba(palette.rgb, 0.55);
  context.shadowBlur = 10 * ratio;
  for (const flip of [false, true]) {
    context.beginPath();
    traceWave(
      context,
      flip ? top.map((point) => ({ x: point.x, y: center + (center - point.y) })) : top,
    );
    context.stroke();
  }
  context.shadowBlur = 0;
}

function drawDots({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const slot = width / levels.length;
  const rows = 20;
  const radius = Math.max(0.8 * ratio, Math.min(slot * 0.22, (height / rows) * 0.36));
  const rowGap = height / rows;
  for (let index = 0; index < levels.length; index += 1) {
    const active = Math.round(levels[index] * rows);
    const x = index * slot + slot / 2;
    const shimmer = 0.9 + 0.1 * Math.sin(time / 260 + index * 0.8);
    for (let row = 0; row < rows; row += 1) {
      const y = height - rowGap * row - rowGap / 2;
      context.beginPath();
      context.arc(x, y, radius, 0, Math.PI * 2);
      if (row < active) {
        context.fillStyle = rgba(palette.rgb, Math.min(1, (0.6 + (0.4 * row) / rows) * shimmer));
      } else {
        context.fillStyle = rgba(palette.rgb, 0.09);
      }
      context.fill();
    }
  }
}

function drawBlocks({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const slot = width / levels.length;
  const blockWidth = Math.max(1, slot * 0.6);
  const rows = 16;
  const rowGap = height / rows;
  const blockHeight = Math.max(1, rowGap * 0.62);
  const radius = Math.max(1, Math.min(2 * ratio, blockWidth / 3));
  for (let index = 0; index < levels.length; index += 1) {
    const active = Math.round(levels[index] * rows);
    const x = index * slot + (slot - blockWidth) / 2;
    for (let row = 0; row < rows; row += 1) {
      const y = height - rowGap * (row + 1) + (rowGap - blockHeight) / 2;
      if (row < active) {
        context.fillStyle =
          row > rows * 0.62 ? palette.soft : rgba(palette.rgb, 0.55 + (0.45 * row) / rows);
      } else {
        context.fillStyle = rgba(palette.rgb, 0.06);
      }
      context.beginPath();
      context.roundRect(x, y, blockWidth, blockHeight, radius);
      context.fill();
    }
  }
}

export function drawSpectrum(frame: SpectrumFrame): void {
  frame.context.clearRect(0, 0, frame.width, frame.height);
  switch (frame.style) {
    case 'mirror':
      drawMirror(frame);
      break;
    case 'wave':
      drawWave(frame);
      break;
    case 'dots':
      drawDots(frame);
      break;
    case 'blocks':
      drawBlocks(frame);
      break;
    case 'neon':
      drawNeon(frame);
      break;
    case 'peak':
      drawPeak(frame);
      break;
    case 'spark':
      drawSpark(frame);
      break;
    case 'ring':
      drawRing(frame);
      break;
    case 'wave6':
      drawWaveLayers(frame);
      break;
    case 'infinity':
      drawInfinity(frame);
      break;
    case 'blackhole':
      drawBlackHole(frame);
      break;
    case 'polyhedron':
      drawPolyhedron(frame);
      break;
    default:
      drawBars(frame);
  }
}
