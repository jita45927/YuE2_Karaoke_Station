const { contextBridge, ipcRenderer } = require('electron');

const desktopLyrics = Object.freeze({
  getSnapshot: () => ipcRenderer.invoke('desktop-lyrics:get-snapshot'),
  show: () => ipcRenderer.invoke('desktop-lyrics:show'),
  hide: () => ipcRenderer.invoke('desktop-lyrics:hide'),
  setLocked: (locked) => ipcRenderer.invoke('desktop-lyrics:set-locked', locked),
  updateAppearance: (patch) => ipcRenderer.invoke('desktop-lyrics:update-appearance', patch),
  syncState: (state) => ipcRenderer.invoke('desktop-lyrics:sync-state', state),
  setBoundsGuide: (visible) => ipcRenderer.invoke('desktop-lyrics:set-bounds-guide', visible),
  onSettingsChanged: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, snapshot) => callback(snapshot);
    ipcRenderer.on('desktop-lyrics:settings-changed', listener);
    return () => ipcRenderer.removeListener('desktop-lyrics:settings-changed', listener);
  },
  onTogglePlayback: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = () => callback();
    ipcRenderer.on('desktop-lyrics:toggle-playback-request', listener);
    return () => ipcRenderer.removeListener('desktop-lyrics:toggle-playback-request', listener);
  },
});

const updates = Object.freeze({
  getState: () => ipcRenderer.invoke('update:get-state'),
  check: () => ipcRenderer.invoke('update:check'),
  download: () => ipcRenderer.invoke('update:download'),
  install: () => ipcRenderer.invoke('update:install'),
  onStatus: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('update:status', listener);
    return () => ipcRenderer.removeListener('update:status', listener);
  },
});

contextBridge.exposeInMainWorld('karaoke', Object.freeze({
  getRuntimeInfo: () => ipcRenderer.invoke('app:get-runtime-info'),
  onBackendStatus: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, status) => callback(status);
    ipcRenderer.on('backend:status', listener);
    return () => ipcRenderer.removeListener('backend:status', listener);
  },
  desktopLyrics,
  update: updates,
}));
