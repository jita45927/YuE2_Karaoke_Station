import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_EQ_PRESET,
  EQ_BAND_FREQUENCIES,
  EQ_PRESETS,
  getEqPreset,
  readEqPreset,
  writeEqPreset,
} from './eqPresets.ts';

test('八种 EQ 预设频段完整，原声保持全频段零增益', () => {
  assert.deepEqual(
    EQ_PRESETS.map((preset) => preset.label),
    ['原声', '流行', '摇滚', '古典', '爵士', '电子', '嘻哈', '人声'],
  );
  for (const preset of EQ_PRESETS) {
    assert.equal(preset.gains.length, EQ_BAND_FREQUENCIES.length);
    assert.ok(preset.gains.every((gain) => Number.isFinite(gain) && Math.abs(gain) <= 12));
  }
  assert.deepEqual(getEqPreset('acoustic').gains, Array(EQ_BAND_FREQUENCIES.length).fill(0));
  assert.equal(DEFAULT_EQ_PRESET, 'acoustic');
});

test('EQ 预设序列化可恢复，损坏或未知值回退到原声', () => {
  for (const preset of EQ_PRESETS) {
    assert.equal(readEqPreset(writeEqPreset(preset.id)), preset.id);
  }
  assert.equal(readEqPreset(null), 'acoustic');
  assert.equal(readEqPreset('{broken'), 'acoustic');
  assert.equal(readEqPreset('{"preset":"unknown"}'), 'acoustic');
  assert.equal(readEqPreset('{"preset":1}'), 'acoustic');
});
