import { CodeViewerController } from './code_viewer.js';
import { renderMarkdown } from './markdown.js';
import {
  buildHeadingToc,
  extractMathSegments,
  hydrateMath,
  hydrateMermaidBlocks,
  renderMermaidDiagram,
  resolveHeadingAnchor,
} from './md_courseware.js';
import {
  MAX_PREVIEW_ERRORS,
  buildPreviewBridgeCsp,
  buildPreviewBridgeHead,
  formatElementPickDraft,
  formatPreviewErrorsDraft,
  newPreviewChannel,
  parsePreviewBridgeMessage,
} from './preview_feedback.js';
import {
  extOf,
  isImagePath,
  isPreviewablePath,
  kindForPath,
} from './file_kinds.js';

export { isImagePath, isPreviewablePath, kindForPath };

const BASE_CSP =
  "default-src 'none'; connect-src 'none'; frame-src 'none'; " +
  "child-src 'none'; worker-src 'none'; object-src 'none'; " +
  "base-uri 'none'; form-action 'none'; img-src data: blob:; " +
  "media-src data: blob:; font-src data:; style-src 'unsafe-inline'";
const SCRIPT_CSP = BASE_CSP + "; script-src 'unsafe-inline'";
// about:srcdoc inherits the outer CSP; inner sandbox/meta still gate scripts.
const POPOUT_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; connect-src 'none'; " +
  "img-src data: blob:; style-src 'unsafe-inline'; " +
  "frame-src 'self' blob:; base-uri 'none'; form-action 'none'";
const HTTP_EQUIV_META_RE = /<meta\b[^>]*\bhttp-equiv\s*=[^>]*>/gi;
const DOCTYPE_RE = /^\s*<!doctype\s+html[^>]*>/i;
const DATA_IMAGE_RE = /^data:image\/(?:png|jpe?g|gif|webp|svg\+xml);/i;
const SCHEME_RE = /^([a-z][a-z0-9+.-]*):/i;

const SNAPSHOT_LIMITS = Object.freeze({
  maxVersions: 10,
  maxArtifactBytes: 8 * 1024 * 1024,
  maxArtifacts: 8,
  maxTotalBytes: 8 * 1024 * 1024,
  maxEntryBytes: 2 * 1024 * 1024,
});

const ERROR_TEXT = Object.freeze({
  file_not_found: '文件不存在或已被移动。',
  file_too_large: '文件超过 10 MiB 预览上限，请用系统工具查看。',
  unsupported_media_type: '该格式不支持预览，或文件内容与扩展名不符。',
  path_denied: '该路径属于受保护位置，已拒绝读取。',
  symlink_denied: '符号链接不可预览。',
  hardlink_denied: '硬链接文件不可预览。',
  not_regular_file: '仅支持预览普通文件。',
  invalid_path: '路径不合法。',
  unauthorized: '登录已失效，请重新登录。',
});

function kindForLang(lang, name) {
  const norm = String(lang || '').trim().toLowerCase();
  if (norm === 'html' || norm === 'htm' || norm === 'xml') {
    const byName = kindForPath(name);
    return byName === 'snippet' ? 'html' : byName;
  }
  if (norm === 'md' || norm === 'markdown') {
    return 'markdown';
  }
  if (norm === 'svg') {
    return 'svg';
  }
  if (norm === 'mermaid' || norm === 'mmd') {
    return 'mermaid';
  }
  return kindForPath(name);
}

function escapeAttr(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function escapeText(value) {
  return escapeAttr(value);
}

function cspMetaTags(csp) {
  return (
    '<meta http-equiv="Content-Security-Policy" content="' +
    escapeAttr(csp) +
    '"><meta name="referrer" content="no-referrer">' +
    '<meta charset="utf-8">'
  );
}

export function buildSandboxedHtml(raw, { allowScripts = false, bridge = null } = {}) {
  const source = String(raw ?? '');
  const bridgeHead = bridge?.channel ? buildPreviewBridgeHead(bridge) : '';
  let csp = allowScripts ? SCRIPT_CSP : BASE_CSP;
  if (!allowScripts && bridgeHead) {
    // Document scripts stay blocked (no unsafe-inline); only the hash-pinned
    // Nika bridge may run while the user explicitly activates element picking.
    csp = buildPreviewBridgeCsp(BASE_CSP);
  }
  if (typeof DOMParser === 'function') {
    const parsed = new DOMParser().parseFromString(source, 'text/html');
    const metas = Array.from(parsed.querySelectorAll('meta'));
    for (const meta of metas) {
      if (meta.hasAttribute('http-equiv') || meta.getAttribute('http-equiv') !== null) {
        meta.remove();
      }
    }
    const head = parsed.head || parsed.documentElement;
    const tpl = parsed.createElement('template');
    tpl.innerHTML = cspMetaTags(csp) + bridgeHead;
    head.insertBefore(tpl.content, head.firstChild);
    return '<!doctype html>' + parsed.documentElement.outerHTML;
  }
  const stripped = source.replace(HTTP_EQUIV_META_RE, '').replace(DOCTYPE_RE, '');
  return '<!doctype html>' + cspMetaTags(csp) + bridgeHead + stripped;
}

export function buildPopoutShellHtml({
  srcdoc,
  allowScripts = false,
  title = 'Nika Preview',
} = {}) {
  const sandbox = allowScripts ? 'allow-scripts' : '';
  const outerCsp = allowScripts
    ? POPOUT_CSP
    : POPOUT_CSP.replace("script-src 'unsafe-inline'; ", '');
  return (
    '<!doctype html><html><head>' +
    '<meta http-equiv="Content-Security-Policy" content="' +
    escapeAttr(outerCsp) +
    '"><meta name="referrer" content="no-referrer">' +
    '<meta charset="utf-8"><title>' +
    escapeText(title || 'Nika Preview') +
    '</title><style>html,body{margin:0;height:100%;background:#12100d}' +
    'iframe{display:block;border:0;width:100%;height:100%;background:#fff}' +
    '</style></head><body><iframe sandbox="' +
    sandbox +
    '" referrerpolicy="no-referrer" srcdoc="' +
    escapeAttr(srcdoc) +
    '"></iframe></body></html>'
  );
}

export function sanitizeDownloadName(raw, fallback = 'artifact.txt') {
  const tail = String(raw || '').split(/[\\/]/).pop() || '';
  const cleaned = tail
    .replace(/[\u0000-\u001f\u007f"'<>\\/:|?*]/g, '_')
    .replace(/\.{2,}/g, '_')
    .replace(/^\.+/, '')
    .trim();
  const chars = [...(cleaned || fallback)];
  return chars.slice(0, 120).join('') || fallback;
}

function utf8ToBase64(text) {
  const bytes = new TextEncoder().encode(String(text ?? ''));
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    if (typeof FileReader === 'function') {
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || '');
        const idx = res.indexOf(',');
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = () => reject(reader.error || new Error('read_failed'));
      reader.readAsDataURL(blob);
      return;
    }
    blob.arrayBuffer().then((buf) => {
      const bytes = new Uint8Array(buf);
      let bin = '';
      for (let i = 0; i < bytes.length; i += 0x8000) {
        bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      }
      resolve(btoa(bin));
    }, reject);
  });
}

function byteLength(text) {
  return new TextEncoder().encode(text).length;
}

