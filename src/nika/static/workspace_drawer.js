import {
  ArtifactPreviewController,
  isImagePath,
} from './artifact_preview.js';
import { ChangesPanelController } from './changes_panel.js';
import { CodeViewerController } from './code_viewer.js';
import { FileTreeController } from './file_tree.js';
import { STORAGE_KEYS, readText, writeText } from './store.js';

const WIDE_MIN_WIDTH = 1680;
const DRAWER_MIN_WIDTH = 320;
const DRAWER_MAX_WIDTH = 960;
const DRAWER_FEED_MIN = 480;
const VALID_TABS = new Set(['prompts', 'changes', 'files', 'preview']);

function clampDrawerWidth(raw, viewportWidth) {
  const vw = Number(viewportWidth) || 0;
  const max = Math.max(
    DRAWER_MIN_WIDTH,
    Math.min(DRAWER_MAX_WIDTH, vw - DRAWER_FEED_MIN),
  );
  const num = Number(raw);
  const val = Number.isFinite(num) ? num : DRAWER_MIN_WIDTH;
  return Math.round(Math.max(DRAWER_MIN_WIDTH, Math.min(max, val)));
}

function defaultDrawerWidth(viewportWidth) {
  const vw = Number(viewportWidth) || 0;
  if (vw >= 3000) {
    return 380;
  }
  return vw >= 2200 ? 360 : 320;
}

export class WorkspaceDrawerController {
  constructor(doc, win, { api, composer, onNotify, onOpenSearch } = {}) {
    this.doc = doc;
    this.win = win;
    this.api = api;
    this.composer = composer;
    this.onNotify = onNotify;
    this.activeTab = 'prompts';
    this.mainEl = doc.querySelector?.('.studio-main') || null;
    this.bottomEl = doc.querySelector?.('.studio-bottom') || null;
    this.topbarEl = doc.querySelector?.('.studio-topbar') || null;
    this.sidebarEl = doc.getElementById?.('sidebar') || null;
    this.body = doc.querySelector?.('.studio-body') || null;
    this.drawer = doc.getElementById?.('wsDrawer') || null;
    this.resizer = doc.getElementById?.('wsDrawerResizer') || null;
    this.backdrop = doc.getElementById?.('wsDrawerBackdrop') || null;
    this.feedEl = doc.getElementById?.('feed') || null;
    this.toggleBtn = doc.getElementById?.('promptNavBtn') || null;
    this.rollbackOverlay = doc.getElementById?.('wsRollbackOverlay') || null;
    this.rollbackPathEl = doc.getElementById?.('wsRollbackPath') || null;
    this._rollbackPath = '';
    this._prevFocus = null;
    this._previewFocus = null;
    this._previewMax = false;
    this._loadedKey = '';
    this._wsAvailable = null;
    this._activityTimer = null;
    this._resizeState = null;
    this._resizeRaf = 0;
    this._resizePending = false;
    this._savedWidth = this._readSavedWidth();
    this._appliedWidth = this._savedWidth || 0;
    this._wasWide = this.isWide();

    const insertPrompt = (text) => {
      this.composer?.insertTextAtCursor(text);
      this.composer?.focus();
    };
    this.fileTree = new FileTreeController(doc, doc.getElementById?.('wsFileTree'), {
      api,
      onOpenFile: (path) => this.openFile(path),
      onOpenSearch: () => onOpenSearch?.(),
    });
    this.codeViewer = new CodeViewerController(
      doc,
      doc.getElementById?.('wsCodeViewer'),
      {
        api,
        onQuote: (ref) => insertPrompt(ref),
        onSendToAgent: (text) => insertPrompt(text),
        onPreviewPath: (path) => this.openPreviewPath(path),
      },
    );
    this.preview = new ArtifactPreviewController(
      doc,
      doc.getElementById?.('wsArtifactPreview'),
      {
        api,
        drawer: this,
        onQuote: (ref) => insertPrompt(ref),
        onSendToAgent: (text) => insertPrompt(text),
        onOpenFile: (path) => this.openFile(path),
        onOpenPreviewPath: (path) => this.openPreviewPath(path),
        onNotify: (msg) => onNotify?.(msg),
      },
    );
    this.changes = new ChangesPanelController(
      doc,
      doc.getElementById?.('wsPaneChanges'),
      {
        api,
        onOpenFile: (path) => this.openFile(path),
        onPreviewFile: (path) => this.openPreviewPath(path),
        onPromptAgent: (text) => insertPrompt(text),
        onConfirmRollback: (path) => this.openRollbackConfirm(path),
      },
    );
    this._applyInitialDockState();
    this._bind();
  }

