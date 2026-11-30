import test from 'node:test';
import assert from 'node:assert/strict';
import { createPlaybackAnimation } from './spectrumAnimation.ts';

function fakeFrames() {
  let nextHandle = 1;
  const callbacks = new Map();
  return {
    callbacks,
    request(callback) {
      const handle = nextHandle++;
      callbacks.set(handle, callback);
      return handle;
    },
    cancel(handle) {
      callbacks.delete(handle);
    },
    runNext() {
      const entry = callbacks.entries().next().value;
      assert.ok(entry);
      const [handle, callback] = entry;
      callbacks.delete(handle);
      callback();
    },
  };
}

test('播放只保留一个动画循环，暂停与切歌不会残留重复帧', () => {
  const frames = fakeFrames();
  let draws = 0;
  const animation = createPlaybackAnimation(() => {
    draws += 1;
  }, frames.request, frames.cancel);

  animation.setPlaying(true);
  animation.setPlaying(true);
  assert.equal(frames.callbacks.size, 1);
  frames.runNext();
  assert.equal(draws, 1);
  assert.equal(frames.callbacks.size, 1);

  animation.setPlaying(false);
  assert.equal(frames.callbacks.size, 0);
  animation.setPlaying(false);
  animation.setPlaying(true);
  animation.setPlaying(true);
  assert.equal(frames.callbacks.size, 1);
  frames.runNext();
  assert.equal(draws, 2);
  animation.destroy();
});

test('页面隐藏停止调度，恢复可见继续，卸载后不再绘制', () => {
  const frames = fakeFrames();
  let draws = 0;
  const animation = createPlaybackAnimation(() => {
    draws += 1;
  }, frames.request, frames.cancel);
  animation.setPlaying(true);
  animation.setHidden(true);
  assert.equal(frames.callbacks.size, 0);

  animation.setHidden(false);
  assert.equal(frames.callbacks.size, 1);
  animation.destroy();
  animation.destroy();
  assert.equal(frames.callbacks.size, 0);
  assert.equal(draws, 0);
  animation.setPlaying(true);
  animation.setHidden(false);
  assert.equal(frames.callbacks.size, 0);
});
