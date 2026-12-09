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

interface PolyhedronPoint {
  x: number;
  y: number;
  z: number;
}

const POLYHEDRON_VERTICES: ReadonlyArray<readonly [number, number, number]> = [
  [-1, -1, -1],
  [1, -1, -1],
  [1, 1, -1],
  [-1, 1, -1],
  [-1, -1, 1],
  [1, -1, 1],
  [1, 1, 1],
  [-1, 1, 1],
];

const POLYHEDRON_EDGES: ReadonlyArray<readonly [number, number]> = [
  [0, 1],
  [1, 2],
  [2, 3],
  [3, 0],
  [4, 5],
  [5, 6],
  [6, 7],
  [7, 4],
  [0, 4],
  [1, 5],
  [2, 6],
  [3, 7],
];

// 12 条边各自绑定一个频段：4 条竖边低频、4 条横边中频、4 条纵深边高频
const POLYHEDRON_EDGE_BANDS: ReadonlyArray<number> = [
  8, 0, 10, 2, 12, 4, 14, 6, 16, 18, 20, 22,
];
// 按方向分组，组内独立归一化，避免高频边被低频能量淹没
const POLYHEDRON_EDGE_POOLS: ReadonlyArray<ReadonlyArray<number>> = [
  [0, 2, 4, 6],
  [1, 3, 5, 7],
  [8, 9, 10, 11],
];
const POLYHEDRON_REST_SCALE = 0.2;
const POLYHEDRON_MAX_SCALE = 2.5;

type PolyhedronState = {
  positions: Float32Array;
  edgeLevels: Float32Array;
  edgeVelocities: Float32Array;
  initialized: boolean;
};

const polyhedronStates = new WeakMap<object, PolyhedronState>();

function getPolyhedronState(context: object): PolyhedronState {
  const existing = polyhedronStates.get(context);
  if (existing) return existing;
  const positions = new Float32Array(POLYHEDRON_VERTICES.length * 3);
  POLYHEDRON_VERTICES.forEach(([x, y, z], index) => {
    positions[index * 3] = x * POLYHEDRON_REST_SCALE;
    positions[index * 3 + 1] = y * POLYHEDRON_REST_SCALE;
    positions[index * 3 + 2] = z * POLYHEDRON_REST_SCALE;
  });
  const state: PolyhedronState = {
    positions,
    edgeLevels: new Float32Array(POLYHEDRON_EDGES.length),
    edgeVelocities: new Float32Array(POLYHEDRON_EDGES.length),
    initialized: false,
  };
  polyhedronStates.set(context, state);
  return state;
}

function peakBandLevel(levels: ArrayLike<number>, band: number, bandCount: number): number {
  let peak = 0;
  for (let offset = -1; offset <= 1; offset += 1) {
    const index = Math.min(bandCount - 1, Math.max(0, band + offset));
    peak = Math.max(peak, levels[index]);
  }
  return peak;
}

/** 绕任意单位轴旋转（Rodrigues 公式）。 */
function rotateAroundAxis(point: PolyhedronPoint, axis: PolyhedronPoint, angle: number): PolyhedronPoint {
  const cos = Math.cos(angle);
  const sin = Math.sin(angle);
  const dot = point.x * axis.x + point.y * axis.y + point.z * axis.z;
  return {
    x: point.x * cos + (axis.y * point.z - axis.z * point.y) * sin + axis.x * dot * (1 - cos),
    y: point.y * cos + (axis.z * point.x - axis.x * point.z) * sin + axis.y * dot * (1 - cos),
    z: point.z * cos + (axis.x * point.y - axis.y * point.x) * sin + axis.z * dot * (1 - cos),
  };
}

/**
 * 多面体：静音时是发光线立方体，12 条边各映射一个频段；
 * 每条边按目标长度做位置约束求解，8 个顶点被拉开/收拢，形成随音乐起伏的多面体。
 * 整体绕一条倾斜轴缓慢旋转，并按深度决定绘制顺序。
 */