  isWide() {
    const width = Number(this.win?.innerWidth || 0);
    if (width > 0) {
      return width >= WIDE_MIN_WIDTH;
    }
    return Boolean(this.win?.matchMedia?.('(min-width: 1680px)')?.matches);
  }

  isOverlayOpen() {
    return Boolean(
      !this.isWide() && this.body?.classList.contains('ws-drawer-open'),
    );
  }

  isDockedOpen() {
    return Boolean(
      this.isWide() && !this.body?.classList.contains('ws-drawer-closed'),
    );
  }

  isOpen() {
    return this.isWide() ? this.isDockedOpen() : this.isOverlayOpen();
  }

  shellState() {
    if (this.isWide()) {
      return this.isDockedOpen() ? 'docked' : 'closed';
    }
    return this.isOverlayOpen() ? 'overlay' : 'closed';
  }

  isPreviewMaximized() {
    return Boolean(this._previewMax);
  }

  setPreviewMax(on, { restoreFocus = true } = {}) {
    const want =
      Boolean(on) &&
      this.activeTab === 'preview' &&
      this.isOpen() &&
      Boolean(this.preview?.state);
    if (want === this._previewMax) {
      return;
    }
    if (want) {
      this._previewFocus = this.doc.activeElement || null;
    }
    this._previewMax = want;
    this.mainEl?.classList.toggle('ws-preview-max', want);
    this.drawer?.classList.toggle('ws-preview-max', want);
    this.preview?.setMaximized(want);
    this._syncChrome();
    if (want) {
      this.preview?.focusMaxButton();
    } else if (restoreFocus) {
      const prev = this._previewFocus;
      this._previewFocus = null;
      const inDrawer = this.drawer?.contains
        ? this.drawer.contains(prev)
        : true;
      if (
        prev &&
        typeof prev.focus === 'function' &&
        prev.isConnected !== false &&
        inDrawer
      ) {
        prev.focus();
      } else {
        this.preview?.focusMaxButton();
      }
    } else {
      this._previewFocus = null;
    }
  }

  hasWorkspace() {
    return this._wsAvailable === true;
  }

  prepareFileSearch() {
    if (this._wsAvailable === false) {
      return false;
    }
    if (this._wsAvailable === null) {
      this._ensureMeta();
    }
    return true;
  }

  _ensureMeta() {
    if (this._wsAvailable !== null || !this.api?.meta) {
      return;
    }
    const tk = this.api.threadKey || '';
    void Promise.resolve(this.api.meta()).then((m) => {
      if (m && (this.api.threadKey || '') === tk) {
        this._wsAvailable = Boolean(m.available);
      }
    }).catch(() => {});
  }

  isRollbackOpen() {
    return Boolean(
      this.rollbackOverlay &&
        !this.rollbackOverlay.classList.contains('hidden'),
    );
  }

  _readSavedWidth() {
    const raw = readText(STORAGE_KEYS.drawerWidth, '');
    if (!raw || !/^\d{3,4}$/.test(raw.trim())) {
      return 0;
    }
    return Number(raw.trim());
  }

  currentDrawerWidth() {
    const vw = Number(this.win?.innerWidth || 0);
    const base = this._appliedWidth || this._savedWidth || defaultDrawerWidth(vw);
    return clampDrawerWidth(base, vw);
  }

