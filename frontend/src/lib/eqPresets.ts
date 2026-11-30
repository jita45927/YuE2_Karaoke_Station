export type EqPresetId =
  | 'acoustic'
  | 'pop'
  | 'rock'
  | 'classical'
  | 'jazz'
  | 'electronic'
  | 'hip-hop'
  | 'vocal';

export interface EqPreset {
  id: EqPresetId;
  label: string;
  gains: readonly number[];
}

export const EQ_BAND_FREQUENCIES = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000] as const;
export const DEFAULT_EQ_PRESET: EqPresetId = 'acoustic';

export const EQ_PRESETS: readonly EqPreset[] = [
  { id: 'acoustic', label: '原声', gains: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0] },
  { id: 'pop', label: '流行', gains: [-1, 2, 4, 5, 3, 0, -1, 2, 3, 2] },
  { id: 'rock', label: '摇滚', gains: [4, 5, 3, 1, -1, -1, 1, 3, 4, 4] },
  { id: 'classical', label: '古典', gains: [3, 2, 0, 0, 0, 0, -2, -2, -1, 2] },
  { id: 'jazz', label: '爵士', gains: [2, 3, 1, 2, -1, -1, 0, 2, 3, 2] },
  { id: 'electronic', label: '电子', gains: [5, 4, 1, 0, -2, 1, 1, 3, 4, 5] },
  { id: 'hip-hop', label: '嘻哈', gains: [6, 5, 2, 1, -1, -1, 1, 0, 1, 2] },
  { id: 'vocal', label: '人声', gains: [-2, -3, -2, 0, 2, 4, 5, 4, 2, 0] },
];

export function isEqPresetId(value: unknown): value is EqPresetId {
  return typeof value === 'string' && EQ_PRESETS.some((preset) => preset.id === value);
}

export function getEqPreset(id: EqPresetId): EqPreset {
  return EQ_PRESETS.find((preset) => preset.id === id) ?? EQ_PRESETS[0];
}

export function readEqPreset(raw: string | null): EqPresetId {
  if (!raw) return DEFAULT_EQ_PRESET;
  try {
    const value = JSON.parse(raw) as { preset?: unknown };
    return isEqPresetId(value.preset) ? value.preset : DEFAULT_EQ_PRESET;
  } catch {
    return DEFAULT_EQ_PRESET;
  }
}

export function writeEqPreset(preset: EqPresetId): string {
  return JSON.stringify({ preset });
}
