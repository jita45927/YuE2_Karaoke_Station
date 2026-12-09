import assert from 'node:assert/strict';
import test from 'node:test';
import { drawPolyhedron } from './spectrumFancyStyles.ts';

function render(levels) {
  const points = [];
  const gradient = { addColorStop() {} };
  const context = new Proxy(
    {},
    {
      get(_target, prop) {
        if (prop === 'createRadialGradient' || prop === 'createLinearGradient') {
          return () => gradient;
        }
        return (...args) => {
          if (prop === 'moveTo' || prop === 'lineTo') {
            points.push([args[0], args[1]]);
          }
          if (prop === 'arc') {
            const [x, y, radius] = args;
            points.push([x - radius, y], [x + radius, y], [x, y - radius], [x, y + radius]);
          }
        };
      },
      set() {
        return true;
      },
    },
  );
  drawPolyhedron({
    context,
    width: 600,
    height: 300,
    ratio: 1,
    levels,
    palette: { accent: '#dfff5c', soft: '#b8cf65', rgb: '232, 255, 101' },
    time: 1000,
  });
  const xs = points.map(([x]) => x);
  const ys = points.map(([, y]) => y);
  return {
    points,
    width: Math.max(...xs) - Math.min(...xs),
    height: Math.max(...ys) - Math.min(...ys),
  };
}

test('多面体在音乐能量下明显撑开', () => {
  const silent = render(new Array(24).fill(0));
  const loud = render(new Array(24).fill(0.8));
  assert.ok(loud.width > silent.width * 1.5);
  assert.ok(loud.height > silent.height * 1.5);
});

test('不同频段驱动不同角，形状保持不规则', () => {
  const levels = Array.from({ length: 24 }, (_, index) => 0.9 - 0.8 * (index / 23));
  const shaped = render(levels);
  const distances = shaped.points.map(([x, y]) => Math.hypot(x - 300, y - 150));
  assert.ok(Math.max(...distances) > Math.min(...distances) * 1.15);
});