  _applySavedWidth() {
    if (this._savedWidth) {
      this._applyWidth(this._savedWidth);
    } else {
      this._syncResizerAria(this.currentDrawerWidth());
    }
  }

  _applyWidth(rawWidth) {
    const vw = Number(this.win?.innerWidth || 0);
    const width = clampDrawerWidth(rawWidth, vw);
    this._appliedWidth = width;
    this.mainEl?.style?.setProperty?.('--ws-drawer-w', width + 'px');
    this._syncResizerAria(width);
    if (this._resizeState) {
      this._resizeState.width = width;
    }
    return width;
  }

  _resetWidth() {
    this._appliedWidth = 0;
    this._savedWidth = 0;
    this.mainEl?.style?.removeProperty?.('--ws-drawer-w');
    writeText(STORAGE_KEYS.drawerWidth, '');
    this._syncResizerAria(this.currentDrawerWidth());
  }

  _syncResizerAria(width) {
    if (!this.resizer) {
      return;
    }
    const vw = Number(this.win?.innerWidth || 0);
    const max = Math.max(
      DRAWER_MIN_WIDTH,
      Math.min(DRAWER_MAX_WIDTH, vw - DRAWER_FEED_MIN),
    );
    this.resizer.setAttribute('aria-valuenow', String(width));
    this.resizer.setAttribute('aria-valuemin', String(DRAWER_MIN_WIDTH));
    this.resizer.setAttribute('aria-valuemax', String(max));
  }

  _applyInitialDockState() {
    if (!this.body) {
      return;
    }
    const closed = readText(STORAGE_KEYS.drawerClosed, '0') === '1';
    this.body.classList.toggle('ws-drawer-closed', closed);
    this.body.classList.toggle('prompt-nav-closed', closed);
    this._applySavedWidth();
    this._syncChrome();
  }

  _syncChrome() {
    const wide = this.isWide();
    const expanded = wide
      ? !this.body?.classList.contains('ws-drawer-closed')
      : Boolean(this.body?.classList.contains('ws-drawer-open'));
    this.toggleBtn?.classList.toggle('active', expanded);
    this.toggleBtn?.setAttribute('aria-expanded', String(expanded));
    const navBtn = this.doc.getElementById?.('promptNavBtn');
    navBtn?.classList.toggle('active', expanded && this.activeTab === 'prompts');
    navBtn?.setAttribute('aria-expanded', String(expanded));
    this.drawer?.classList.toggle('is-open', !wide && expanded);
    if (this.backdrop) {
      this.backdrop.classList.toggle('hidden', !(!wide && expanded));
    }
    const modalPreview = (!wide && expanded) || this._previewMax;
    if (this.feedEl) {
      this.feedEl.inert = modalPreview;
    }
    if (this.bottomEl) {
      this.bottomEl.inert = this._previewMax;
    }
    if (this.sidebarEl) {
      this.sidebarEl.inert = this._previewMax;
    }
    if (this.topbarEl) {
      this.topbarEl.inert = this._previewMax;
    }
  }

  _activateTab(tab) {
    const next = VALID_TABS.has(tab) ? tab : 'prompts';
    const prev = this.activeTab;
    if (prev === 'preview' && next !== 'preview') {
      if (this._previewMax) {
        this.setPreviewMax(false, { restoreFocus: false });
      }
      this.preview.suspend();
    }
    this.activeTab = next;
    const tabs = this.drawer?.querySelectorAll?.('[data-ws-tab]') || [];
    for (const btn of tabs) {
      const on = btn.getAttribute('data-ws-tab') === next;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    }
    const panes = {
      prompts: this.doc.getElementById?.('wsPanePrompts'),
      changes: this.doc.getElementById?.('wsPaneChanges'),
      files: this.doc.getElementById?.('wsPaneFiles'),
      preview: this.doc.getElementById?.('wsPanePreview'),
    };
    for (const [name, pane] of Object.entries(panes)) {
      pane?.classList.toggle('hidden', name !== next);
    }
    if (next === 'preview') {
      this.preview.resume();
      this._ensureMeta();
    } else if (next === 'changes') {
      this._wsAvailable = Boolean(this.changes.status?.available ?? this._wsAvailable);
      void this.changes.refresh().then(() => {
        if (this.changes.status) {
          this._wsAvailable = this.changes.status.available !== false;
        }
      });
    } else if (next === 'prompts') {
      this._ensureMeta();
    } else if (next === 'files') {
      const key = this.api?.threadKey || '';
      if (this._loadedKey !== key) {
        this._loadedKey = key;
        void this.fileTree.loadRoot().then(() => {
          if (this.fileTree.meta) {
            this._wsAvailable = Boolean(this.fileTree.meta.available);
          }
        });
      }
    }
  }