export function drawPolyhedron({ context, width, height, ratio, levels, palette, time }: SpectrumFrame): void {
  const centerX = width / 2;
  const centerY = height / 2;
  const base = Math.min(width, height) * 0.18;
  const cameraDistance = base * 10;
  const idlePulse = 1 + 0.015 * Math.sin(time / 1200);
  const bandCount = levels.length;
  const axisLength = Math.hypot(0.42, 1, 0.24);
  const axis: PolyhedronPoint = {
    x: 0.42 / axisLength,
    y: 1 / axisLength,
    z: 0.24 / axisLength,
  };
  // 固定等距倾角，避免旋转过程中出现“正面正方形”的瞬间
  const tiltX: PolyhedronPoint = { x: 1, y: 0, z: 0 };
  const tiltY: PolyhedronPoint = { x: 0, y: 1, z: 0 };
  const angle = time * 0.0004 + 0.16;

  // 12 条边分别绑定频段，按方向分组后做约束求解
  const state = getPolyhedronState(context);
  const rawEdgeLevels = POLYHEDRON_EDGE_BANDS.map((band) =>
    peakBandLevel(levels, band, bandCount),
  );
  const poolMax = POLYHEDRON_EDGE_POOLS.map((edgeIndices) =>
    Math.max(...edgeIndices.map((index) => rawEdgeLevels[index])),
  );
  const targetEdgeLevels = rawEdgeLevels.map((raw, index) => {
    const pool = index >= 8 ? 2 : index % 2;
    const max = poolMax[pool];
    return max < 0.02 ? 0 : Math.min(1, Math.pow(raw / max, 0.55));
  });

  // 用弹簧响应替代线性平滑：起音快、带一点过冲，形成更明显的跳动感
  const springStiffness = 0.45;
  const springDamping = 0.55;
  const maxEdgeLevel = 1.2;
  for (let index = 0; index < targetEdgeLevels.length; index += 1) {
    if (!state.initialized) {
      state.edgeLevels[index] = targetEdgeLevels[index];
      state.edgeVelocities[index] = 0;
      continue;
    }
    const current = state.edgeLevels[index];
    const velocity =
      (state.edgeVelocities[index] + (targetEdgeLevels[index] - current) * springStiffness) *
      springDamping;
    const next = current + velocity;
    if (next <= 0) {
      state.edgeLevels[index] = 0;
      state.edgeVelocities[index] = 0;
    } else if (next >= maxEdgeLevel) {
      state.edgeLevels[index] = maxEdgeLevel;
      state.edgeVelocities[index] = 0;
    } else {
      state.edgeLevels[index] = next;
      state.edgeVelocities[index] = velocity;
    }
  }
  state.initialized = true;

  const edgeScales = Array.from(
    state.edgeLevels,
    (level) => POLYHEDRON_REST_SCALE + (POLYHEDRON_MAX_SCALE - POLYHEDRON_REST_SCALE) * level,
  );
  // 每个顶点用相邻三条边的平均目标尺寸作为锚点，防止约束把立方体拉散
  const vertexScales = new Float32Array(POLYHEDRON_VERTICES.length);
  const vertexCounts = new Uint8Array(POLYHEDRON_VERTICES.length);
  POLYHEDRON_EDGES.forEach(([from, to], index) => {
    vertexScales[from] += edgeScales[index];
    vertexScales[to] += edgeScales[index];
    vertexCounts[from] += 1;
    vertexCounts[to] += 1;
  });
  for (let index = 0; index < vertexScales.length; index += 1) {
    vertexScales[index] /= Math.max(1, vertexCounts[index]);
  }

  // 位置约束求解：12 条边拉向各自目标长度，锚点负责保持立方体拓扑
  const positions = state.positions;
  for (let iteration = 0; iteration < 10; iteration += 1) {
    POLYHEDRON_EDGES.forEach(([from, to], edgeIndex) => {
      const fromOffset = from * 3;
      const toOffset = to * 3;
      const dx = positions[toOffset] - positions[fromOffset];
      const dy = positions[toOffset + 1] - positions[fromOffset + 1];
      const dz = positions[toOffset + 2] - positions[fromOffset + 2];
      const length = Math.hypot(dx, dy, dz);
      if (length < 1e-6) return;
      const targetLength = 2 * edgeScales[edgeIndex];
      const correction = ((targetLength - length) / length) * 0.5;
      positions[fromOffset] -= dx * correction;
      positions[fromOffset + 1] -= dy * correction;
      positions[fromOffset + 2] -= dz * correction;
      positions[toOffset] += dx * correction;
      positions[toOffset + 1] += dy * correction;
      positions[toOffset + 2] += dz * correction;
    });

    for (let index = 0; index < POLYHEDRON_VERTICES.length; index += 1) {
      const [x, y, z] = POLYHEDRON_VERTICES[index];
      const offset = index * 3;
      positions[offset] += (x * vertexScales[index] - positions[offset]) * 0.05;
      positions[offset + 1] += (y * vertexScales[index] - positions[offset + 1]) * 0.05;
      positions[offset + 2] += (z * vertexScales[index] - positions[offset + 2]) * 0.05;
    }
  }

  // 限制极端值，避免目标长度差异过大时数值发散
  const maxPositionRadius = 8;
  for (let index = 0; index < POLYHEDRON_VERTICES.length; index += 1) {
    const offset = index * 3;
    const radius = Math.hypot(positions[offset], positions[offset + 1], positions[offset + 2]);
    if (radius > maxPositionRadius) {
      const scale = maxPositionRadius / radius;
      positions[offset] *= scale;
      positions[offset + 1] *= scale;
      positions[offset + 2] *= scale;
    }
  }

  const points = POLYHEDRON_VERTICES.map((_, index) => {
    const offset = index * 3;
    const radius = base * idlePulse;
    // 顶点位置来自约束求解结果
    // 投影时统一乘回画布尺度
    const tilted = rotateAroundAxis(
      rotateAroundAxis(
        {
          x: positions[offset] * radius,
          y: positions[offset + 1] * radius,
          z: positions[offset + 2] * radius,
        },
        tiltX,
        -0.42,
      ),
      tiltY,
      0.62,
    );
    const rotated = rotateAroundAxis(tilted, axis, angle);
    const perspective = cameraDistance / Math.max(1, cameraDistance + rotated.z);
    return {
      x: centerX + rotated.x * perspective,
      y: centerY + rotated.y * perspective,
      z: rotated.z,
    };
  });

  // 以最远/最近顶点的深度为基准，映射到 0（远）~1（近）
  const maxZ = base * Math.sqrt(3) * idlePulse * POLYHEDRON_MAX_SCALE;
  const depthOf = (z: number) =>
    Math.max(0, Math.min(1, (maxZ - z) / Math.max(1, 2 * maxZ)));

  context.lineJoin = 'round';
  context.lineCap = 'round';

  // 中心微弱光晕，强调旋转轴心
  const centerGlow = context.createRadialGradient(centerX, centerY, 0, centerX, centerY, base * 0.9);
  centerGlow.addColorStop(0, rgba(palette.rgb, 0.12));
  centerGlow.addColorStop(1, rgba(palette.rgb, 0));
  context.fillStyle = centerGlow;
  context.beginPath();
  context.arc(centerX, centerY, base * 0.9, 0, Math.PI * 2);
  context.fill();

  const edges = POLYHEDRON_EDGES.map(([from, to]) => ({
    from: points[from],
    to: points[to],
    z: (points[from].z + points[to].z) / 2,
  })).sort((left, right) => right.z - left.z);

  // 外发光：固定粗细与强度
  context.strokeStyle = rgba(palette.rgb, 0.18);
  context.lineWidth = 12 * ratio;
  context.beginPath();
  for (const edge of edges) {
    context.moveTo(edge.from.x, edge.from.y);
    context.lineTo(edge.to.x, edge.to.y);
  }
  context.stroke();

  // 主线条：固定粗细、亮度和光晕
  for (const edge of edges) {
    context.strokeStyle = rgba(palette.rgb, 0.9);
    context.lineWidth = 2 * ratio;
    context.shadowColor = rgba(palette.rgb, 0.7);
    context.shadowBlur = 10 * ratio;
    context.beginPath();
    context.moveTo(edge.from.x, edge.from.y);
    context.lineTo(edge.to.x, edge.to.y);
    context.stroke();
  }
  context.shadowBlur = 0;

  // 8 个角画成统一大小的发光节点，不随频段或深度变化
  const cornerDotRadius = 2.4 * ratio;
  for (const point of [...points].sort((left, right) => right.z - left.z)) {
    const depth = depthOf(point.z);
    context.beginPath();
    context.arc(point.x, point.y, cornerDotRadius, 0, Math.PI * 2);
    context.fillStyle = rgba(palette.rgb, 0.45 + 0.55 * depth);
    context.shadowColor = rgba(palette.rgb, 0.8);
    context.shadowBlur = 8 * ratio;
    context.fill();
  }
  context.shadowBlur = 0;
}
