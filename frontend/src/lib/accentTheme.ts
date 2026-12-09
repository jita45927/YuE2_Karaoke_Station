export type AccentThemeId =
  | 'yellowgreen'
  | 'vermilion'
  | 'orange'
  | 'pink'
  | 'magenta'
  | 'fuchsia'
  | 'emerald'
  | 'cyan'
  | 'fruitgreen'
  | 'seablue';

export interface AccentPalette {
  id: AccentThemeId;
  label: string;
  accent: string;
  rgb: string;
  soft: string;
  contrast: string;
}

export const ACCENT_THEME_STORAGE_KEY = 'yue2.ui.accent.v1';

export const ACCENT_THEMES: AccentPalette[] = [
  { id: 'yellowgreen', label: '黄绿', accent: '#e8ff65', rgb: '232, 255, 101', soft: '#b8cf65', contrast: '#111111' },
  { id: 'vermilion', label: '朱红', accent: '#ff5a45', rgb: '255, 90, 69', soft: '#ff8f80', contrast: '#1d0b08' },
  { id: 'orange', label: '橘黄', accent: '#ffa53d', rgb: '255, 165, 61', soft: '#ffc27a', contrast: '#241304' },
  { id: 'pink', label: '粉红', accent: '#ff8ab5', rgb: '255, 138, 181', soft: '#ffb6d0', contrast: '#2a0f1a' },
  { id: 'magenta', label: '紫红', accent: '#7c3aed', rgb: '124, 58, 237', soft: '#a78bfa', contrast: '#140a2b' },
  { id: 'fuchsia', label: '品红', accent: '#e0218a', rgb: '224, 33, 138', soft: '#f06ab3', contrast: '#2b0a1c' },
  { id: 'emerald', label: '宝石绿', accent: '#0fe89a', rgb: '15, 232, 154', soft: '#7dffcf', contrast: '#03261b' },
  { id: 'cyan', label: '青色', accent: '#3fd4c9', rgb: '63, 212, 201', soft: '#8fe8e1', contrast: '#06231f' },
  { id: 'fruitgreen', label: '果绿', accent: '#8fd14f', rgb: '143, 209, 79', soft: '#b9e28a', contrast: '#13240a' },
  { id: 'seablue', label: '海蓝', accent: '#4f9df8', rgb: '79, 157, 248', soft: '#9ac5fb', contrast: '#ffffff' },
];

export const DEFAULT_ACCENT_THEME: AccentThemeId = 'yellowgreen';

export function normalizeAccentTheme(value: unknown): AccentThemeId {
  const match = ACCENT_THEMES.find((theme) => theme.id === value);
  return match ? match.id : DEFAULT_ACCENT_THEME;
}

export function readStoredAccentTheme(): AccentThemeId {
  try {
    return normalizeAccentTheme(globalThis.localStorage?.getItem(ACCENT_THEME_STORAGE_KEY));
  } catch {
    return DEFAULT_ACCENT_THEME;
  }
}

/** 只改强调色变量，页面背景与中性色保持不变。 */
export function applyAccentTheme(value: unknown): AccentThemeId {
  const id = normalizeAccentTheme(value);
  const palette = ACCENT_THEMES.find((theme) => theme.id === id)!;
  if (typeof document !== 'undefined') {
    const root = document.documentElement;
    root.dataset.accent = palette.id;
    root.style.setProperty('--accent', palette.accent);
    root.style.setProperty('--accent-rgb', palette.rgb);
    root.style.setProperty('--accent-soft', palette.soft);
    root.style.setProperty('--accent-contrast', palette.contrast);
  }
  try {
    globalThis.localStorage?.setItem(ACCENT_THEME_STORAGE_KEY, id);
  } catch {
    // 存储被禁用时配色仍在当前窗口生效
  }
  return id;
}

export function initAccentTheme(): AccentThemeId {
  return applyAccentTheme(readStoredAccentTheme());
}

/** 主窗口切换配色时，已打开的桌面歌词窗口同步更新扫色与圆点颜色。 */
export function watchAccentThemeChanges(): void {
  if (typeof window === 'undefined') return;
  window.addEventListener('storage', (event) => {
    if (event.key === ACCENT_THEME_STORAGE_KEY && event.newValue) {
      applyAccentTheme(event.newValue);
    }
  });
}
