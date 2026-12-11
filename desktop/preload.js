const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('nikaDesktop', {
  restart: () => ipcRenderer.invoke('nika-desktop:restart'),
});
