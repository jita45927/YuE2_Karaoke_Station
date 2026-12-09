const WINDOW_WIDTH = 700;
const WINDOW_HEIGHT = 130;
const LYRICS_STATUSES = new Set([
  'missing',
  'pending',
  'processing',
  'ready',
  'estimated',
  'instrumental',
  'failed',
]);

const ALIGNMENTS = new Set(['left', 'center', 'right']);

const DEFAULT_APPEARANCE = Object.freeze({
  fontSize: 42,
  color: '#ffffff',
  opacity: 0.92,
  strokeWidth: 2,
  strokeColor: '#101014',
  shadow: true,
  shadowBlur: 12,
  windowWidth: WINDOW_WIDTH,
  alignment: 'center',
});

const DEFAULT_SETTINGS = Object.freeze({
  version: 1,
  position: Object.freeze({ x: null, y: null }),
  appearance: DEFAULT_APPEARANCE,
  locked: false,
});

const EMPTY_PLAYBACK = Object.freeze({
  song_id: null,
  status: 'missing',
  playing: false,
  position_seconds: 0,
  current_line: null,
  next_line: null,
  lyrics_pending: false,
});

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function finiteInRange(value, minimum, maximum) {
  return typeof value === 'number' && Number.isFinite(value) && value >= minimum && value <= maximum;
}

function validColor(value) {
  return typeof value === 'string' && /^#[0-9a-fA-F]{6}$/.test(value);
}

function cloneDefaults() {
  return {
    version: 1,
    position: { x: null, y: null },
    appearance: { ...DEFAULT_APPEARANCE },
    locked: false,
  };
}

function normalizeSettings(value) {
  const normalized = cloneDefaults();
  if (!isRecord(value)) return normalized;

  if (isRecord(value.position)) {
    if (finiteInRange(value.position.x, -1000000, 1000000)) normalized.position.x = Math.round(value.position.x);
    if (finiteInRange(value.position.y, -1000000, 1000000)) normalized.position.y = Math.round(value.position.y);
  }
  if ((normalized.position.x === null) !== (normalized.position.y === null)) {
    normalized.position = { x: null, y: null };
  }

  const appearance = isRecord(value.appearance) ? value.appearance : {};
  if (finiteInRange(appearance.fontSize, 18, 45)) normalized.appearance.fontSize = Math.round(appearance.fontSize);
  if (validColor(appearance.color)) normalized.appearance.color = appearance.color.toLowerCase();
  if (finiteInRange(appearance.opacity, 0.15, 1)) normalized.appearance.opacity = appearance.opacity;
  if (finiteInRange(appearance.strokeWidth, 0, 8)) normalized.appearance.strokeWidth = appearance.strokeWidth;
  if (validColor(appearance.strokeColor)) normalized.appearance.strokeColor = appearance.strokeColor.toLowerCase();
  if (typeof appearance.shadow === 'boolean') normalized.appearance.shadow = appearance.shadow;
  if (finiteInRange(appearance.shadowBlur, 0, 32)) normalized.appearance.shadowBlur = appearance.shadowBlur;
  if (finiteInRange(appearance.windowWidth, 360, 1600)) normalized.appearance.windowWidth = Math.round(appearance.windowWidth);
  if (ALIGNMENTS.has(appearance.alignment)) normalized.appearance.alignment = appearance.alignment;
  if (typeof value.locked === 'boolean') normalized.locked = value.locked;
  return normalized;
}