  openTab(tab = 'prompts', { focus = false } = {}) {
    if (!this.body) {
      return;
    }
    if (this.isWide()) {
      this.body.classList.remove('ws-drawer-closed', 'prompt-nav-closed');
      writeText(STORAGE_KEYS.drawerClosed, '0');
    } else if (!this.body.classList.contains('ws-drawer-open')) {
      this._prevFocus = this.doc.activeElement || null;
      this.body.classList.add('ws-drawer-open');
    }
    this._activateTab(tab);
    this._syncChrome();
    if (focus) {
      const btnId = {
        prompts: 'wsTabPrompts',
        changes: 'wsTabChanges',
        files: 'wsTabFiles',
        preview: 'wsTabPreview',
      }[this.activeTab];
      this.doc.getElementById?.(btnId)?.focus?.();
    }
  }

  toggle(tab = 'prompts') {
    if (!this.body) {
      return;
    }
    if (this._previewMax) {
      this.setPreviewMax(false, { restoreFocus: false });
    }
    if (this.isWide()) {
      const closed = this.body.classList.contains('ws-drawer-closed');
      if (!closed && this.activeTab === tab) {
        this.body.classList.add('ws-drawer-closed', 'prompt-nav-closed');
        writeText(STORAGE_KEYS.drawerClosed, '1');
        this.preview.suspend();
        this._syncChrome();
        return;
      }
      this.openTab(tab);
      return;
    }
    if (
      this.body.classList.contains('ws-drawer-open') &&
      this.activeTab === tab
    ) {
      this.closeOverlay();
      return;
    }
    this.openTab(tab);
  }

  closeOverlay({ restoreFocus = true } = {}) {
    if (this.isRollbackOpen()) {
      this._closeRollback(restoreFocus);
      return;
    }
    if (this._previewMax) {
      this.setPreviewMax(false, { restoreFocus: false });
    }
    if (!this.body?.classList.contains('ws-drawer-open')) {
      return;
    }
    this.body.classList.remove('ws-drawer-open', 'prompt-nav-open');
    this.drawer?.classList.remove('is-open');
    this.preview.suspend();
    this._syncChrome();
    if (restoreFocus) {
      const prev = this._prevFocus;
      this._prevFocus = null;
      if (prev && typeof prev.focus === 'function' && prev.isConnected !== false) {
        prev.focus();
      } else {
        this.composer?.focus();
      }
    }
  }

  setThread(tk) {
    if (this._activityTimer) {
      clearTimeout(this._activityTimer);
      this._activityTimer = null;
    }
    if (this._previewMax) {
      this.setPreviewMax(false, { restoreFocus: false });
    }
    this.api?.setThread(tk);
    this._loadedKey = '';
    this._wsAvailable = null;
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.preview.clear();
    const open = this.isWide() ? this.isDockedOpen() : this.isOverlayOpen();
    if (open && this.activeTab === 'changes') {
      void this.changes.refresh();
    } else if (open && this.activeTab === 'files') {
      this._loadedKey = String(tk || '');
      void this.fileTree.loadRoot().then(() => {
        if (this.fileTree.meta) {
          this._wsAvailable = Boolean(this.fileTree.meta.available);
        }
      });
    }
  }

