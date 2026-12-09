import assert from 'node:assert/strict';
import test from 'node:test';

import {
  ACCENT_THEMES,
  DEFAULT_ACCENT_THEME,
  normalizeAccentTheme,
} from './accentTheme.ts';

test('黄绿与七种新增配色都可用', () => {
  const ids = [
    'yellowgreen',
    'vermilion',
    'orange',
    'pink',
    'magenta',
    'fuchsia',
    'emerald',
    'cyan',
    'fruitgreen',
    'seablue',
  ];
  assert.equal(ACCENT_THEMES.length, ids.length);
  for (const id of ids) {
    assert.equal(normalizeAccentTheme(id), id);
  }
});

test('未知配色回退默认黄绿', () => {
  assert.equal(normalizeAccentTheme('unknown'), DEFAULT_ACCENT_THEME);
  assert.equal(normalizeAccentTheme(undefined), 'yellowgreen');
});
