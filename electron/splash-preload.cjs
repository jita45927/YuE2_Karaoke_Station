const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('splash', Object.freeze({
  getData: () => ipcRenderer.invoke('splash:get-data'),
  waitReady: () => ipcRenderer.invoke('splash:wait-ready'),
  done: () => ipcRenderer.send('splash-done'),
}));