  resetForLogout() {
    this._endResize({ persist: false });
    if (this._previewMax) {
      this.setPreviewMax(false, { restoreFocus: false });
    }
    if (this.isRollbackOpen()) {
      this._closeRollback(false);
    }
    if (this._activityTimer) {
      clearTimeout(this._activityTimer);
      this._activityTimer = null;
    }
    this.body?.classList.remove('ws-drawer-open', 'prompt-nav-open');
    this.body?.classList.add('ws-drawer-closed');
    this.drawer?.classList.remove('is-open');
    this.api?.setThread('');
    this._loadedKey = '';
    this._wsAvailable = null;
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.preview.clear();
    this._activateTab('prompts');
    this._syncChrome();
  }

  openFile(path, { line = 1, endLine = 0 } = {}) {
    if (!path) {
      return;
    }
    if (isImagePath(path)) {
      this.openPreviewPath(path);
      return;
    }
    this.openTab('files');
    this.fileTree.setActivePath(path);
    void this.codeViewer.openPath(path, { line, endLine });
  }

  openPreviewPath(path) {
    if (!path) {
      return;
    }
    this.openTab('preview');
    return this.preview.openPath(path);
  }

  openSnippet({ name = 'snippet.txt', lang = '', text = '' } = {}) {
    this.openTab('preview');
    this.preview.openSnippet({ name, lang, text });
  }

  openAttachment(att) {
    if (!att?.url) {
      return;
    }
    this.openTab('preview');
    this.preview.openAttachment(att);
  }

  onTurnActivity() {
    if (this._activityTimer) {
      clearTimeout(this._activityTimer);
    }
    this._activityTimer = setTimeout(() => {
      this._activityTimer = null;
      const open = this.isWide() ? this.isDockedOpen() : this.isOverlayOpen();
      if (!open || this.doc.visibilityState === 'hidden') {
        return;
      }
      if (this.activeTab === 'changes') {
        this.api?.invalidate();
        void this.changes.refresh();
      } else if (this.activeTab === 'preview') {
        void this.preview.refreshActive({ fromWrite: true });
      }
    }, 3000);
  }

  _setAppInert(on) {
    const appEl = this.doc.getElementById?.('appView');
    if (!appEl) {
      return;
    }
    if (on) {
      this._appInertPrev = Boolean(appEl.inert);
      appEl.inert = true;
    } else {
      appEl.inert = Boolean(this._appInertPrev);
      this._appInertPrev = false;
    }
  }

  openRollbackConfirm(path) {
    this._rollbackPath = String(path || '');
    if (this.rollbackPathEl) {
      this.rollbackPathEl.textContent = this._rollbackPath;
    }
    this._rollbackFocus = this.doc.activeElement || null;
    this.rollbackOverlay?.classList.remove('hidden');
    this._setAppInert(true);
    this.doc.getElementById?.('wsRollbackConfirmBtn')?.focus?.();
  }

  _closeRollback(restoreFocus = true) {
    if (this.isRollbackOpen()) {
      this.rollbackOverlay?.classList.add('hidden');
      this._setAppInert(false);
    }
    if (restoreFocus) {
      this._rollbackFocus?.focus?.();
    }
    this._rollbackFocus = null;
  }

  _trapRollbackTab(ev) {
    const cancel = this.doc.getElementById?.('wsRollbackCancelBtn');
    const confirm = this.doc.getElementById?.('wsRollbackConfirmBtn');
    const items = [cancel, confirm].filter(Boolean);
    if (!items.length) {
      return;
    }
    ev.preventDefault();
    const cur = this.doc.activeElement;
    const idx = items.indexOf(cur);
    const step = ev.shiftKey ? -1 : 1;
    const next = idx < 0 ? 0 : (idx + step + items.length) % items.length;
    items[next]?.focus?.();
  }

