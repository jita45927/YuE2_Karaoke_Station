const fs = require('node:fs');
const path = require('node:path');
const {
  normalizeSettings,
  validateAppearancePatch,
} = require('./desktopLyricsSettings.cjs');

class DesktopLyricsStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.saveTimer = null;
    this.settings = this.load();
  }

  load() {
    try {
      return normalizeSettings(JSON.parse(fs.readFileSync(this.filePath, 'utf8')));
    } catch {
      return normalizeSettings(null);
    }
  }

  snapshot() {
    return JSON.parse(JSON.stringify(this.settings));
  }

  save() {
    // 已有同步写盘计划时直接取消，避免重复落盘
    if (this.saveTimer) {
      clearTimeout(this.saveTimer);
      this.saveTimer = null;
    }
    const directory = path.dirname(this.filePath);
    const temporaryPath = `${this.filePath}.${process.pid}.tmp`;
    try {
      fs.mkdirSync(directory, { recursive: true });
      fs.writeFileSync(temporaryPath, `${JSON.stringify(this.settings, null, 2)}\n`, 'utf8');
      fs.renameSync(temporaryPath, this.filePath);
      this.lastSaveError = null;
      return true;
    } catch (error) {
      // 磁盘满、文件被占用等写盘失败时保留内存状态，不向拖窗等事件回调抛错。
      this.lastSaveError = error;
      console.error('[desktop-lyrics] 设置写入失败，已降级为内存状态:', error.message);
      return false;
    } finally {
      try {
        if (fs.existsSync(temporaryPath)) fs.rmSync(temporaryPath, { force: true });
      } catch {
        // 临时文件清理失败不影响内存状态
      }
    }
  }

  // 拖窗和外观调整是高频事件，合并成 200ms 尾随写盘，退出前由 flush() 强制落盘
  scheduleSave() {
    if (this.saveTimer) clearTimeout(this.saveTimer);
    this.saveTimer = setTimeout(() => {
      this.saveTimer = null;
      this.save();
    }, 200);
    if (typeof this.saveTimer.unref === 'function') this.saveTimer.unref();
  }

  flush() {
    if (this.saveTimer) {
      clearTimeout(this.saveTimer);
      this.saveTimer = null;
    }
    return this.save();
  }

  updateAppearance(patch) {
    const validated = validateAppearancePatch(patch);
    this.settings.appearance = { ...this.settings.appearance, ...validated };
    this.scheduleSave();
    return { ...this.settings.appearance };
  }

  setLocked(locked) {
    if (typeof locked !== 'boolean') throw new TypeError('locked 必须是布尔值');
    this.settings.locked = locked;
    // 锁定是低频关键状态，立即落盘保证重启后恢复一致
    this.save();
    return locked;
  }

  setPosition(x, y) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new TypeError('窗口坐标必须是有限数字');
    this.settings.position = { x: Math.round(x), y: Math.round(y) };
    this.scheduleSave();
  }
}

module.exports = { DesktopLyricsStore };
