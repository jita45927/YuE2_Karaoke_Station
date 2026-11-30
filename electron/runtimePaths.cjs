const path = require('node:path');

// 便携版由 electron-builder portable 目标启动时会注入 PORTABLE_EXECUTABLE_DIR，
// 数据目录跟随 exe 所在目录，复制或移动便携包时用户数据一起迁移。
const PORTABLE_DATA_DIR_NAME = 'YuE2KaraokeData';

/**
 * 解析用户数据目录：打包且存在便携目录时使用便携目录下的固定子目录，
 * 否则沿用 Electron 默认的 userData 路径（开发态或安装版）。
 */
function resolveUserDataPath({ isPackaged, portableDir, fallbackPath } = {}) {
  if (isPackaged && portableDir) {
    return path.join(portableDir, PORTABLE_DATA_DIR_NAME);
  }
  return fallbackPath;
}

module.exports = { PORTABLE_DATA_DIR_NAME, resolveUserDataPath };