  confirmRollback() {
    const path = this._rollbackPath;
    this._closeRollback(false);
    if (!path) {
      return;
    }
    this.composer?.insertTextAtCursor(
      '请将 `' + path + '` 的未提交改动回滚到 HEAD，执行前先确认没有需要保留的修改。',
    );
    this.composer?.focus();
  }

  _onResizeStart(ev) {
    if (
      (ev.button !== undefined && ev.button !== 0) ||
      !this.isWide() ||
      !this.isDockedOpen() ||
      this._previewMax
    ) {
      return;
    }
    ev.preventDefault?.();
    const startW = this.currentDrawerWidth();
    this._resizeState = {
      pointerId: ev.pointerId ?? 1,
      startX: Number(ev.clientX) || 0,
      startW,
      width: startW,
    };
    try {
      this.resizer?.setPointerCapture?.(this._resizeState.pointerId);
    } catch {
      // Synthetic events without an active pointer still drag via window.
    }
    this.doc.body?.classList.add('ws-resizing');
  }

  _onResizeMove(ev) {
    const rs = this._resizeState;
    if (!rs || (ev.pointerId !== undefined && ev.pointerId !== rs.pointerId)) {
      return;
    }
    const next = rs.startW + (rs.startX - (Number(ev.clientX) || 0));
    rs.width = clampDrawerWidth(next, Number(this.win?.innerWidth || 0));
    if (this._resizePending) {
      return;
    }
    this._resizePending = true;
    const host = this.win || globalThis;
    const raf = host.requestAnimationFrame
      ? (fn) => host.requestAnimationFrame(fn)
      : (fn) => setTimeout(fn, 16);
    const rafId = raf(() => {
      this._resizePending = false;
      this._resizeRaf = 0;
      if (this._resizeState) {
        this._applyWidth(this._resizeState.width);
      }
    });
    if (this._resizePending) {
      this._resizeRaf = rafId;
    }
  }

  _endResize({ persist = true } = {}) {
    const rs = this._resizeState;
    if (!rs) {
      return;
    }
    this._resizeState = null;
    if (this._resizePending) {
      const host = this.win || globalThis;
      if (this._resizeRaf) {
        if (host.cancelAnimationFrame) {
          host.cancelAnimationFrame(this._resizeRaf);
        } else {
          clearTimeout(this._resizeRaf);
        }
      }
      this._resizeRaf = 0;
      this._resizePending = false;
    }
    try {
      if (this.resizer?.hasPointerCapture?.(rs.pointerId)) {
        this.resizer.releasePointerCapture(rs.pointerId);
      }
    } catch {
      // Pointer may already be released.
    }
    this.doc.body?.classList.remove('ws-resizing');
    const width = this._applyWidth(rs.width);
    if (persist) {
      this._savedWidth = width;
      writeText(STORAGE_KEYS.drawerWidth, String(width));
    }
  }

  _onResizeKey(ev) {
    if (!this.isWide() || !this.isDockedOpen() || this._previewMax) {
      return;
    }
    const step = ev.shiftKey ? 64 : 16;
    let next = this.currentDrawerWidth();
    if (ev.key === 'ArrowLeft') {
      next += step;
    } else if (ev.key === 'ArrowRight') {
      next -= step;
    } else if (ev.key === 'Home') {
      next = DRAWER_MIN_WIDTH;
    } else if (ev.key === 'End') {
      next = DRAWER_MAX_WIDTH;
    } else {
      return;
    }
    ev.preventDefault?.();
    const width = this._applyWidth(next);
    this._savedWidth = width;
    writeText(STORAGE_KEYS.drawerWidth, String(width));
  }

  _onWindowResize() {
    const wide = this.isWide();
    if (wide !== this._wasWide) {
      this._wasWide = wide;
      this._endResize({ persist: false });
      if (this._previewMax) {
        this.setPreviewMax(false, { restoreFocus: false });
      }
      if (wide && this.body?.classList.contains('ws-drawer-open')) {
        this.body.classList.remove('ws-drawer-open', 'prompt-nav-open');
        this.body.classList.remove('ws-drawer-closed', 'prompt-nav-closed');
      }
      if (!this.isOpen()) {
        this.preview.suspend();
      }
      this._syncChrome();
    }
    if (wide && this._appliedWidth) {
      this._applyWidth(this._appliedWidth);
    }
  }

