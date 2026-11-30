import test from 'node:test';
import assert from 'node:assert/strict';

import {
  isAbortError,
  isNetworkError,
  LOCAL_SERVICE_UNREACHABLE_MESSAGE,
  normalizeNetworkError,
} from './apiErrors.ts';

test('浏览器网络失败归一化为统一中文提示', () => {
  for (const error of [
    new TypeError('Failed to fetch'),
    new TypeError('fetch failed'),
    new Error('NetworkError when attempting to fetch resource.'),
  ]) {
    const normalized = normalizeNetworkError(error);
    assert.equal(normalized.message, LOCAL_SERVICE_UNREACHABLE_MESSAGE);
    assert.match(normalized.message, /无法连接本机服务/);
  }
});

test('中止错误保持原样，不被当作网络失败', () => {
  const abort = new DOMException('Aborted', 'AbortError');
  assert.equal(isAbortError(abort), true);
  assert.equal(isNetworkError(abort), false);
  assert.equal(normalizeNetworkError(abort), abort);
});

test('后端返回的业务错误保留原文', () => {
  const detail = new Error('RunningHub API Key 无效');
  assert.equal(isNetworkError(detail), false);
  assert.equal(normalizeNetworkError(detail), detail);
  assert.equal(normalizeNetworkError(detail).message, 'RunningHub API Key 无效');
});

test('非 Error 值回退为统一中文提示', () => {
  assert.equal(normalizeNetworkError('boom').message, LOCAL_SERVICE_UNREACHABLE_MESSAGE);
});
