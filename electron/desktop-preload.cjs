const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktopLyrics', Object.freeze({
  getSnapshot: () => ipcRenderer.invoke('desktop-lyrics:get-renderer-snapshot'),
  onUpdate: (callback) => {
    if (typeof callback !== 'function') throw new TypeError('callback 必须是函数');
    const listener = (_event, snapshot) => callback(snapshot);
    ipcRenderer.on('desktop-lyrics:renderer-update', listener);
    return () => ipcRenderer.removeListener('desktop-lyrics:renderer-update', listener);
  },
}));