  _trapMaxFocus(ev) {
    if (!this._previewMax || ev.key !== 'Tab' || !this.drawer) {
      return;
    }
    const isHidden = (el) => {
      let cur = el;
      while (cur && cur !== this.drawer.parentNode) {
        if (
          cur.hidden ||
          cur.classList?.contains('hidden') ||
          cur.style?.display === 'none'
        ) {
          return true;
        }
        cur = cur.parentNode;
      }
      return false;
    };
    const seen = new Set();
    const focusables = [];
    const collect = (el) => {
      for (const child of el.children || []) {
        const tag = String(child.tagName || '').toUpperCase();
        const tabAttr = child.getAttribute?.('tabindex');
        const focusable =
          ((tag === 'BUTTON' || tag === 'SELECT' || tag === 'INPUT' || tag === 'A') &&
            !child.disabled &&
            tabAttr !== '-1') ||
          tabAttr === '0';
        if (
          focusable &&
          child.id !== 'wsDrawerResizer' &&
          !isHidden(child) &&
          !seen.has(child)
        ) {
          seen.add(child);
          focusables.push(child);
        }
        collect(child);
      }
    };
    collect(this.drawer);
    if (!focusables.length) {
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = this.doc.activeElement;
    const inList = focusables.includes(active);
    if (ev.shiftKey && (!inList || active === first)) {
      ev.preventDefault?.();
      last.focus?.();
    } else if (!ev.shiftKey && (!inList || active === last)) {
      ev.preventDefault?.();
      first.focus?.();
    }
  }

  _bind() {
    this.drawer?.addEventListener?.('click', (ev) => {
      const tabBtn = ev.target?.closest?.('[data-ws-tab]');
      if (tabBtn) {
        this._activateTab(tabBtn.getAttribute('data-ws-tab'));
        return;
      }
      if (ev.target?.closest?.('#wsDrawerCloseBtn')) {
        if (this.isWide()) {
          this.toggle(this.activeTab);
        } else {
          this.closeOverlay();
        }
      }
    });
    this.drawer?.addEventListener?.('keydown', (ev) => this._trapMaxFocus(ev));
    this.backdrop?.addEventListener?.('mousedown', () => {
      this.closeOverlay();
    });
    this.resizer?.addEventListener?.('pointerdown', (ev) => this._onResizeStart(ev));
    this.resizer?.addEventListener?.('lostpointercapture', () => this._endResize());
    this.resizer?.addEventListener?.('keydown', (ev) => this._onResizeKey(ev));
    this.resizer?.addEventListener?.('dblclick', () => this._resetWidth());
    this.win?.addEventListener?.('pointermove', (ev) => this._onResizeMove(ev));
    this.win?.addEventListener?.('pointerup', () => this._endResize());
    this.win?.addEventListener?.('pointercancel', () => this._endResize());
    this.win?.addEventListener?.('blur', () => this._endResize());
    this.win?.addEventListener?.('resize', () => this._onWindowResize());
    this.doc
      .getElementById?.('wsRollbackCancelBtn')
      ?.addEventListener?.('click', () => this._closeRollback());
    this.doc
      .getElementById?.('wsRollbackConfirmBtn')
      ?.addEventListener?.('click', () => this.confirmRollback());
    this.rollbackOverlay?.addEventListener?.('mousedown', (ev) => {
      if (ev.target === this.rollbackOverlay) {
        this._closeRollback();
      }
    });
    this.rollbackOverlay?.addEventListener?.('keydown', (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation?.();
        this._closeRollback();
      } else if (ev.key === 'Tab') {
        this._trapRollbackTab(ev);
      }
    });
  }
}