function formatClock(ts) {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

export class SnapshotBuffer {
  constructor(limits = SNAPSHOT_LIMITS) {
    this.limits = limits;
    this.entries = new Map();
    this.totalBytes = 0;
    this._seq = 0;
  }

  clear() {
    this.entries.clear();
    this.totalBytes = 0;
  }

  touch(key) {
    const entry = this.entries.get(key);
    if (!entry) {
      return null;
    }
    this.entries.delete(key);
    this.entries.set(key, entry);
    return entry;
  }

  list(key) {
    return this.touch(key)?.versions || [];
  }

  get(key, id = 'latest') {
    const entry = this.touch(key);
    if (!entry) {
      return null;
    }
    if (!id || id === 'latest') {
      return entry.versions[entry.versions.length - 1] || null;
    }
    return entry.versions.find((v) => v.id === id) || null;
  }

  push(key, text, { etag = '', at = Date.now() } = {}) {
    const value = String(text ?? '');
    const bytes = byteLength(value);
    if (bytes > this.limits.maxEntryBytes) {
      return null;
    }
    let entry = this.touch(key);
    if (!entry) {
      entry = { versions: [], bytes: 0 };
      this.entries.set(key, entry);
    }
    const latest = entry.versions[entry.versions.length - 1];
    if (
      latest &&
      (latest.text === value || (etag && latest.etag === etag))
    ) {
      if (etag) {
        latest.etag = etag;
      }
      return latest;
    }
    this._seq += 1;
    const snap = {
      id: 'v' + String(at) + '-' + String(this._seq),
      at,
      text: value,
      bytes,
      etag,
    };
    entry.versions.push(snap);
    entry.bytes += bytes;
    this.totalBytes += bytes;
    this._evict(key);
    return snap;
  }

  _dropOldestVersion(entry) {
    const old = entry.versions.shift();
    if (old) {
      entry.bytes -= old.bytes;
      this.totalBytes -= old.bytes;
    }
  }

  _evict(currentKey) {
    for (const entry of this.entries.values()) {
      while (
        entry.versions.length > 1 &&
        (entry.versions.length > this.limits.maxVersions ||
          entry.bytes > this.limits.maxArtifactBytes)
      ) {
        this._dropOldestVersion(entry);
      }
    }
    while (
      this.entries.size > this.limits.maxArtifacts ||
      this.totalBytes > this.limits.maxTotalBytes
    ) {
      let victimKey = null;
      for (const k of this.entries.keys()) {
        if (k !== currentKey) {
          victimKey = k;
          break;
        }
      }
      if (victimKey === null) {
        const only = this.entries.get(currentKey);
        if (!only || only.versions.length <= 1) {
          break;
        }
        this._dropOldestVersion(only);
        continue;
      }
      const victim = this.entries.get(victimKey);
      this.totalBytes -= victim.bytes;
      this.entries.delete(victimKey);
    }
  }
}

function el(doc, tag, cls, text) {
  const node = doc.createElement(tag);
  if (cls) {
    node.className = cls;
  }
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

function actionBtn(doc, label, attr, title = '') {
  const btn = el(doc, 'button', 'btn subtle sm ap-btn', label);
  btn.type = 'button';
  btn.setAttribute(attr, '');
  if (title) {
    btn.title = title;
  }
  return btn;
}

export class ArtifactPreviewController {
  constructor(
    doc,
    root,
    {
      api,
      drawer,
      onQuote,
      onSendToAgent,
      onOpenFile,
      onOpenPreviewPath,
      onNotify,
      fetchImpl,
    } = {},
  ) {
    this.doc = doc;
    this.root = root;
    this.placeholder = doc.getElementById?.('wsPreviewPlaceholder') || null;
    this.api = api;
    this.drawer = drawer;
    this.onSendToAgent = onSendToAgent;
    this.onOpenFile = onOpenFile;
    this.onOpenPreviewPath = onOpenPreviewPath;
    this.onNotify = onNotify;
    this.fetchImpl =
      fetchImpl || ((...args) => globalThis.fetch(...args));
    this.state = null;
    this.snapshots = new SnapshotBuffer();
    this._gen = 0;
    this._suspended = false;
    this._shellBuilt = false;
    this._frame = null;
    this._channel = '';
    this._frameGen = 0;
    this._bridgeBound = false;
    this._bridgeReady = false;
    this._pickerAck = false;
    this._pickNote = '';
    this._imgEl = null;
    this._imgBlobUrl = '';
    this._blobUrls = new Set();
    this._blobTimers = new Map();
    this._popouts = new Map();
    this._assetRev = 0;
    this._versionSig = '';
    this.sourceViewer = new CodeViewerController(doc, null, {
      api: null,
      onQuote,
      onSendToAgent,
    });
  }

  get kind() {
    if (!this.state) {
      return 'empty';
    }
    return this.state.error ? 'error' : this.state.kind;
  }

  get ownerThread() {
    return this.state?.ownerThread || '';
  }

  _isCurrent(gen, tk) {
    return (
      gen === this._gen &&
      Boolean(this.state) &&
      this.state.ownerThread === tk &&
      (this.api?.threadKey || '') === tk
    );
  }

  _ensureShell() {
    if (this._shellBuilt || !this.root) {
      return;
    }
    this._shellBuilt = true;
    const doc = this.doc;
    const bar = el(doc, 'div', 'ap-toolbar');
    const topRow = el(doc, 'div', 'ap-row');
    this.pathEl = el(doc, 'div', 'ap-path');
    this.versionSel = el(doc, 'select', 'ap-select ap-version');
    this.versionSel.setAttribute('aria-label', '产物版本');
    this.maxBtn = actionBtn(
      doc, '全屏', 'data-ap-max', '全屏预览 (Esc 退出)',
    );
    this.maxBtn.setAttribute('aria-pressed', 'false');
    topRow.append(this.pathEl, this.versionSel, this.maxBtn);

    const ctlRow = el(doc, 'div', 'ap-row ap-controls');
    this.modeSeg = el(doc, 'div', 'ap-seg');
    this.renderBtn = actionBtn(doc, '渲染', 'data-ap-render');
    this.sourceBtn = actionBtn(doc, '源码', 'data-ap-source');
    this.modeSeg.append(this.renderBtn, this.sourceBtn);
    this.tocBtn = actionBtn(doc, '目录', 'data-ap-toc', '章节目录 (H1–H4)');
    this.tocBtn.classList.add('hidden');
    this._tocCount = 0;

    this.scriptsLabel = el(doc, 'label', 'ap-scripts');
    this.scriptsInput = doc.createElement('input');
    this.scriptsInput.type = 'checkbox';
    this.scriptsInput.setAttribute('data-ap-scripts', '');
    this.scriptsLabel.append(
      this.scriptsInput,
      el(doc, 'span', '', '允许脚本'),
    );
    this.scriptsLabel.title =
      '在隔离沙箱中运行内联脚本（无法访问网络、Cookie 或父页面）';

    this.zoomBox = el(doc, 'div', 'ap-seg ap-zoom');
    this.fitBtn = actionBtn(doc, '适应', 'data-ap-fit', '适应窗口 / 100%');
    this.zoomOutBtn = actionBtn(doc, '−', 'data-ap-zoom-out', '缩小');
    this.zoomLabel = el(doc, 'span', 'ap-zoom-label', '100%');
    this.zoomInBtn = actionBtn(doc, '+', 'data-ap-zoom-in', '放大');
    this.zoomBox.append(
      this.fitBtn, this.zoomOutBtn, this.zoomLabel, this.zoomInBtn,
    );

    this.pickBtn = actionBtn(
      doc,
      '点选',
      'data-ap-pick',
      '点选页面元素，将标签、可见文字与来源路径带入草稿（不自动发送）',
    );
    this.pickBtn.setAttribute('aria-pressed', 'false');
    this.pickBtn.classList.add('hidden');

    this.refreshBtn = actionBtn(doc, '刷新', 'data-ap-refresh', '从磁盘重新读取');
    this.copyBtn = actionBtn(doc, '复制', 'data-ap-copy', '复制内容');
    this.downloadBtn = actionBtn(doc, '下载', 'data-ap-download', '下载文件');
    this.popoutBtn = actionBtn(doc, '新窗口', 'data-ap-popout', '在隔离新窗口打开');
    this.openFileBtn = actionBtn(doc, '代码', 'data-ap-open-file', '在文件阅读器中查看');
    ctlRow.append(
      this.modeSeg,
      this.tocBtn,
      this.scriptsLabel,
      this.pickBtn,
      this.zoomBox,
      this.refreshBtn,
      this.copyBtn,
      this.downloadBtn,
      this.popoutBtn,
      this.openFileBtn,
    );
    bar.append(topRow, ctlRow);

    this.banner = el(doc, 'div', 'ap-banner hidden');
    this.bannerText = el(doc, 'span', 'ap-banner-text');
    this.latestBtn = actionBtn(doc, '回到最新', 'data-ap-latest');
    this.banner.append(this.bannerText, this.latestBtn);

    this.feedbackBar = el(doc, 'div', 'ap-feedback hidden');
    this.feedbackText = el(doc, 'span', 'ap-feedback-text');
    this.feedbackActions = el(doc, 'div', 'ap-feedback-actions');
    this.feedbackBar.append(this.feedbackText, this.feedbackActions);

    this.stage = el(doc, 'div', 'ap-stage');
    this.sourceBox = el(doc, 'div', 'ws-code-viewer ap-source hidden');
    this.sourceViewer.root = this.sourceBox;
    this.sourceViewer._bindEvents();
    this.root.replaceChildren(
      bar,
      this.banner,
      this.feedbackBar,
      this.stage,
      this.sourceBox,
    );
    this._bind();
  }

  setMaximized(on) {
    if (!this.maxBtn) {
      return;
    }
    this.maxBtn.textContent = on ? '退出全屏' : '全屏';
    this.maxBtn.title = on ? '退出全屏 (Esc)' : '全屏预览 (Esc 退出)';
    this.maxBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  focusMaxButton() {
    this.maxBtn?.focus?.();
  }

  _syncVisibility() {
    const has = Boolean(this.state);
    this.placeholder?.classList?.toggle('hidden', has);
    this.root?.classList?.toggle('hidden', !has);
  }

  _unmountFrame() {
    this._channel = '';
    if (this._frame) {
      this._frame.removeAttribute?.('srcdoc');
      this._frame.remove?.();
      this._frame = null;
    }
  }

  _releaseImgBlob() {
    if (this._imgBlobUrl) {
      this._revokeBlob(this._imgBlobUrl);
      this._imgBlobUrl = '';
    }
  }

  suspend() {
    // Keep the iframe/DOM mounted while hidden so page state and scroll
    // offsets survive tab switches and drawer collapse.
    this._suspended = true;
  }

  resume() {
    const wasSuspended = this._suspended;
    this._suspended = false;
    this._syncVisibility();
    if (wasSuspended && this.state && this._staleWhileSuspended) {
      this._staleWhileSuspended = false;
      void this.refreshActive({ force: false });
    }
  }

  _closeAllPopouts() {
    for (const [url, handle] of this._popouts) {
      try {
        handle?.close?.();
      } catch {
        // Ignore cross-origin window close errors.
      }
      this._revokeBlob(url);
    }
    this._popouts.clear();
  }

  _prunePopouts() {
    for (const [url, handle] of this._popouts) {
      if (handle?.closed) {
        this._popouts.delete(url);
        this._revokeBlob(url);
      }
    }
    while (this._popouts.size >= 3) {
      const oldest = this._popouts.entries().next().value;
      if (!oldest) {
        break;
      }
      const [url, handle] = oldest;
      this._popouts.delete(url);
      try {
        handle?.close?.();
      } catch {
        // Ignore close errors on replaced windows.
      }
      this._revokeBlob(url);
    }
  }

  clear() {
    this._gen += 1;
    this.state = null;
    this._staleWhileSuspended = false;
    this.snapshots.clear();
    this._versionSig = '';
    this._closeAllPopouts();
    this._unmountFrame();
    this._releaseImgBlob();
    this._imgEl = null;
    this._revokeAllBlobs();
    this._pickNote = '';
    this._pendingAnchor = '';
    this.sourceViewer.clear();
    if (this._shellBuilt) {
      this._shellBuilt = false;
      this.root?.replaceChildren();
    }
    this._syncVisibility();
  }

  openPath(path, { anchor = '', target } = {}) {
    const clean = String(path || '').trim();
    if (!clean) {
      return Promise.resolve();
    }
    this._pendingAnchor = String(anchor || '');
    this._ensureShell();
    const gen = ++this._gen;
    const tk = this.api?.threadKey || '';
    const kind = kindForPath(clean);
    const effTarget =
      target !== undefined ? String(target || '') : String(this.api?.browseTarget || '');
    this._releaseImgBlob();
    this.state = {
      kind,
      path: clean,
      target: effTarget,
      name: clean.split('/').pop() || clean,
      isFile: true,
      ownerThread: tk,
      text: '',
      etag: '',
      url: '',
      mime: '',
      view: 'rendered',
      allowScripts: false,
      tocOpen: false,
      snapshotId: 'latest',
      zoom: 100,
      fit: true,
      unsafeSvg: false,
      error: '',
      picker: false,
      errors: [],
      errorsDismissed: false,
    };
    this._pickNote = '';
    this._syncVisibility();
    if (kind === 'image') {
      this._renderAll();
      return this._refreshImage(gen, tk);
    }
    this._renderToolbar();
    this._showStatus('正在加载 ' + clean + '…');
    return this._loadText(gen, tk, { initial: true });
  }

  async _loadText(gen, tk, { initial = false, force = false, fromWrite = false } = {}) {
    const st = this.state;
    if (!st || typeof this.api?.fetchRaw !== 'function') {
      return;
    }
    let res;
    try {
      res = await this.api.fetchRaw(st.path, {
        ifNoneMatch: !initial && !force ? st.etag : '',
        target: st.target || '',
      });
    } catch {
      if (this._isCurrent(gen, tk)) {
        this._showError('读取文件失败，请检查网络连接后重试。');
      }
      return;
    }
    if (!this._isCurrent(gen, tk)) {
      return;
    }
    if (res?.notModified) {
      this._renderToolbar();
      if (fromWrite && st.kind === 'markdown' && st.view !== 'source') {
        this._renderStage();
      }
      return;
    }
    if (!res?.ok) {
      const code = res?.error || String(res?.status || 'error');
      this._showError(ERROR_TEXT[code] || '无法读取该文件（' + code + '）。');
      return;
    }
    const nextText = String(res.text ?? '');
    const changed = nextText !== st.text || Boolean(st.error);
    if (changed) {
      st.errors = [];
      st.errorsDismissed = false;
      this._pickNote = '';
    }
    this.snapshots.push(st.path, nextText, { etag: res.etag || '' });
    if (st.snapshotId !== 'latest' && !this.snapshots.get(st.path, st.snapshotId)) {
      st.snapshotId = 'latest';
      st.text = nextText;
    }
    st.text = nextText;
    st.etag = res.etag || st.etag;
    st.error = '';
    st.unsafeSvg = st.kind === 'svg' && hasXmlEntity(nextText);
    this._renderToolbar();
    if (changed || initial || force) {
      this._renderStage();
    }
  }

  refreshActive({ force = false, fromWrite = false } = {}) {
    const st = this.state;
    if (!st || !st.isFile) {
      return Promise.resolve();
    }
    if (this._suspended) {
      this._staleWhileSuspended = true;
      return Promise.resolve();
    }
    if (!force && st.snapshotId !== 'latest') {
      return Promise.resolve();
    }
    if (st.snapshotId !== 'latest') {
      st.snapshotId = 'latest';
    }
    if (fromWrite && st.kind === 'markdown') {
      this._assetRev += 1;
    }
    const gen = ++this._gen;
    const tk = this.api?.threadKey || '';
    if (st.kind === 'image') {
      return this._refreshImage(gen, tk);
    }
    return this._loadText(gen, tk, { force, fromWrite });
  }

  async _refreshImage(gen, tk) {
    const st = this.state;
    if (!st || typeof this.api?.fetchRaw !== 'function') {
      return;
    }
    let res;
    try {
      res = await this.api.fetchRaw(st.path, {
        as: 'blob',
        ifNoneMatch: st.etag,
        target: st.target || '',
      });
    } catch {
      return;
    }
    if (!this._isCurrent(gen, tk) || !res?.ok || res.notModified || !res.blob) {
      return;
    }
    st.etag = res.etag || st.etag;
    const url = this._createBlob(res.blob, 0);
    this._releaseImgBlob();
    this._imgBlobUrl = url;
    if (this._imgEl && st.snapshotId === 'latest') {
      this._imgEl.src = url;
    }
  }

  openSnippet({ name = 'snippet.txt', lang = '', text = '' } = {}) {
    this._ensureShell();
    this._gen += 1;
    this._releaseImgBlob();
    const kind = kindForLang(lang, name);
    const value = String(text ?? '');
    this.state = {
      kind,
      path: '',
      name: sanitizeDownloadName(name, 'snippet.txt'),
      isFile: false,
      ownerThread: this.api?.threadKey || '',
      text: value,
      etag: '',
      url: '',
      mime: '',
      view: kind === 'mermaid' || kind === 'snippet' ? 'source' : 'rendered',
      allowScripts: false,
      snapshotId: 'latest',
      zoom: 100,
      fit: true,
      unsafeSvg: kind === 'svg' && hasXmlEntity(value),
      error: '',
      picker: false,
      errors: [],
      errorsDismissed: false,
    };
    this._pickNote = '';
    this._syncVisibility();
    this._renderAll();
  }

  openAttachment({ url = '', name = 'image.png', mime = 'image/png' } = {}) {
    if (!url) {
      return;
    }
    this._ensureShell();
    this._gen += 1;
    this._releaseImgBlob();
    this.state = {
      kind: 'image',
      path: '',
      name: sanitizeDownloadName(name, 'image.png'),
      isFile: false,
      ownerThread: this.api?.threadKey || '',
      text: '',
      etag: '',
      url: String(url),
      mime: String(mime || 'image/png'),
      view: 'rendered',
      allowScripts: false,
      snapshotId: 'latest',
      zoom: 100,
      fit: true,
      unsafeSvg: false,
      error: '',
      picker: false,
      errors: [],
      errorsDismissed: false,
    };
    this._pickNote = '';
    this._syncVisibility();
    this._renderAll();
  }

  setView(view) {
    const st = this.state;
    if (!st || st.kind === 'snippet') {
      return;
    }
    if (view !== 'rendered' && view !== 'source') {
      return;
    }
    st.picker = false;
    this._pickNote = '';
    st.view = view;
    this._renderAll();
  }

  toggleScripts() {
    const st = this.state;
    const tk = this.api?.threadKey || '';
    if (
      !st ||
      st.kind !== 'html' ||
      st.error ||
      st.ownerThread !== tk ||
      this.drawer?.activeTab !== 'preview'
    ) {
      return;
    }
    st.allowScripts = !st.allowScripts;
    st.errors = [];
    st.errorsDismissed = false;
    this._gen += 1;
    this._renderToolbar();
    if (!this._suspended && st.view === 'rendered') {
      this._renderStage();
    }
  }

  togglePicker() {
    const st = this.state;
    const tk = this.api?.threadKey || '';
    if (
      !st ||
      st.kind !== 'html' ||
      st.error ||
      st.view !== 'rendered' ||
      st.ownerThread !== tk ||
      this.drawer?.activeTab !== 'preview'
    ) {
      return;
    }
    this.setPicker(!st.picker);
  }

  setPicker(active) {
    const st = this.state;
    const next = Boolean(active);
    if (!st || st.kind !== 'html' || st.error || st.view !== 'rendered') {
      return;
    }
    if (Boolean(st.picker) === next) {
      return;
    }
    st.picker = next;
    this._pickerAck = false;
    this._pickNote = '';
    this._renderToolbar();
    if (!next) {
      this._postToBridge({ type: 'picker', active: false });
    }
    if (this._suspended) {
      return;
    }
    if (!st.allowScripts) {
      // Without document scripts, mount/unmount the hash-pinned bridge frame.
      this._renderStage();
    } else if (next) {
      this._postToBridge({ type: 'picker', active: true });
    }
    if (next) {
      const timer = setTimeout(() => {
        if (this.state === st && st.picker && !this._pickerAck) {
          this._pickNote =
            '无法与沙箱预览建立点选连接（可能受浏览器策略限制），可切换到「源码」视图选中代码引用。';
          this._renderFeedbackBar();
        }
      }, 2000);
      timer?.unref?.();
    }
  }

  selectVersion(id) {
    const st = this.state;
    if (!st?.isFile) {
      return;
    }
    if (!id || id === 'latest') {
      st.snapshotId = 'latest';
      void this.refreshActive({ force: true });
      return;
    }
    const snap = this.snapshots.get(st.path, id);
    if (!snap) {
      return;
    }
    this._gen += 1;
    st.snapshotId = snap.id;
    st.text = snap.text;
    st.etag = snap.etag;
    st.error = '';
    st.picker = false;
    st.errors = [];
    st.errorsDismissed = false;
    this._pickNote = '';
    st.unsafeSvg = st.kind === 'svg' && hasXmlEntity(snap.text);
    this._renderAll();
  }

  _renderAll() {
    this._renderToolbar();
    this._renderStage();
  }

  _renderToolbar() {
    const st = this.state;
    if (!st || !this._shellBuilt) {
      return;
    }
    this.pathEl.textContent = st.isFile ? st.path : st.name;
    this.pathEl.title = st.isFile ? st.path : st.name;

    const versions = st.isFile ? this.snapshots.list(st.path) : [];
    const showVersions =
      st.isFile && st.kind !== 'image' && versions.length > 0;
    this.versionSel.classList.toggle('hidden', !showVersions);
    if (showVersions) {
      const sig = versions.map((v) => v.id).join('|');
      if (sig !== this._versionSig) {
        this._versionSig = sig;
        this.versionSel.replaceChildren();
        const latest = versions[versions.length - 1];
        const latestOpt = el(
          this.doc, 'option', '',
          '最新 · ' + formatClock(latest.at),
        );
        latestOpt.value = 'latest';
        this.versionSel.appendChild(latestOpt);
        for (let i = versions.length - 2; i >= 0; i--) {
          const snap = versions[i];
          const opt = el(
            this.doc, 'option', '',
            '快照 ' + String(i + 1) + ' · ' + formatClock(snap.at),
          );
          opt.value = snap.id;
          this.versionSel.appendChild(opt);
        }
      }
      const wanted = st.snapshotId || 'latest';
      if (this.versionSel.value !== wanted) {
        this.versionSel.value = wanted;
      }
    } else {
      this._versionSig = '';
    }

    const canToggleView =
      !st.error &&
      (st.kind === 'html' || st.kind === 'markdown' || st.kind === 'svg' || st.kind === 'mermaid');
    const showToc =
      !st.error &&
      st.kind === 'markdown' &&
      st.view === 'rendered' &&
      this._tocCount >= 2;
    this.tocBtn?.classList.toggle('hidden', !showToc);
    if (showToc && this.tocBtn) {
      this.tocBtn.textContent = '目录 (' + String(this._tocCount) + ')';
      this.tocBtn.classList.toggle('active', Boolean(st.tocOpen));
    }
    this.modeSeg.classList.toggle('hidden', !canToggleView);
    const inSource = st.view === 'source';
    this.renderBtn.classList.toggle('active', !inSource);
    this.sourceBtn.classList.toggle('active', inSource);
    this.renderBtn.setAttribute('aria-pressed', String(!inSource));
    this.sourceBtn.setAttribute('aria-pressed', String(inSource));

    const showScripts =
      !st.error && st.kind === 'html' && st.view === 'rendered';
    this.scriptsLabel.classList.toggle('hidden', !showScripts);
    this.scriptsInput.checked = Boolean(showScripts && st.allowScripts);
    if (this.pickBtn) {
      this.pickBtn.classList.toggle('hidden', !showScripts);
      this.pickBtn.classList.toggle('active', Boolean(showScripts && st.picker));
      this.pickBtn.textContent = st.picker ? '退出点选' : '点选';
      this.pickBtn.setAttribute(
        'aria-pressed',
        String(Boolean(showScripts && st.picker)),
      );
    }

    const showZoom = !st.error && st.kind === 'image' && !inSource;
    this.zoomBox.classList.toggle('hidden', !showZoom);
    if (showZoom) {
      this.fitBtn.textContent = st.fit ? '100%' : '适应';
      this.fitBtn.classList.toggle('active', st.fit);
      this.zoomLabel.textContent = String(st.zoom) + '%';
    }

    this.refreshBtn.classList.toggle('hidden', !st.isFile);
    this.openFileBtn.classList.toggle('hidden', !st.isFile);
    const textKind = st.kind !== 'image' && !st.error;
    this.copyBtn.classList.toggle('hidden', !textKind);

    let bannerMsg = '';
    let showLatest = false;
    if (!st.error) {
      if (st.snapshotId !== 'latest' && st.isFile) {
        bannerMsg = '正在查看历史快照，自动刷新已暂停。';
        showLatest = true;
      } else if (st.kind === 'svg' && st.unsafeSvg) {
        bannerMsg = '该 SVG 含 XML 实体声明，已按纯源码安全展示。';
      } else if (st.kind === 'mermaid') {
        bannerMsg = 'Mermaid 源码预览 · 可复制到支持 Mermaid 的工具渲染。';
      } else if (st.kind === 'html' && st.allowScripts && !inSource) {
        bannerMsg = '脚本已在隔离沙箱中启用（无网络、无同源权限）。';
      }
    }
    this.banner.classList.toggle('hidden', !bannerMsg);
    this.bannerText.textContent = bannerMsg;
    this.latestBtn.classList.toggle('hidden', !showLatest);
    this._renderFeedbackBar();
  }

  _renderFeedbackBar() {
    const st = this.state;
    if (!st || !this.feedbackBar) {
      return;
    }
    this.feedbackActions.replaceChildren();
    const runtimeErrors =
      !st.errorsDismissed && Array.isArray(st.errors) ? st.errors : [];
    if (runtimeErrors.length > 0) {
      const last = runtimeErrors[runtimeErrors.length - 1];
      const suffix = runtimeErrors.length > 1
        ? '（共 ' + String(runtimeErrors.length) + ' 条）'
        : '';
      this.feedbackBar.className = 'ap-feedback is-error';
      this.feedbackText.textContent =
        '预览报错：' + last.message +
        (last.line ? '（第 ' + String(last.line) + ' 行）' : '') + suffix;
      this.feedbackText.title = last.message;
      this.feedbackActions.append(
        actionBtn(this.doc, '附入草稿', 'data-ap-send-errors', '将报错附入当前草稿，不自动发送'),
        actionBtn(this.doc, '忽略', 'data-ap-dismiss-errors', '关闭本次报错提示'),
      );
    } else if (st.error && st.isFile) {
      this.feedbackBar.className = 'ap-feedback is-error';
      this.feedbackText.textContent = st.error;
      this.feedbackActions.append(
        actionBtn(this.doc, '附入草稿', 'data-ap-send-errors', '将报错附入当前草稿，不自动发送'),
      );
    } else if (st.picker && st.kind === 'html' && st.view === 'rendered') {
      this.feedbackBar.className = 'ap-feedback is-picking';
      this.feedbackText.textContent =
        this._pickNote ||
        '点选模式：点击预览中的元素带入草稿（仅记录标签、可见文字与路径，不自动发送）';
      this.feedbackActions.append(
        actionBtn(this.doc, '退出 (Esc)', 'data-ap-pick', '退出点选模式'),
      );
    } else {
      this.feedbackBar.className = 'ap-feedback hidden';
      this.feedbackText.textContent = '';
      return;
    }
    this.feedbackBar.classList.remove('hidden');
  }

  _ensureBridgeListener() {
    if (this._bridgeBound) {
      return;
    }
    const win = this.doc?.defaultView || globalThis.window;
    if (!win?.addEventListener) {
      return;
    }
    this._bridgeBound = true;
    win.addEventListener('message', (ev) => this._onBridgeMessage(ev));
    this.doc?.addEventListener?.(
      'keydown',
      (ev) => {
        if (
          ev.defaultPrevented ||
          ev.key !== 'Escape' ||
          !this.state?.picker ||
          this._suspended ||
          this.drawer?.activeTab !== 'preview'
        ) {
          return;
        }
        if (ev.target?.closest?.('[role="dialog"]')) {
          return;
        }
        ev.preventDefault();
        ev.stopPropagation?.();
        this.setPicker(false);
      },
      true,
    );
  }

  _postToBridge(payload) {
    if (!this._frame?.contentWindow || !this._channel) {
      return;
    }
    this._frame.contentWindow.postMessage(
      Object.assign({ source: 'nika-preview-host', channel: this._channel }, payload),
      '*',
    );
  }

  _onBridgeMessage(ev) {
    const st = this.state;
    if (
      !st ||
      !this._frame ||
      !this._channel ||
      !this._isCurrent(this._frameGen, st.ownerThread)
    ) {
      return;
    }
    const msg = parsePreviewBridgeMessage(ev?.data, {
      expectedSource: this._frame.contentWindow,
      actualSource: ev?.source,
      channel: this._channel,
    });
    if (!msg) {
      return;
    }
    if (msg.type === 'ready') {
      this._bridgeReady = true;
      this._pickerAck = Boolean(msg.active);
      if (st.picker && st.allowScripts && !msg.active) {
        this._postToBridge({ type: 'picker', active: true });
      }
      return;
    }
    if (msg.type === 'picker-state') {
      this._pickerAck = Boolean(msg.active);
      return;
    }
    if (msg.type === 'picker-off') {
      this.setPicker(false);
      return;
    }
    if (msg.type === 'pick-empty') {
      if (st.picker) {
        this._pickNote = '未定位到可修改的页面元素（点中了空白处或输入控件），请点击具体的文字、按钮或卡片。';
        this._renderFeedbackBar();
      }
      return;
    }
    if (msg.type === 'pick') {
      if (!st.picker) {
        return;
      }
      const snippet = formatElementPickDraft(msg, {
        path: st.path,
        name: st.name,
        isFile: st.isFile,
        sourceText: st.isFile ? st.text : '',
        worktreePath: String(st.target || '').trim(),
      });
      this.onSendToAgent?.(snippet);
      this._pickNote =
        '已带入草稿：' + msg.selector +
        (this.drawer?.isOverlayOpen?.() || this.drawer?.isPreviewMaximized?.()
          ? '（退出全屏或浮层后可在输入框继续补充）'
          : '（请在输入框补充修改意见后发送）');
      this._renderFeedbackBar();
      return;
    }
    if (msg.type === 'error') {
      if (!Array.isArray(st.errors)) {
        st.errors = [];
      }
      const dup = st.errors.some(
        (e) => e.message === msg.message && e.line === msg.line && e.col === msg.col,
      );
      if (!dup && st.errors.length < MAX_PREVIEW_ERRORS) {
        st.errors.push(msg);
        st.errorsDismissed = false;
        this._renderFeedbackBar();
      }
    }
  }

  attachErrorsToDraft() {
    const st = this.state;
    const tk = this.api?.threadKey || '';
    if (!st || !tk || st.ownerThread !== tk) {
      return;
    }
    const items = !st.errorsDismissed && st.errors?.length
      ? st.errors
      : st.error
        ? [st.error]
        : [];
    const text = formatPreviewErrorsDraft(items, {
      path: st.path,
      name: st.name,
      isFile: st.isFile,
      worktreePath: String(st.target || '').trim(),
    });
    if (!text) {
      return;
    }
    this.onSendToAgent?.(text);
    this.onNotify?.('预览报错已附入草稿，确认后发送。');
  }

  _showStatus(text) {
    this._unmountFrame();
    this.sourceBox?.classList?.add('hidden');
    if (!this.stage) {
      return;
    }
    this.stage.classList.remove('hidden');
    this.stage.replaceChildren(el(this.doc, 'div', 'ws-empty', text));
  }

  _showError(text) {
    if (this.state) {
      this.state.error = text;
      this.state.picker = false;
      this._pickNote = '';
    }
    this._renderToolbar();
    this._showStatus(text);
  }

  _renderStage() {
    const st = this.state;
    if (!st || !this.stage || this._suspended) {
      return;
    }
    this._unmountFrame();
    if (st.error) {
      this._showStatus(st.error);
      return;
    }
    if (
      st.view === 'source' ||
      st.kind === 'snippet' ||
      (st.kind === 'svg' && st.unsafeSvg)
    ) {
      this._showSource();
      return;
    }
    this.sourceBox.classList.add('hidden');
    this.stage.classList.remove('hidden');
    if (st.kind === 'html') {
      const scrollTop = this.stage.scrollTop || 0;
      const withBridge = Boolean(st.allowScripts || st.picker);
      const channel = withBridge ? newPreviewChannel() : '';
      if (withBridge) {
        this._ensureBridgeListener();
      }
      this._channel = channel;
      this._frameGen = this._gen;
      this._bridgeReady = false;
      this._pickerAck = false;
      const frame = this.doc.createElement('iframe');
      frame.className = 'ap-frame';
      frame.setAttribute('sandbox', withBridge ? 'allow-scripts' : '');
      frame.setAttribute('referrerpolicy', 'no-referrer');
      frame.setAttribute('title', st.name || 'HTML 预览');
      frame.setAttribute(
        'srcdoc',
        buildSandboxedHtml(st.text, {
          allowScripts: Boolean(st.allowScripts),
          bridge: channel ? { channel, picker: Boolean(st.picker) } : null,
        }),
      );
      frame.addEventListener?.('load', () => {
        if (this._frame !== frame || this.state !== st) {
          return;
        }
        if (st.picker && st.allowScripts) {
          this._postToBridge({ type: 'picker', active: true });
        }
        if (scrollTop > 0 && this.stage) {
          this.stage.scrollTop = scrollTop;
        }
      });
      this.stage.replaceChildren(frame);
      this._frame = frame;
      if (scrollTop > 0) {
        this.stage.scrollTop = scrollTop;
      }
    } else if (st.kind === 'markdown') {
      const gen = this._gen;
      const ownerTk = st.ownerThread;
      const isLive = () => this._isCurrent(gen, ownerTk) && this.state === st;
      const { masked, items } = extractMathSegments(st.text);
      const box = el(this.doc, 'div', 'ap-md agent-body');
      box.innerHTML = renderMarkdown(masked);
      this._hardenMarkdown(box);
      const { headings, nav } = buildHeadingToc(box, { doc: this.doc });
      this._tocCount = headings.length;
      this._renderToolbar();
      if (nav && headings.length >= 2) {
        const layout = el(
          this.doc,
          'div',
          'ap-md-layout' + (st.tocOpen ? ' toc-open' : ''),
        );
        const tocPane = el(this.doc, 'aside', 'ap-toc-pane');
        tocPane.appendChild(nav);
        const content = el(this.doc, 'div', 'ap-md-content');
        content.appendChild(box);
        layout.append(tocPane, content);
        this.stage.replaceChildren(layout);
      } else {
        this.stage.replaceChildren(box);
      }
      void hydrateMath(box, items, { doc: this.doc, isCurrent: isLive });
      void hydrateMermaidBlocks(box, { doc: this.doc, isCurrent: isLive });
    } else if (st.kind === 'mermaid') {
      const gen = this._gen;
      const ownerTk = st.ownerThread;
      const host = el(this.doc, 'div', 'md-mermaid-host ap-mermaid-page');
      this.stage.replaceChildren(host);
      void renderMermaidDiagram(host, st.text, {
        doc: this.doc,
        isCurrent: () => this._isCurrent(gen, ownerTk) && this.state === st,
      });
    } else if (st.kind === 'svg') {
      const wrap = el(this.doc, 'div', 'ap-svg-wrap');
      const img = el(this.doc, 'img', 'ap-svg');
      img.setAttribute('referrerpolicy', 'no-referrer');
      img.alt = st.name || 'SVG';
      img.src = 'data:image/svg+xml;base64,' + utf8ToBase64(st.text);
      wrap.appendChild(img);
      this.stage.replaceChildren(wrap);
    } else if (st.kind === 'image') {
      this._renderImage();
    } else {
      this._showSource();
    }
    if (this._pendingAnchor) {
      const target = resolveHeadingAnchor(this.stage, this._pendingAnchor);
      this._pendingAnchor = '';
      if (target) {
        this._scrollToHeading(target);
      }
    }
  }

  _showSource() {
    const st = this.state;
    this.stage.replaceChildren();
    this.stage.classList.add('hidden');
    this.sourceBox.classList.remove('hidden');
    this.sourceViewer.openSnippet({
      name: st.isFile ? st.path : st.name,
      lang: st.kind === 'snippet' ? '' : st.kind,
      text: st.text,
    });
  }

  _renderImage() {
    const st = this.state;
    const wrap = el(this.doc, 'div', 'ap-img-stage');
    const img = el(this.doc, 'img', 'ap-img');
    img.setAttribute('referrerpolicy', 'no-referrer');
    img.alt = st.name || 'image';
    if (st.isFile) {
      img.src =
        this._imgBlobUrl || this.api?.rawUrl?.(st.path, { target: st.target || '' }) || '';
    } else {
      img.src = st.url;
    }
    img.addEventListener?.('error', () => {
      if (this.state === st && !st.error) {
        this._showError('图片加载失败（可能超过 2 MiB 上限或格式不受支持）。');
      }
    });
    this._imgEl = img;
    wrap.appendChild(img);
    this.stage.replaceChildren(wrap);
    this._applyZoom();
  }

  _applyZoom() {
    const st = this.state;
    if (!this._imgEl || !st) {
      return;
    }
    const style = this._imgEl.style;
    if (st.fit) {
      style.maxWidth = '100%';
      style.maxHeight = '100%';
      style.width = 'auto';
    } else {
      style.maxWidth = 'none';
      style.maxHeight = 'none';
      style.width = String(st.zoom) + '%';
    }
  }

  setZoom(delta) {
    const st = this.state;
    if (!st || st.kind !== 'image') {
      return;
    }
    st.fit = false;
    st.zoom = Math.max(25, Math.min(400, st.zoom + delta));
    this._applyZoom();
    this._renderToolbar();
  }

  toggleFit() {
    const st = this.state;
    if (!st || st.kind !== 'image') {
      return;
    }
    st.fit = !st.fit;
    if (!st.fit) {
      st.zoom = 100;
    }
    this._applyZoom();
    this._renderToolbar();
  }

  _resolveRelative(raw, source = this.state) {
    if (!source?.isFile || !source.path) {
      return null;
    }
    const clean = String(raw || '').split('#')[0].split('?')[0].trim();
    if (
      !clean ||
      clean.startsWith('/') ||
      clean.startsWith('//') ||
      clean.includes('\\') ||
      clean.includes('%') ||
      SCHEME_RE.test(clean)
    ) {
      return null;
    }
    const parts = source.path.split('/').slice(0, -1);
    for (const seg of clean.split('/')) {
      if (!seg) {
        return null;
      }
      if (seg === '.') {
        continue;
      }
      if (seg === '..') {
        if (!parts.length) {
          return null;
        }
        parts.pop();
        continue;
      }
      if (/^\.(?:env|git|ssh|nika)(?:$|\.)/i.test(seg)) {
        return null;
      }
      parts.push(seg);
    }
    return parts.length ? parts.join('/') : null;
  }

  _hardenMarkdown(box, source = this.state) {
    const images = box.querySelectorAll?.('img') || [];
    for (const img of Array.from(images)) {
      img.setAttribute('referrerpolicy', 'no-referrer');
      const src = (img.getAttribute('src') || '').trim();
      if (!src) {
        continue;
      }
      if (/^data:/i.test(src)) {
        if (!DATA_IMAGE_RE.test(src)) {
          img.removeAttribute('src');
        }
      } else if (/^https?:\/\//i.test(src) || src.startsWith('//')) {
        const extUrl = src.startsWith('//') ? 'https:' + src : src;
        img.removeAttribute('src');
        img.setAttribute('data-ap-ext-src', extUrl);
        img.classList.add('hidden');
        const btn = this.doc.createElement('button');
        btn.type = 'button';
        btn.className = 'ap-ext-img';
        btn.setAttribute('data-ap-ext-load', extUrl);
        btn.textContent = '外链图片已拦截 · 点击加载';
        img.parentNode?.insertBefore?.(btn, img);
        continue;
      } else if (SCHEME_RE.test(src)) {
        img.removeAttribute('src');
      } else {
        const resolved = this._resolveRelative(src, source);
        const isLocalImg =
          resolved && (isImagePath(resolved) || /\.svg$/i.test(resolved));
        if (isLocalImg && this.api?.rawUrl) {
          const raw = this.api.rawUrl(resolved, { target: source?.target || '' });
          const bust = this._assetRev > 0 ? '&_v=' + String(this._assetRev) : '';
          img.setAttribute('src', raw + bust);
          img.setAttribute('data-ap-local-src', resolved);
          img.addEventListener?.(
            'error',
            () => {
              img.classList.add('hidden');
              if (!img.parentNode) return;
              const note = this.doc.createElement('span');
              note.className = 'ap-missing-res';
              note.setAttribute('role', 'note');
              note.textContent = '图片缺失或无法读取：' + resolved;
              img.parentNode.insertBefore(note, img);
            },
            { once: true },
          );
        } else {
          img.removeAttribute('src');
        }
      }
    }
    const links = box.querySelectorAll?.('a') || [];
    for (const a of Array.from(links)) {
      const href = (a.getAttribute('href') || '').trim();
      if (/^https?:\/\//i.test(href)) {
        a.setAttribute('target', '_blank');
        a.setAttribute('rel', 'noopener noreferrer');
      } else if (/^mailto:/i.test(href)) {
        a.setAttribute('rel', 'noopener noreferrer');
      } else if (href.startsWith('#')) {
        continue;
      } else {
        a.removeAttribute('href');
        const resolved = this._resolveRelative(href, source);
        if (resolved && /\.(?:md|markdown)$/i.test(resolved)) {
          a.setAttribute('data-ap-md-link', resolved);
          a.classList.add('ap-md-link');
        }
      }
    }
  }

  _createBlob(blob, ttlMs = 60000) {
    if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
      return '';
    }
    const url = URL.createObjectURL(blob);
    this._blobUrls.add(url);
    if (ttlMs > 0) {
      const timer = setTimeout(() => this._revokeBlob(url), ttlMs);
      if (typeof timer?.unref === 'function') {
        timer.unref();
      }
      this._blobTimers.set(url, timer);
    }
    return url;
  }

  _revokeBlob(url) {
    if (!this._blobUrls.has(url)) {
      return;
    }
    this._blobUrls.delete(url);
    const timer = this._blobTimers.get(url);
    if (timer) {
      clearTimeout(timer);
      this._blobTimers.delete(url);
    }
    URL.revokeObjectURL?.(url);
  }

  _revokeAllBlobs() {
    for (const url of [...this._blobUrls]) {
      this._revokeBlob(url);
    }
  }

  async _copy() {
    const st = this.state;
    if (!st || st.kind === 'image') {
      return;
    }
    let ok = false;
    const clip = globalThis.navigator?.clipboard;
    if (clip?.writeText) {
      try {
        await clip.writeText(st.text);
        ok = true;
      } catch {
        ok = false;
      }
    }
    this.copyBtn.textContent = ok ? '已复制' : '复制失败';
    setTimeout(() => {
      if (this.copyBtn) {
        this.copyBtn.textContent = '复制';
      }
    }, 1200);
  }

  async _download() {
    const st = this.state;
    if (!st || typeof Blob !== 'function') {
      return;
    }
    const name = sanitizeDownloadName(
      st.isFile ? st.path : st.name,
      'artifact.' + (st.kind === 'mermaid' ? 'mmd' : 'txt'),
    );
    let blob;
    if (st.kind === 'image') {
      try {
        if (st.isFile) {
          const res = await this.api?.fetchRaw?.(st.path, {
            as: 'blob',
            target: st.target || '',
          });
          if (!res?.ok || !res.blob) {
            throw new Error('fetch_failed');
          }
          blob = res.blob;
        } else {
          const resp = await this.fetchImpl(st.url);
          if (!resp.ok) {
            throw new Error('fetch_failed');
          }
          blob = await resp.blob();
        }
      } catch {
        this.onNotify?.('下载失败：无法读取图片内容。');
        return;
      }
    } else {
      blob = new Blob([st.text], { type: 'text/plain;charset=utf-8' });
    }
    if (this.state !== st) {
      return;
    }
    const url = this._createBlob(blob, 1500);
    if (!url) {
      return;
    }
    const link = this.doc.createElement('a');
    link.href = url;
    link.setAttribute('download', name);
    this.doc.body?.appendChild?.(link);
    link.click?.();
    link.remove?.();
  }

  async _imageDataUri(st) {
    let blob;
    let mime = st.mime || 'image/png';
    if (st.isFile) {
      const res = await this.api?.fetchRaw?.(st.path, {
        as: 'blob',
        target: st.target || '',
      });
      if (!res?.ok || !res.blob) {
        throw new Error('fetch_failed');
      }
      blob = res.blob;
      const ext = extOf(st.path);
      if (ext === '.png') mime = 'image/png';
      else if (ext === '.jpg' || ext === '.jpeg') mime = 'image/jpeg';
      else if (ext === '.gif') mime = 'image/gif';
      else if (ext === '.webp') mime = 'image/webp';
    } else {
      const resp = await this.fetchImpl(st.url);
      if (!resp.ok) {
        throw new Error('fetch_failed');
      }
      blob = await resp.blob();
      if (!/^image\/(?:png|jpe?g|gif|webp)$/i.test(mime)) {
        mime = 'image/png';
      }
    }
    const b64 = await blobToBase64(blob);
    return 'data:' + mime + ';base64,' + b64;
  }

  _katexPopoutCss() {
    if (!this._katexCssPromise) {
      this._katexCssPromise = (async () => {
        try {
          const resp = await this.fetchImpl('/static/vendor/katex.min.css?v=20261213');
          if (!resp?.ok) {
            return '';
          }
          let css = await resp.text();
          const fonts = Array.from(
            new Set(css.match(/fonts\/KaTeX_[A-Za-z0-9_-]+\.woff2/g) || []),
          );
          const entries = await Promise.all(
            fonts.map(async (rel) => {
              try {
                const r = await this.fetchImpl('/static/vendor/' + rel + '?v=20261213');
                if (!r?.ok) {
                  return [rel, ''];
                }
                const b64 = await blobToBase64(await r.blob());
                return [rel, 'data:font/woff2;base64,' + b64];
              } catch {
                return [rel, ''];
              }
            }),
          );
          const fontMap = new Map(entries);
          for (const [rel, uri] of fontMap) {
            if (uri) {
              css = css.split('url(' + rel + ')').join('url("' + uri + '")');
            }
          }
          return css;
        } catch {
          return '';
        }
      })().catch(() => '');
    }
    return this._katexCssPromise;
  }

  async _inlinePopoutImages(box, target) {
    const images = Array.from(box.querySelectorAll?.('img[data-ap-local-src]') || []);
    await Promise.all(
      images.map(async (img) => {
        const resolved = img.getAttribute('data-ap-local-src') || '';
        img.removeAttribute('data-ap-local-src');
        img.removeAttribute('src');
        try {
          const isSvg = /\.svg$/i.test(resolved);
          const res = await this.api?.fetchRaw?.(resolved, {
            as: isSvg ? 'text' : 'blob',
            target,
          });
          if (!res?.ok) {
            throw new Error('missing');
          }
          let uri = '';
          if (isSvg) {
            const svgText = String(res.text ?? '');
            if (!svgText.trim() || hasXmlEntity(svgText)) {
              throw new Error('unsafe_svg');
            }
            uri = 'data:image/svg+xml;base64,' + utf8ToBase64(svgText);
          } else {
            if (!res.blob) {
              throw new Error('missing');
            }
            const ext = extOf(resolved);
            const mime =
              ext === '.png'
                ? 'image/png'
                : ext === '.jpg' || ext === '.jpeg'
                  ? 'image/jpeg'
                  : ext === '.gif'
                    ? 'image/gif'
                    : ext === '.webp'
                      ? 'image/webp'
                      : '';
            if (!mime) {
              throw new Error('bad_mime');
            }
            uri = 'data:' + mime + ';base64,' + (await blobToBase64(res.blob));
          }
          img.setAttribute('src', uri);
        } catch {
          const note = this.doc.createElement('span');
          note.className = 'ap-missing-res';
          note.setAttribute('role', 'note');
          note.textContent = '图片缺失或无法读取：' + resolved;
          img.replaceWith?.(note);
        }
      }),
    );
  }

  async _buildMarkdownPopoutHtml(text, { path = '', target = '' } = {}) {
    const doc = this.doc;
    const source = { path, isFile: Boolean(path), target };
    const { masked, items } = extractMathSegments(text);
    const box = el(doc, 'div', 'ap-md agent-body');
    box.innerHTML = renderMarkdown(masked);
    this._hardenMarkdown(box, source);
    await Promise.all([
      hydrateMath(box, items, { doc }).catch(() => {}),
      hydrateMermaidBlocks(box, { doc }).catch(() => {}),
    ]);
    await this._inlinePopoutImages(box, target);
    for (const btn of Array.from(box.querySelectorAll?.('[data-ap-ext-load]') || [])) {
      const note = doc.createElement('span');
      note.className = 'ap-missing-res';
      note.textContent = '外链图片已拦截';
      btn.replaceWith?.(note);
    }
    for (const img of Array.from(box.querySelectorAll?.('img[data-ap-ext-src]') || [])) {
      img.remove?.();
    }
    for (const a of Array.from(box.querySelectorAll?.('a') || [])) {
      const href = a.getAttribute('href') || '';
      a.removeAttribute('target');
      if (!href.startsWith('#')) {
        a.removeAttribute('href');
      }
      a.removeAttribute('data-ap-md-link');
    }
    const katexCss = await this._katexPopoutCss();
    const baseCss =
      'body{margin:24px auto;max-width:860px;padding:0 16px;font:15px/1.75 system-ui,sans-serif;' +
      'color:#1f1c18;background:#fbf9f4;overflow-wrap:anywhere}' +
      'img,svg{max-width:100%}pre{overflow-x:auto;padding:12px;border-radius:6px;background:#f0ebe1}' +
      'code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.92em}' +
      '.md-math-display{display:block;overflow-x:auto;margin:10px 0;text-align:center}' +
      '.md-math-error,.md-mermaid-error{display:block;padding:8px 10px;margin:8px 0;' +
      'border-radius:6px;border:1px solid #dcd4c4;font-size:12px}' +
      '.md-mermaid-host{margin:12px 0;overflow-x:auto}.md-mermaid{display:flex;justify-content:center}' +
      '.md-mermaid svg{max-width:100%;height:auto}' +
      '.ap-missing-res{display:inline-block;padding:4px 8px;margin:4px 0;font-size:12px;' +
      'border:1px dashed #c4b9a3;border-radius:4px;color:#6a6052}';
    return buildSandboxedHtml(
      '<head><style>' +
        baseCss +
        '\n' +
        katexCss.replace(/<\/?style/gi, '') +
        '</style></head><body class="ap-md agent-body">' +
        box.innerHTML +
        '</body>',
      { allowScripts: false },
    );
  }

  async _buildMermaidPopoutHtml(text) {
    const doc = this.doc;
    const host = el(doc, 'div', 'md-mermaid-host');
    await renderMermaidDiagram(host, text, { doc }).catch(() => {});
    return buildSandboxedHtml(
      '<body style="margin:24px;font:15px/1.7 system-ui,sans-serif;color:#1f1c18">' +
        host.innerHTML +
        '</body>',
      { allowScripts: false },
    );
  }

  async openPopoutPath(path, { allowScripts = false, target } = {}) {
    const clean = String(path || '').trim();
    if (!clean || typeof this.api?.fetchRaw !== 'function') {
      return;
    }
    const effTarget =
      target !== undefined ? String(target || '') : String(this.api?.browseTarget || '');
    const kind = kindForPath(clean);
    let text = '';
    let mime = '';
    if (kind === 'image') {
      const res = await this.api.fetchRaw(clean, { as: 'blob', target: effTarget });
      if (!res?.ok || !res.blob) {
        this.onNotify?.('无法读取该图片。');
        return;
      }
      mime = res.blob.type || 'image/png';
      const b64 = await blobToBase64(res.blob);
      const dataUri = 'data:' + mime + ';base64,' + b64;
      const inner = buildSandboxedHtml(
        '<body style="margin:0;display:grid;place-items:center;min-height:100vh;background:#12100d">' +
          '<img referrerpolicy="no-referrer" alt="" style="max-width:100%;max-height:100vh" src="' +
          escapeAttr(dataUri) +
          '"></body>',
        { allowScripts: false },
      );
      this._openPopoutWindow(inner, false, clean.split('/').pop() || clean);
      return;
    }
    const res = await this.api.fetchRaw(clean, { as: 'text', target: effTarget });
    if (!res?.ok) {
      this.onNotify?.('无法读取该文件。');
      return;
    }
    text = String(res.text ?? '');
    let inner = '';
    const scriptsOn = kind === 'html' && Boolean(allowScripts);
    if (kind === 'html') {
      inner = buildSandboxedHtml(text, { allowScripts: scriptsOn });
    } else if (kind === 'svg' && !hasXmlEntity(text)) {
      inner = buildSandboxedHtml(
        '<body style="margin:0;display:grid;place-items:center;min-height:100vh">' +
          '<img referrerpolicy="no-referrer" alt="" style="max-width:100%;max-height:100vh" src="data:image/svg+xml;base64,' +
          utf8ToBase64(text) +
          '"></body>',
        { allowScripts: false },
      );
    } else if (kind === 'markdown') {
      inner = await this._buildMarkdownPopoutHtml(text, {
        path: clean,
        target: effTarget,
      });
    } else if (kind === 'mermaid') {
      inner = await this._buildMermaidPopoutHtml(text);
    } else {
      inner = buildSandboxedHtml(
        '<body style="margin:16px"><pre style="white-space:pre-wrap;font:13px/1.6 monospace">' +
          escapeText(text) +
          '</pre></body>',
        { allowScripts: false },
      );
    }
    this._openPopoutWindow(inner, scriptsOn, clean.split('/').pop() || clean);
  }

  _openPopoutWindow(inner, allowScripts, title) {
    if (typeof Blob !== 'function') {
      return;
    }
    const shell = buildPopoutShellHtml({
      srcdoc: inner,
      allowScripts,
      title: title || 'Nika Preview',
    });
    this._prunePopouts();
    const url = this._createBlob(
      new Blob([shell], { type: 'text/html' }),
      0,
    );
    if (!url) {
      return;
    }
    const win = globalThis.window?.open?.(
      url,
      '_blank',
      'noopener,noreferrer',
    );
    if (!win) {
      this._revokeBlob(url);
      this.onNotify?.('浏览器拦截了新窗口，请允许弹出窗口后重试。');
      return;
    }
    this._popouts.set(url, win);
  }

  async openPopout() {
    const st = this.state;
    if (!st || st.error || typeof Blob !== 'function') {
      return;
    }
    let inner = '';
    let allowScripts = false;
    if (st.kind === 'html') {
      allowScripts = Boolean(st.allowScripts);
      inner = buildSandboxedHtml(st.text, { allowScripts });
    } else if (st.kind === 'svg' && !st.unsafeSvg) {
      inner = buildSandboxedHtml(
        '<body style="margin:0;display:grid;place-items:center;min-height:100vh">' +
          '<img referrerpolicy="no-referrer" alt="" style="max-width:100%;max-height:100vh" src="data:image/svg+xml;base64,' +
          utf8ToBase64(st.text) +
          '"></body>',
        { allowScripts: false },
      );
    } else if (st.kind === 'image') {
      try {
        const dataUri = await this._imageDataUri(st);
        if (this.state !== st) {
          return;
        }
        inner = buildSandboxedHtml(
          '<body style="margin:0;display:grid;place-items:center;min-height:100vh;background:#12100d">' +
            '<img referrerpolicy="no-referrer" alt="" style="max-width:100%;max-height:100vh" src="' +
            escapeAttr(dataUri) +
            '"></body>',
          { allowScripts: false },
        );
      } catch {
        this.onNotify?.('无法在新窗口打开该图片。');
        return;
      }
    } else if (st.kind === 'markdown') {
      inner = await this._buildMarkdownPopoutHtml(st.text, {
        path: st.isFile ? st.path : '',
        target: st.target || '',
      });
    } else if (st.kind === 'mermaid') {
      inner = await this._buildMermaidPopoutHtml(st.text);
    } else {
      inner = buildSandboxedHtml(
        '<body style="margin:16px"><pre style="white-space:pre-wrap;font:13px/1.6 monospace">' +
          escapeText(st.text) +
          '</pre></body>',
        { allowScripts: false },
      );
    }
    const shell = buildPopoutShellHtml({
      srcdoc: inner,
      allowScripts,
      title: st.name || 'Nika Preview',
    });
    this._prunePopouts();
    const url = this._createBlob(
      new Blob([shell], { type: 'text/html' }),
      0,
    );
    if (!url) {
      return;
    }
    const win = globalThis.window?.open?.(
      url,
      '_blank',
      'noopener,noreferrer',
    );
    if (!win) {
      this._revokeBlob(url);
      this.onNotify?.('浏览器拦截了新窗口，请允许弹出窗口后重试。');
      return;
    }
    this._popouts.set(url, win);
  }

  _scrollToHeading(target) {
    if (!target) {
      return;
    }
    target.scrollIntoView?.({ block: 'start', behavior: 'smooth' });
    const id = target.getAttribute?.('id') || target.id || '';
    for (const b of this.root?.querySelectorAll?.('.ap-toc-item') || []) {
      b.classList.toggle('active', Boolean(id) && b.getAttribute('data-toc-target') === id);
    }
  }

  _bind() {
    this.root?.addEventListener?.('click', (ev) => {
      const t = ev.target;
      const hit = (attr) => t?.closest?.('[' + attr + ']');
      const extBtn = t?.closest?.('[data-ap-ext-load]');
      if (extBtn) {
        ev.preventDefault();
        const url = extBtn.getAttribute('data-ap-ext-load') || '';
        if (/^https?:\/\//i.test(url)) {
          const im = this.doc.createElement('img');
          im.setAttribute('referrerpolicy', 'no-referrer');
          im.setAttribute('src', url);
          im.alt = extBtn.textContent || 'external image';
          extBtn.parentNode?.replaceChild?.(im, extBtn);
        }
        return;
      }
      const mdLink = t?.closest?.('[data-ap-md-link]');
      if (mdLink) {
        ev.preventDefault();
        this.onOpenPreviewPath?.(mdLink.getAttribute('data-ap-md-link'));
        return;
      }
      const tocHit = t?.closest?.('[data-toc-target]');
      if (tocHit) {
        ev.preventDefault();
        const id = tocHit.getAttribute('data-toc-target') || '';
        this._scrollToHeading(resolveHeadingAnchor(this.stage, '#' + id));
        return;
      }
      if (t?.closest?.('.ap-md')) {
        const a = t?.closest?.('a');
        if (a) {
          const href = a.getAttribute('href') || '';
          if (href.startsWith('#')) {
            ev.preventDefault();
            this._scrollToHeading(resolveHeadingAnchor(this.stage, href));
          } else if (!/^(?:https?:|mailto:)/i.test(href)) {
            ev.preventDefault();
          }
        }
      }
      if (hit('data-ap-toc')) {
        if (this.state?.kind === 'markdown') {
          this.state.tocOpen = !this.state.tocOpen;
          const layout = this.stage?.querySelector?.('.ap-md-layout');
          layout?.classList.toggle('toc-open', Boolean(this.state.tocOpen));
          this._renderToolbar();
        }
      } else if (hit('data-ap-max')) {
        this.drawer?.setPreviewMax?.(!this.drawer.isPreviewMaximized?.());
      } else if (hit('data-ap-render')) {
        this.setView('rendered');
      } else if (hit('data-ap-source')) {
        this.setView('source');
      } else if (hit('data-ap-refresh')) {
        void this.refreshActive({ force: true });
      } else if (hit('data-ap-latest')) {
        this.selectVersion('latest');
      } else if (hit('data-ap-copy')) {
        void this._copy();
      } else if (hit('data-ap-download')) {
        void this._download();
      } else if (hit('data-ap-popout')) {
        void this.openPopout();
      } else if (hit('data-ap-open-file')) {
        if (this.state?.path) {
          this.onOpenFile?.(this.state.path);
        }
      } else if (hit('data-ap-fit')) {
        this.toggleFit();
      } else if (hit('data-ap-zoom-in')) {
        this.setZoom(25);
      } else if (hit('data-ap-zoom-out')) {
        this.setZoom(-25);
      } else if (hit('data-ap-pick')) {
        this.togglePicker();
      } else if (hit('data-ap-send-errors')) {
        this.attachErrorsToDraft();
      } else if (hit('data-ap-dismiss-errors')) {
        if (this.state) {
          this.state.errorsDismissed = true;
          this._renderFeedbackBar();
        }
      }
    });
    this.scriptsInput?.addEventListener?.('change', () => {
      this.toggleScripts();
    });
    this.versionSel?.addEventListener?.('change', () => {
      this.selectVersion(this.versionSel.value);
    });
  }
}

function hasXmlEntity(text) {
  return /<!ENTITY/i.test(text) || /<!DOCTYPE[^>]*\[/i.test(text);
}
