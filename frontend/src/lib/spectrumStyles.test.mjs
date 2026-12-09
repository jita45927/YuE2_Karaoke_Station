import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DEFAULT_SPECTRUM_STYLE,
  SPECTRUM_STYLES,
  isSpectrumStyleId,
  normalizeSpectrumStyle,
  readSpectrumStyle,
  writeSpectrumStyle,
} from './spectrumStyles.ts';
import { computeBandLevels } from './spectrumRenderer.ts';

test('十三种频谱风格都可用', () => {
  const ids = ['bars', 'mirror', 'wave', 'dots', 'blocks', 'neon', 'peak', 'spark', 'ring', 'wave6', 'infinity', 'blackhole', 'polyhedron'];
  assert.equal(SPECTRUM_STYLES.length, ids.length);
  for (const id of ids) {
    assert.equal(isSpectrumStyleId(id), true);
    assert.equal(normalizeSpectrumStyle(id), id);
  }
});

test('未知频谱风格回退经典', () => {
  assert.equal(normalizeSpectrumStyle('unknown'), DEFAULT_SPECTRUM_STYLE);
  assert.equal(normalizeSpectrumStyle(undefined), 'bars');
  assert.equal(isSpectrumStyleId(42), false);
});

test('频谱风格存储读写往返', () => {
  const raw = writeSpectrumStyle('wave');
  assert.equal(readSpectrumStyle(raw), 'wave');
  assert.equal(readSpectrumStyle(null), DEFAULT_SPECTRUM_STYLE);
  assert.equal(readSpectrumStyle('{bad json'), DEFAULT_SPECTRUM_STYLE);
  assert.equal(readSpectrumStyle(JSON.stringify({ style: 'nope' })), DEFAULT_SPECTRUM_STYLE);
});

test('频段等级落在 0~1 且随能量增大', () => {
  const quiet = new Uint8Array(128);
  const loud = new Uint8Array(128).fill(255);
  const quietLevels = computeBandLevels(quiet, 24);
  const loudLevels = computeBandLevels(loud, 24);
  assert.equal(quietLevels.length, 24);
  for (let index = 0; index < 24; index += 1) {
    assert.ok(quietLevels[index] >= 0 && quietLevels[index] <= 1);
    assert.ok(loudLevels[index] > quietLevels[index]);
  }
  assert.deepEqual(computeBandLevels(new Uint8Array(0), 24), new Array(24).fill(0));
});

test('低频不过度顶满，顶部保留余量', () => {
  const loud = new Uint8Array(128).fill(255);
  const levels = computeBandLevels(loud, 24);
  assert.ok(levels[0] <= 0.5, `低频应被明显压低，实际 ${levels[0]}`);
  assert.ok(Math.max(...levels) <= 0.95, '软膝压缩后不应有频段贴顶');
  assert.ok(levels[23] > levels[0], '高频补偿后应高于低频');
});

test('对数映射让高频能量出现在右侧频段', () => {
  const frequencies = new Uint8Array(128);
  // 10~12kHz 附近的频点，旧映射会全部挤在左侧
  for (let bin = 60; bin < 70; bin += 1) frequencies[bin] = 255;
  const levels = computeBandLevels(frequencies, 24);
  const rightEnergy = Math.max(...levels.slice(18));
  assert.ok(rightEnergy > 0.2, `右侧频段应被点亮，实际 ${rightEnergy}`);
  assert.ok(Math.max(...levels.slice(0, 8)) < 0.1);
});
