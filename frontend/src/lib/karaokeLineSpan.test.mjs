import test from 'node:test';
import assert from 'node:assert/strict';

import { karaokeLineSpanSeconds } from './desktopLyrics.ts';

test('正常相邻行按下一行起点确定扫色时长', () => {
  assert.equal(karaokeLineSpanSeconds(10, '第一行歌词正在慢慢唱', 12.5), 2.5);
});

test('长间奏不会把单行扫色拉长到几十秒', () => {
  const span = karaokeLineSpanSeconds(95.1, '曾经携手赏樱花', 127.13);
  assert.ok(span >= 1.2 && span <= 6, `span=${span}`);
  assert.ok(span < 32);
});

test('没有下一行时按字数估算并保留最短时长', () => {
  assert.equal(karaokeLineSpanSeconds(10, '短句', null), 1.2);
  assert.equal(karaokeLineSpanSeconds(10, '', undefined), 1.2);
});
