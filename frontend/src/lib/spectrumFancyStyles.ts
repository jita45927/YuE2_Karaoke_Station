import { rgba, roundedBar, sampleLevel, traceClosedSmooth, traceWave } from './spectrumDrawing.ts';
import type { SpectrumFrame } from './spectrumDrawing.ts';

export function drawNeon({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const slot = width / levels.length;
  const barWidth = Math.max(1, slot * 0.42);
  const gradient = context.createLinearGradient(0, height, 0, 0);
  gradient.addColorStop(0, rgba(palette.rgb, 0.35));
  gradient.addColorStop(0.6, palette.accent);
  gradient.addColorStop(1, palette.soft);
  context.fillStyle = gradient;
  context.shadowColor = rgba(palette.rgb, 0.75);
  context.shadowBlur = 14 * ratio;
  for (let index = 0; index < levels.length; index += 1) {
    const barHeight = Math.max(ratio, levels[index] * (height - 2 * ratio));
    roundedBar(
      context,
      index * slot + (slot - barWidth) / 2,
      height - barHeight,
      barWidth,
      barHeight,
      barWidth / 2,
    );
  }
  context.shadowBlur = 0;
}

export function drawPeak({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const maxHeight = height - 2 * ratio;
  const samples = Math.max(120, levels.length * 8);
  const points: { x: number; y: number }[] = [];
  for (let index = 0; index < samples; index += 1) {
    const x = (index / (samples - 1)) * width;
    const level = sampleLevel(levels, (index / (samples - 1)) * (levels.length - 1));
    points.push({ x, y: height - Math.max(ratio * 0.3, level * maxHeight) });
  }

  const fill = context.createLinearGradient(0, height, 0, 0);
  fill.addColorStop(0, rgba(palette.rgb, 0.05));
  fill.addColorStop(0.7, rgba(palette.rgb, 0.4));
  fill.addColorStop(1, palette.accent);
  context.fillStyle = fill;
  const sampleWidth = width / samples + 1;
  for (const point of points) {
    context.fillRect(point.x, point.y, sampleWidth, height - point.y);
  }

  context.beginPath();
  context.moveTo(points[0].x, points[0].y);
  for (let index = 1; index < points.length; index += 1) {
    context.lineTo(points[index].x, points[index].y);
  }
  context.strokeStyle = palette.accent;
  context.lineWidth = Math.max(1.2, 1.6 * ratio);
  context.shadowColor = rgba(palette.rgb, 0.6);
  context.shadowBlur = 10 * ratio;
  context.stroke();
  context.shadowBlur = 0;
}

export function drawSpark({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const slot = width / levels.length;
  const barWidth = Math.max(1, slot * 0.16);
  for (let index = 0; index < levels.length; index += 1) {
    const barHeight = Math.max(ratio * 0.6, levels[index] * (height - 2 * ratio));
    const x = index * slot + (slot - barWidth) / 2;
    context.fillStyle = rgba(palette.rgb, 0.85);
    context.fillRect(x, height - barHeight, barWidth, barHeight);
  }
  const travel = 30 * ratio;
  for (let index = 0; index < levels.length; index += 1) {
    if (levels[index] < 0.06) continue;
    const seed = Math.sin(index * 12.9898) * 43758.5453;
    const random = seed - Math.floor(seed);
    const progress = ((time / 900) * (0.6 + random * 0.9) + random) % 1;
    const barHeight = Math.max(ratio * 0.6, levels[index] * (height - 2 * ratio));
    const x = index * slot + slot / 2;
    const y = height - barHeight - progress * travel;
    const radius = (0.9 + random * 1.4) * ratio * (1 - progress * 0.4);
    context.beginPath();
    context.arc(x, y, radius, 0, Math.PI * 2);
    context.fillStyle = rgba(palette.rgb, (1 - progress) * (0.65 + 0.35 * levels[index]));
    context.fill();
  }
}

export function drawRing({ context, width, height, ratio, levels, palette }: SpectrumFrame): void {
  const centerX = width / 2;
  const centerY = height / 2;
  const radiusX = width / 2 - 8 * ratio;
  const radiusY = height / 2 - 8 * ratio;
  const innerX = radiusX * 0.42;
  const innerY = radiusY * 0.42;
  const count = levels.length * 2;
  const lineWidth = Math.max(2, ((Math.PI * (radiusX + radiusY)) / count) * 0.22);
  context.shadowColor = rgba(palette.rgb, 0.7);
  context.shadowBlur = 9 * ratio;
  context.fillStyle = palette.accent;
  for (let angleIndex = 0; angleIndex < count; angleIndex += 1) {
    const level = levels[angleIndex < levels.length ? angleIndex : count - 1 - angleIndex];
    const angle = (angleIndex / count) * Math.PI * 2 - Math.PI / 2;
    const cos = Math.cos(angle);
    const sin = Math.sin(angle);
    const x1 = centerX + innerX * cos;
    const y1 = centerY + innerY * sin;
    const x2 = centerX + (innerX + (radiusX - innerX) * level) * cos;
    const y2 = centerY + (innerY + (radiusY - innerY) * level) * sin;
    const length = Math.max(lineWidth, Math.hypot(x2 - x1, y2 - y1));
    // 沿径向绘制两端都是圆角的胶囊条
    context.save();
    context.translate(x1, y1);
    context.rotate(angle);
    context.beginPath();
    context.roundRect(0, -lineWidth / 2, length, lineWidth, lineWidth / 2);
    context.fill();
    context.restore();
  }
  context.shadowBlur = 0;
}

interface WaveLayer {
  /** 水平相位偏移，单位为一个频段 */
  offset: number;
  /** 与左右相邻点的平滑半径，0 表示不叠加 */
  smooth: number;
  /** 振幅缩放 */
  scale: number;
  /** 随时间呼吸的调幅强度 */
  breathe: number;
  alpha: number;
  lineWidth: number;
}

// 三对折线用不同算法错位叠加：原始 / 邻域平滑延迟 / 放大并呼吸
const WAVE_LAYERS: readonly WaveLayer[] = [
  { offset: 0, smooth: 0, scale: 1, breathe: 0, alpha: 0.95, lineWidth: 1.8 },
  { offset: 0.55, smooth: 1, scale: 0.82, breathe: 0.08, alpha: 0.55, lineWidth: 1.3 },
  { offset: 1.2, smooth: 0, scale: 1.2, breathe: 0.18, alpha: 0.34, lineWidth: 1.1 },
];

export function drawWaveLayers({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const center = height / 2;
  const maxHeight = center - 2 * ratio;
  const samples = Math.max(96, levels.length * 6);
  for (const [layerIndex, layer] of WAVE_LAYERS.entries()) {
    const top: { x: number; y: number }[] = [];
    for (let index = 0; index < samples; index += 1) {
      const progress = index / (samples - 1);
      const position = progress * (levels.length - 1) + layer.offset;
      let level = sampleLevel(levels, position);
      if (layer.smooth > 0) {
        level =
          (level + sampleLevel(levels, position - layer.smooth) + sampleLevel(levels, position + layer.smooth)) / 3;
      }
      const breathe = 1 + layer.breathe * Math.sin(time / 520 + progress * Math.PI * 2);
      const amplitude = Math.max(ratio * 0.4, level * layer.scale * breathe * maxHeight);
      top.push({ x: progress * width, y: center - amplitude });
    }

    context.strokeStyle = rgba(palette.rgb, layer.alpha);
    context.lineWidth = Math.max(1, layer.lineWidth * ratio);
    context.lineJoin = 'round';
    if (layerIndex === 0) {
      context.shadowColor = rgba(palette.rgb, 0.5);
      context.shadowBlur = 8 * ratio;
    }
    context.beginPath();
    traceWave(context, top);
    context.stroke();
    context.beginPath();
    traceWave(
      context,
      top.map((point) => ({ x: point.x, y: center + (center - point.y) })),
    );
    context.stroke();
    context.shadowBlur = 0;
  }
}

interface InfinityLayer {
  scaleX: number;
  scaleY: number;
  /** 沿 Z 轴的纵深位置（相对 baseY 的比例），使三层不共面 */
  zOffset: number;
  /** 绕 X 轴的固定俯仰偏移（弧度），让三层互不平行 */
  pitchOffset: number;
  /** 绕 Y 轴的固定偏转偏移（弧度），让三层在水平方向张开 */
  yawOffset: number;
  /** 形变循环的时间偏移，使三条线处在不同扭曲阶段 */
  morphDelay: number;
  /** 频段采样偏移，使三条线的起伏错开 */
  levelShift: number;
  alpha: number;
  lineWidth: number;
  glow: boolean;
}

const INFINITY_LAYERS: readonly InfinityLayer[] = [
  { scaleX: 1, scaleY: 1, zOffset: 0, pitchOffset: 0, yawOffset: 0, morphDelay: 0, levelShift: 0, alpha: 1, lineWidth: 2.4, glow: true },
  { scaleX: 0.92, scaleY: 0.84, zOffset: -0.45, pitchOffset: 0.18, yawOffset: -0.16, morphDelay: 1100, levelShift: 7, alpha: 1, lineWidth: 2.4, glow: false },
  { scaleX: 1.06, scaleY: 1.08, zOffset: 0.45, pitchOffset: -0.18, yawOffset: 0.16, morphDelay: 2200, levelShift: 13, alpha: 1, lineWidth: 2.4, glow: false },
];

export function drawInfinity({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const centerX = width / 2;
  const centerY = height / 2;
  const baseX = width * 0.27;
  const baseY = height * 0.26;
  const segments = 240;
  const bandCount = levels.length;
  // 以 X 轴为主转轴缓慢翻转；每层再叠加自己的固定俯仰/偏转角，使三个平面互呈角度
  const tilt = time * 0.00035;
  const cameraDistance = Math.max(baseY * 3.4, 1);

  context.lineJoin = 'round';
  context.lineCap = 'round';

  for (const layer of INFINITY_LAYERS) {
    // 纯平面参数：0 = 环，1 = 无限大，9 秒完成「环 → 无限 → 环」一个循环
    const morph = 0.5 - 0.5 * Math.cos(((time - layer.morphDelay) * Math.PI * 2) / 9000);
    const points: { x: number; y: number }[] = [];
    for (let index = 0; index < segments; index += 1) {
      const t = (index / segments) * Math.PI * 2;
      const sin = Math.sin(t);
      const cos = Math.cos(t);
      const denom = 1 + sin * sin;
      const x = baseX * layer.scaleX * (cos * (1 - morph) + (cos / denom) * morph);
      const y = baseY * layer.scaleY * (sin * (1 - morph) + ((2.8 * sin * cos) / denom) * morph);
      // 频段按 π 周期映射：左右两个环得到完全对称的能量起伏，端点低频、中心高频。
      // 原先按 2π 线性映射会让低频集中在右侧端点、高频落在左侧，出现「右跳左不动」。
      const bandPhase =
        0.5 -
        0.5 *
          Math.cos(
            t * 2 + (layer.levelShift / Math.max(1, bandCount)) * Math.PI * 2,
          );
      const level = sampleLevel(
        levels,
        (((bandPhase * bandCount) % bandCount) + bandCount) % bandCount,
      );
      // 音乐驱动：对应频段能量直接放大/收缩曲线半径，再叠加轻微时间摆动
      const wobble = Math.min(
        1.5,
        Math.max(0.7, 1 + 2.2 * (level - 0.15) + 0.05 * Math.sin(time / 520 + t * 3 + layer.levelShift)),
      );
      const px = x * wobble;
      const py = y * wobble;
      // 三层都以曲线中心为支点做姿态旋转，纵深偏移只改变透视深度、不产生横向/纵向平移，
      // 避免此前 pz 参与 yaw 计算导致整层向一侧偏移、左右不均衡。
      const pitch = tilt + layer.pitchOffset;
      const pitchCos = Math.cos(pitch);
      const pitchSin = Math.sin(pitch);
      const yawCos = Math.cos(layer.yawOffset);
      const yawSin = Math.sin(layer.yawOffset);
      // 先绕 Y 轴偏转，再绕 X 轴俯仰，均在以中心为原点的局部坐标中完成
      const localX = px * yawCos;
      const localZ = -px * yawSin;
      const rotatedY = py * pitchCos - localZ * pitchSin;
      const rotatedZ = py * pitchSin + localZ * pitchCos;
      const perspective =
        cameraDistance / (cameraDistance + rotatedZ + layer.zOffset * baseY);
      points.push({
        x: centerX + localX * perspective,
        y: centerY + rotatedY * perspective,
      });
    }

    if (layer.glow) {
      // 外层光晕
      traceClosedSmooth(context, points);
      context.strokeStyle = rgba(palette.rgb, 0.22);
      context.lineWidth = 9 * ratio;
      context.stroke();
    }
    traceClosedSmooth(context, points);
    context.strokeStyle = layer.alpha >= 1 ? palette.accent : rgba(palette.rgb, layer.alpha);
    context.lineWidth = layer.lineWidth * ratio;
    if (layer.glow) {
      context.shadowColor = rgba(palette.rgb, 0.55);
      context.shadowBlur = 10 * ratio;
    }
    context.stroke();
    context.shadowBlur = 0;
  }
}

export function drawBlackHole({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const centerX = width / 2;
  const centerY = height / 2;
  const rings = 5;
  // 在内圈额外增加三条线：按最内层的半径等比缩小，保持嵌套不交叉
  const innerScales = [0.72, 0.47, 0.24];
  const outerRings = rings;
  const totalRings = outerRings + innerScales.length;
  const segments = 144;
  const maxRadiusX = width * 0.31;
  const maxRadiusY = height * 0.345;
  const bandCount = levels.length;
  const energy = levels.reduce((sum, value) => sum + value, 0) / Math.max(1, levels.length);
  const lobes = 5;
  const lobeAmplitude = 0.12 + 0.14 * energy;
  const maxShrink = 0.58;

  context.lineJoin = 'round';

  /**
   * 嵌套模型：所有圈共用同一条外轮廓 u(θ)，第 i 圈只沿半径方向向内收缩 shrink_i(θ)。
   * 因为 shrink_i 随 i 严格递增且保持为正，任意角度下 r_i > r_(i+1)，所以轮廓永不交叉。
   * 收缩量本身随角度和时间变化，于是线与线的间距会起伏，但仍是一根套一根。
   */
  for (let ring = 0; ring < totalRings; ring += 1) {
    const isInner = ring >= outerRings;
    // 外侧 5 条等距收缩；内侧 3 条按最内层半径等比缩小，保持嵌套
    const spacing = isInner ? 1 : ring / (outerRings - 1);
    const innerScale = isInner ? innerScales[ring - outerRings] : 1;
    const points: { x: number; y: number }[] = [];
    for (let index = 0; index < segments; index += 1) {
      const angle = (index / segments) * Math.PI * 2;
      const level = sampleLevel(levels, ((angle / (Math.PI * 2)) * bandCount) % bandCount);
      // 共享外轮廓：两个正弦瓣 + 频段能量驱动的径向起伏
      const outline =
        1 +
        lobeAmplitude * Math.sin(lobes * angle + time / 2600) +
        0.35 * lobeAmplitude * Math.sin(2 * lobes * angle - time / 3800 + 1.1) +
        0.85 * (level - 0.25);
      // 间距系数恒正（0.9~1.1），保证内缩量始终递增
      const gapFactor = 1 + 0.1 * Math.sin(3 * angle - time / 2400);
      const shrink = maxShrink * spacing * gapFactor;
      // 收缩扩张更强烈：能量脉动 + 缓慢的整体呼吸
      const pump = 1 + 0.28 * (energy - 0.2) + 0.06 * Math.sin(time / 700);
      const baseRadius = Math.max(isInner ? 0.02 : 0.04, outline - shrink);
      const radius = baseRadius * innerScale * pump;
      points.push({
        x: centerX + Math.cos(angle) * radius * maxRadiusX,
        y: centerY + Math.sin(angle) * radius * maxRadiusY,
      });
    }

    traceClosedSmooth(context, points);
    context.strokeStyle = rgba(palette.rgb, 0.55 + 0.4 * energy);
    context.lineWidth = Math.max(1, 1.25 * ratio);
    context.stroke();
  }
}
