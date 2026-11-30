import test from 'node:test';
import assert from 'node:assert/strict';
import { findLyricLineIndex, parseLrc } from '../src/lib/lrc.ts';

test('解析真实 LRC、多时间戳和不同小数精度', () => {
  const lines = parseLrc(
    '\uFEFF[ti:示例]\r\n[00:01.23]第一行\r\n[00:03.5][00:07.250]重复行\r\n不是歌词',
  );
  assert.deepEqual(
    lines.map((line) => [line.start_seconds, line.text, line.estimated]),
    [
      [1.23, '第一行', false],
      [3.5, '重复行', false],
      [7.25, '重复行', false],
    ],
  );
});

test('估算标记不会被误当成真实对齐', () => {
  const lines = parseLrc('[00:00.00]【估算】第一行\n[00:05.00]【估算】第二行\n');
  assert.equal(lines.length, 2);
  assert.ok(lines.every((line) => line.estimated));
});

test('当前行定位支持首行前、普通播放、回退和后跳 seek', () => {
  const lines = parseLrc('[00:01.00]一\n[00:03.00]二\n[00:08.00]三\n');
  assert.equal(findLyricLineIndex(lines, 0.99), -1);
  assert.equal(findLyricLineIndex(lines, 1), 0);
  assert.equal(findLyricLineIndex(lines, 7.9), 1);
  assert.equal(findLyricLineIndex(lines, 20), 2);
  assert.equal(findLyricLineIndex(lines, 2), 0, '向后 seek 后应回退到第一行');
  assert.equal(findLyricLineIndex(lines, 8.01), 2, '向前 seek 后应直接定位第三行');
  assert.equal(findLyricLineIndex(lines, Number.NaN), -1);
});
