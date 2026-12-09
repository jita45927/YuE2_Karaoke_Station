export type SpectrumStyleId =
  | 'bars'
  | 'mirror'
  | 'wave'
  | 'dots'
  | 'blocks'
  | 'neon'
  | 'peak'
  | 'spark'
  | 'ring'
  | 'wave6'
  | 'infinity'
  | 'blackhole'
  | 'polyhedron';

export interface SpectrumStyle {
  id: SpectrumStyleId;
  label: string;
}

export const SPECTRUM_STYLES: readonly SpectrumStyle[] = [
  { id: 'bars', label: '经典' },
  { id: 'mirror', label: '镜像' },
  { id: 'wave', label: '声波' },
  { id: 'dots', label: '光点' },
  { id: 'blocks', label: 'LED' },
  { id: 'neon', label: '霓虹' },
  { id: 'peak', label: '山峰' },
  { id: 'spark', label: '星光' },
  { id: 'ring', label: '光环' },
  { id: 'wave6', label: '叠波' },
  { id: 'infinity', label: '无限' },
  { id: 'blackhole', label: '黑洞' },
  { id: 'polyhedron', label: '盒子' },
];

export const DEFAULT_SPECTRUM_STYLE: SpectrumStyleId = 'bars';
export const SPECTRUM_STYLE_STORAGE_KEY = 'yue2.player.spectrum-style.v1';

export function isSpectrumStyleId(value: unknown): value is SpectrumStyleId {
  return typeof value === 'string' && SPECTRUM_STYLES.some((style) => style.id === value);
}

export function normalizeSpectrumStyle(value: unknown): SpectrumStyleId {
  return isSpectrumStyleId(value) ? value : DEFAULT_SPECTRUM_STYLE;
}

export function readSpectrumStyle(raw: string | null): SpectrumStyleId {
  if (!raw) return DEFAULT_SPECTRUM_STYLE;
  try {
    const value = JSON.parse(raw) as { style?: unknown };
    return normalizeSpectrumStyle(value.style);
  } catch {
    return DEFAULT_SPECTRUM_STYLE;
  }
}

export function writeSpectrumStyle(style: SpectrumStyleId): string {
  return JSON.stringify({ style });
}

export function readStoredSpectrumStyle(): SpectrumStyleId {
  try {
    return readSpectrumStyle(globalThis.localStorage?.getItem(SPECTRUM_STYLE_STORAGE_KEY) ?? null);
  } catch {
    return DEFAULT_SPECTRUM_STYLE;
  }
}

export function persistSpectrumStyle(style: SpectrumStyleId): void {
  try {
    globalThis.localStorage?.setItem(SPECTRUM_STYLE_STORAGE_KEY, writeSpectrumStyle(style));
  } catch {
    // 存储被禁用时风格仍在当前窗口生效
  }
}