function validateAppearancePatch(patch) {
  if (!isRecord(patch)) throw new TypeError('桌面歌词外观设置必须是对象');
  const validated = {};
  for (const [key, value] of Object.entries(patch)) {
    switch (key) {
      case 'fontSize':
        if (!finiteInRange(value, 18, 45)) throw new RangeError('字号必须在 18 到 45 之间');
        validated.fontSize = Math.round(value);
        break;
      case 'color':
      case 'strokeColor':
        if (!validColor(value)) throw new TypeError(`${key} 必须是 #RRGGBB 颜色`);
        validated[key] = value.toLowerCase();
        break;
      case 'opacity':
        if (!finiteInRange(value, 0.15, 1)) throw new RangeError('透明度必须在 0.15 到 1 之间');
        validated.opacity = value;
        break;
      case 'strokeWidth':
        if (!finiteInRange(value, 0, 8)) throw new RangeError('描边宽度必须在 0 到 8 之间');
        validated.strokeWidth = value;
        break;
      case 'shadowBlur':
        if (!finiteInRange(value, 0, 32)) throw new RangeError('阴影模糊必须在 0 到 32 之间');
        validated.shadowBlur = value;
        break;
      case 'shadow':
        if (typeof value !== 'boolean') throw new TypeError('shadow 必须是布尔值');
        validated.shadow = value;
        break;
      case 'windowWidth':
        if (!finiteInRange(value, 360, 1600)) throw new RangeError('歌词框宽度必须在 360 到 1600 之间');
        validated.windowWidth = Math.round(value);
        break;
      case 'alignment':
        if (!ALIGNMENTS.has(value)) throw new TypeError('对齐方式必须是 left、center 或 right');
        validated.alignment = value;
        break;
      default:
        throw new TypeError(`不支持的桌面歌词外观字段：${key}`);
    }
  }
  return validated;
}

function validateLine(value, field) {
  if (value === null) return null;
  if (!isRecord(value)) throw new TypeError(`${field} 必须是歌词行或 null`);
  if (typeof value.text !== 'string' || value.text.length > 2000) {
    throw new TypeError(`${field}.text 必须是不超过 2000 字符的字符串`);
  }
  if (!finiteInRange(value.start_seconds, 0, 86400)) {
    throw new RangeError(`${field}.start_seconds 必须是有效播放秒数`);
  }
  return { text: value.text, start_seconds: value.start_seconds };
}

function validatePlaybackState(value) {
  if (!isRecord(value)) throw new TypeError('桌面歌词播放状态必须是对象');
  if (value.song_id !== null && (typeof value.song_id !== 'string' || value.song_id.length > 256)) {
    throw new TypeError('song_id 必须是字符串或 null');
  }
  if (!LYRICS_STATUSES.has(value.status)) throw new TypeError('无效的歌词状态');
  if (typeof value.playing !== 'boolean') throw new TypeError('playing 必须是布尔值');
  if (!finiteInRange(value.position_seconds, 0, 86400)) throw new RangeError('无效的播放位置');
  return {
    song_id: value.song_id,
    status: value.status,
    playing: value.playing,
    position_seconds: value.position_seconds,
    current_line: validateLine(value.current_line, 'current_line'),
    next_line: validateLine(value.next_line, 'next_line'),
    lyrics_pending: value.lyrics_pending === true,
  };
}

function clamp(value, minimum, maximum) {
  return Math.min(Math.max(value, minimum), maximum);
}

function restoreWindowBounds(position, workAreas, primaryWorkArea, size = {}) {
  const width = size.width || WINDOW_WIDTH;
  const height = size.height || WINDOW_HEIGHT;
  const primary = primaryWorkArea || workAreas[0];
  if (!primary) throw new Error('没有可用的屏幕工作区');

  const hasSavedPosition = isRecord(position) && Number.isFinite(position.x) && Number.isFinite(position.y);
  let area = primary;
  let x;
  let y;
  if (hasSavedPosition) {
    area = workAreas.find((candidate) =>
      position.x >= candidate.x && position.x < candidate.x + candidate.width &&
      position.y >= candidate.y && position.y < candidate.y + candidate.height
    ) || primary;
    x = position.x;
    y = position.y;
  } else {
    x = primary.x + Math.round((primary.width - width) / 2);
    y = primary.y + primary.height - height - 64;
  }

  return {
    x: clamp(Math.round(x), area.x, Math.max(area.x, area.x + area.width - width)),
    y: clamp(Math.round(y), area.y, Math.max(area.y, area.y + area.height - height)),
    width: Math.min(width, area.width),
    height: Math.min(height, area.height),
  };
}

module.exports = {
  DEFAULT_APPEARANCE,
  DEFAULT_SETTINGS,
  EMPTY_PLAYBACK,
  WINDOW_HEIGHT,
  WINDOW_WIDTH,
  normalizeSettings,
  restoreWindowBounds,
  validateAppearancePatch,
  validatePlaybackState,
};
