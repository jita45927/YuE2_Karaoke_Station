const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { resolveUserDataPath } = require('../runtimePaths.cjs');

test('打包模式且有便携目录时数据目录随 exe 所在目录', () => {
  const portableDir = path.join('D:', '便携版', 'YuE2KaraokeStation');
  assert.equal(
    resolveUserDataPath({
      isPackaged: true,
      portableDir,
      fallbackPath: path.join('C:', 'Users', 'tester', 'AppData', 'Roaming', 'YuE2'),
    }),
    path.join(portableDir, 'YuE2KaraokeData'),
  );
});

test('未打包（开发态）始终使用默认 userData 路径', () => {
  const fallbackPath = path.join('C:', 'Users', 'tester', 'AppData', 'Roaming', 'YuE2');
  assert.equal(
    resolveUserDataPath({
      isPackaged: false,
      portableDir: path.join('D:', '便携版', 'YuE2KaraokeStation'),
      fallbackPath,
    }),
    fallbackPath,
  );
});

test('打包但无便携目录（安装版）回退默认 userData 路径', () => {
  const fallbackPath = path.join('C:', 'Users', 'tester', 'AppData', 'Roaming', 'YuE2');
  assert.equal(
    resolveUserDataPath({ isPackaged: true, portableDir: '', fallbackPath }),
    fallbackPath,
  );
  assert.equal(
    resolveUserDataPath({ isPackaged: true, portableDir: undefined, fallbackPath }),
    fallbackPath,
  );
});
