const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktopLyrics', Object.freeze({
  getSnapshot: () => ipcRenderer.invoke('desktop-lyrics:get-renderer-snapshot'),
  startDrag: () => ipcRenderer.invoke('desktop-lyrics:drag-start'),
  endDrag: () => ipcRenderer.invoke('desktop-lyrics:drag-end'),
  setPassthrough: (ignore) => ipcRenderer.invoke('desktop-lyrics:set-passthrough', ignore),
  requestTogglePlayback: () => ipcRenderer.invoke('desktop-lyrics:toggle-playback'),
  onUpdate: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, snapshot) => callback(snapshot);
    ipcRenderer.on('desktop-lyrics:renderer-update', listener);
    return () => ipcRenderer.removeListener('desktop-lyrics:renderer-update', listener);
  },
  onBoundsGuide: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, visible) => callback(visible === true);
    ipcRenderer.on('desktop-lyrics:bounds-guide', listener);
    return () => ipcRenderer.removeListener('desktop-lyrics:bounds-guide', listener);
  },
}));
