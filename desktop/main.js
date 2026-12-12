const {
  app,
  BrowserWindow,
  Menu,
  ipcMain,
  session,
  shell,
} = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const smokeTest = process.argv.includes('--smoke-test');
app.disableHardwareAcceleration();
let mainWindow = null;
let backend = null;
let backendError = null;
let backendLogs = [];
let stopping = false;

function nikaHome() {
  return process.env.NIKA_HOME || path.join(os.homedir(), '.nika');
}

function runtimeAddress() {
  let port = Number(process.env.NIKA_DESKTOP_PORT || 8787);
  try {
    const lines = fs
      .readFileSync(path.join(nikaHome(), 'config.toml'), 'utf8')
      .split(/\r?\n/);
    let inRuntime = false;
    for (const line of lines) {
      const section = line.match(/^\s*\[([^\]]+)\]\s*$/);
      if (section) inRuntime = section[1] === 'runtime';
      if (inRuntime) {
        const match = line.match(/^\s*port\s*=\s*(\d+)\s*(?:#.*)?$/);
        if (match && !process.env.NIKA_DESKTOP_PORT) port = Number(match[1]);
      }
    }
  } catch {}
  return { host: '127.0.0.1', port };
}

const address = runtimeAddress();
const origin = `http://${address.host}:${address.port}`;

function isNikaUrl(url) {
  try {
    return new URL(url).origin === origin;
  } catch {
    return false;
  }
}

function healthCheck() {
  return new Promise((resolve) => {
    const request = http.get(
      {
        hostname: address.host,
        port: address.port,
        path: '/healthz',
        timeout: 1500,
      },
      (response) => {
        let body = '';
        response.setEncoding('utf8');
        response.on('data', (chunk) => {
          body += chunk;
        });
        response.on('end', () => {
          try {
            const status = JSON.parse(body);
            resolve(status.status === 'ok' && status.service === 'nika');
          } catch {
            resolve(false);
          }
        });
      },
    );
    request.on('timeout', () => request.destroy());
    request.on('error', () => resolve(false));
  });
}

function recordBackendOutput(chunk) {
  const lines = chunk.toString().split(/\r?\n/);
  backendLogs.push(...lines.filter(Boolean));
  backendLogs = backendLogs.slice(-80);
}

function launchBackend() {
  backendError = null;
  backendLogs = [];
  const repoDir = path.resolve(__dirname, '..');
  const executable = app.isPackaged
    ? path.join(process.resourcesPath, 'nika-runtime', 'nika-runtime.exe')
    : path.join(repoDir, '.venv', 'Scripts', 'nika.exe');
  const args = app.isPackaged ? [] : ['serve'];
  backend = spawn(executable, args, {
    cwd: app.isPackaged ? process.resourcesPath : repoDir,
    env: { ...process.env, PYTHONUNBUFFERED: '1' },
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  backend.stdout.on('data', recordBackendOutput);
  backend.stderr.on('data', recordBackendOutput);
  backend.on('error', (error) => {
    backendError = error;
  });
  backend.on('exit', (code) => {
    if (!stopping && code) {
      backendError = new Error(`Nika Runtime 已退出（代码 ${code}）`);
    }
  });
}

async function ensureBackend() {
  if (await healthCheck()) return;
  if (!backend) launchBackend();
  const deadline = Date.now() + 60000;
  while (Date.now() < deadline) {
    if (await healthCheck()) return;
    if (backendError) throw backendError;
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  throw new Error('等待 Nika Runtime 启动超时');
}

async function stopBackend() {
  if (!backend || backend.exitCode !== null) return;
  stopping = true;
  const child = backend;
  backend = null;
  if (process.platform === 'win32') {
    await new Promise((resolve) => {
      const killer = spawn('taskkill', ['/pid', String(child.pid), '/t', '/f'], {
        windowsHide: true,
      });
      killer.once('error', resolve);
      killer.once('exit', resolve);
    });
    return;
  }
  await new Promise((resolve) => {
    const timer = setTimeout(resolve, 2000);
    child.once('exit', () => {
      clearTimeout(timer);
      resolve();
    });
    child.kill('SIGTERM');
  });
}

function installMenu() {
  const template = [
    ...(process.platform === 'darwin' ? [{ role: 'appMenu' }] : []),
    {
      label: '文件',
      submenu: [
        {
          label: '在浏览器中打开',
          click: () => shell.openExternal(origin),
        },
        { type: 'separator' },
        { role: 'quit', label: '退出' },
      ],
    },
    {
      label: '视图',
      submenu: [
        { role: 'reload', label: '重新加载' },
        { role: 'resetZoom', label: '实际大小' },
        { role: 'zoomIn', label: '放大' },
        { role: 'zoomOut', label: '缩小' },
        { type: 'separator' },
        { role: 'togglefullscreen', label: '全屏' },
        { role: 'toggleDevTools', label: '开发者工具' },
      ],
    },
    {
      label: '窗口',
      submenu: [
        { role: 'minimize', label: '最小化' },
        { role: 'close', label: '关闭' },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function runSmokeTest() {
  let details = null;
  for (let attempt = 0; attempt < 50; attempt += 1) {
    details = await mainWindow.webContents.executeJavaScript(`({
      title: document.title,
      body: document.body.innerText.slice(0, 1200),
      hasLogin: Boolean(document.querySelector('#loginView')),
      hasComposer: Boolean(document.querySelector('textarea')),
      resourceCount: performance.getEntriesByType('resource').length
    })`);
    if (details.body.trim()) break;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  if (
    details.title !== 'Nika — Agent Studio' ||
    details.resourceCount < 1 ||
    !details.body.trim()
  ) {
    throw new Error(`桌面页面验证失败：${JSON.stringify(details)}`);
  }
  const output = process.env.NIKA_DESKTOP_SMOKE;
  if (output) {
    fs.mkdirSync(path.dirname(output), { recursive: true });
    const image = await mainWindow.webContents.capturePage();
    fs.writeFileSync(output, image.toPNG());
  }
  console.log(JSON.stringify({ status: 'ok', ...details }));
  app.quit();
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1024,
    minHeight: 680,
    show: false,
    center: true,
    title: 'Nika',
    backgroundColor: '#12100d',
    icon: path.join(__dirname, 'assets', 'icon.png'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  mainWindow.once('ready-to-show', () => mainWindow.show());
  mainWindow.on('closed', () => {
    mainWindow = null;
  });
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://') || url.startsWith('http://')) {
      void shell.openExternal(url);
    }
    return { action: 'deny' };
  });
  const loadingUrl = pathToFileURL(path.join(__dirname, 'loading.html')).href;
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (isNikaUrl(url) || url === loadingUrl) return;
    event.preventDefault();
    if (url.startsWith('https://') || url.startsWith('http://')) {
      void shell.openExternal(url);
    }
  });
  mainWindow.webContents.on('did-finish-load', () => {
    if (
      smokeTest &&
      mainWindow &&
      isNikaUrl(mainWindow.webContents.getURL())
    ) {
      void runSmokeTest().catch((error) => {
        console.error(error);
        process.exitCode = 1;
        app.quit();
      });
    }
  });
  mainWindow.loadFile(path.join(__dirname, 'loading.html'));
}

async function start() {
  createWindow();
  try {
    await ensureBackend();
    if (mainWindow) await mainWindow.loadURL(origin);
  } catch (error) {
    if (!mainWindow) return;
    const details = [error.message, ...backendLogs.slice(-12)].join('\n');
    await mainWindow.loadFile(path.join(__dirname, 'loading.html'), {
      query: {
        error: 'Nika 暂时无法启动，请重试。',
        details,
      },
    });
  }
}

const hasLock = app.requestSingleInstanceLock();
if (!hasLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
  });
  app.whenReady().then(() => {
    installMenu();
    session.defaultSession.setPermissionRequestHandler(
      (_webContents, permission, callback) => {
        callback(
          ['notifications', 'clipboard-sanitized-write', 'fullscreen'].includes(
            permission,
          ),
        );
      },
    );
    void start();
  });
  app.on('activate', () => {
    if (!mainWindow) void start();
  });
  app.on('window-all-closed', () => app.quit());
  app.on('before-quit', (event) => {
    event.preventDefault();
    if (stopping) return;
    stopping = true;
    void stopBackend().finally(() => app.exit(process.exitCode || 0));
  });
  ipcMain.handle('nika-desktop:restart', () => {
    app.relaunch();
    app.quit();
  });
}
