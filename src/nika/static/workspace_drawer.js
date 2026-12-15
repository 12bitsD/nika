import {
  ArtifactPreviewController,
  isImagePath,
  isPreviewablePath,
} from './artifact_preview.js';
import { ChangesPanelController } from './changes_panel.js';
import { DiffAnnotationStore } from './diff_annotations.js';
import { CodeViewerController } from './code_viewer.js';
import { FileTreeController } from './file_tree.js';
import { STORAGE_KEYS, readText, writeText } from './store.js';
import {
  SessionActivityTracker,
  extractToolFileRefs,
} from './workspace_activity.js';

const WIDE_MIN_WIDTH = 1680;
const SPLIT_MIN_WIDTH = 1280;
const DRAWER_MIN_WIDTH = 320;
const DRAWER_MAX_WIDTH = 960;
const DRAWER_FEED_MIN = 480;
const VALID_TABS = new Set(['prompts', 'changes', 'files', 'preview']);
const DOC_ARTIFACT_RE = /\.(?:html?|md|markdown|svg)$/i;


function isDocArtifactPath(path) {
  return DOC_ARTIFACT_RE.test(String(path || ''));
}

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
  constructor(
    doc,
    win,
    { api, composer, onNotify, onOpenSearch, onFocusWorkspace } = {},
  ) {
    this.doc = doc;
    this.win = win;
    this.api = api;
    this.composer = composer;
    this.onNotify = onNotify;
    this.onFocusWorkspace = onFocusWorkspace;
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
    this.toggleDot = doc.getElementById?.('wsToggleDot') || null;
    this.pinBtn = doc.getElementById?.('wsDrawerPinBtn') || null;
    this.changesBadge = doc.getElementById?.('wsChangesBadge') || null;
    this.previewDot = doc.getElementById?.('wsPreviewDot') || null;
    this.mobileBar = doc.getElementById?.('mWsBar') || null;
    this.mobileBarText = doc.getElementById?.('mWsBarText') || null;
    this.tracker = new SessionActivityTracker();
    this._splitPinned = false;
    this._userPinnedFile = false;
    this._lastRefreshAt = 0;
    this._changeCount = 0;
    this._dirty = { changes: false, files: false, preview: false, paths: new Set() };
    this.rollbackOverlay = doc.getElementById?.('wsRollbackOverlay') || null;
    this.rollbackPathEl = doc.getElementById?.('wsRollbackPath') || null;
    this._rollbackPath = '';
    this._prevFocus = null;
    this._previewFocus = null;
    this._previewMax = false;
    this._loadedKey = '';
    this._wsAvailable = null;
    this._wsFollowed = false;
    this._wsWorkspace = '';
    this._cardWorktree = null;
    this._browseMode = 'auto';
    this._browseModeByThread = new Map();
    this._turnArtifacts = new Map();
    this.annotations = new DiffAnnotationStore();
    this.onTurnArtifacts = null;
    this.browseBar = null;
    this._metaInflight = null;
    this._metaProbeTimer = null;
    this._metaFetchedAt = 0;
    this._activityTimer = null;
    this._activityRaf = 0;
    this._lastNotifiedPath = null;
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
      onPreviewFile: (path, opt) => this.openPreviewPath(path, opt),
      onBindWorkspace: () => this.onFocusWorkspace?.(),
    });
    this.codeViewer = new CodeViewerController(
      doc,
      doc.getElementById?.('wsCodeViewer'),
      {
        api,
        onQuote: (ref) => insertPrompt(ref),
        onSendToAgent: (text) => insertPrompt(text),
        onPreviewPath: (path, opt) => this.openPreviewPath(path, opt),
        onBindWorkspace: () => this.onFocusWorkspace?.(),
        onOpenDiff: (path) => this.openDiffInChanges(path),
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
        onOpenPreviewPath: (path, opt) => this.openPreviewPath(path, opt),
        onNotify: (msg) => onNotify?.(msg),
      },
    );
    this.changes = new ChangesPanelController(
      doc,
      doc.getElementById?.('wsPaneChanges'),
      {
        api,
        onOpenFile: (path) => this.openFile(path),
        onPreviewFile: (path, opt) => this.openPreviewPath(path, opt),
        onPromptAgent: (text) => insertPrompt(text),
        onConfirmRollback: (path) => this.openRollbackConfirm(path),
        onSummary: (sum) => this._syncBadges(sum),
        checkPaths: () => this.tracker.knownPaths(100),
        onBindWorkspace: () => this.onFocusWorkspace?.(),
        annotations: this.annotations,
        getScopeKey: () =>
          String(this.api?.threadKey || '') +
          '\0' +
          String(this.api?.browseTarget || this._wsWorkspace || ''),
        onSendAnnotations: (text) => insertPrompt(text),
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

  canSplit() {
    const width = Number(this.win?.innerWidth || 0);
    return !this.isWide() && width >= SPLIT_MIN_WIDTH;
  }

  isSplitOpen() {
    return Boolean(
      this.canSplit() &&
        this._splitPinned &&
        this.body?.classList.contains('ws-drawer-open'),
    );
  }

  toggleSplit(force) {
    if (!this.canSplit() || !this.isOverlayOpen()) {
      return;
    }
    this._splitPinned =
      typeof force === 'boolean' ? force : !this._splitPinned;
    this.body?.classList.toggle('ws-drawer-split', this._splitPinned);
    this._syncChrome();
    if (this._splitPinned) {
      this._applySavedWidth();
    }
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

  _ensureMeta({ force = false, reload = true } = {}) {
    if (!this.api?.meta) {
      return;
    }
    if (!force && this._wsAvailable === true) {
      return;
    }
    const now = Date.now();
    if (
      !force &&
      this._wsAvailable !== null &&
      now - this._metaFetchedAt < 2000
    ) {
      return;
    }
    this._metaFetchedAt = now;
    void this._refreshMeta({ force, reload });
  }

  _refreshMeta({ force = false, reload = true } = {}) {
    const tk = this.api?.threadKey || '';
    if (!tk || !this.api?.meta) {
      return Promise.resolve(null);
    }
    if (this._metaInflight) {
      return this._metaInflight;
    }
    if (force) {
      this.api.invalidate?.();
    }
    const req = Promise.resolve(this.api.meta({ refresh: force }))
      .then((m) => {
        if (m && (this.api?.threadKey || '') === tk) {
          this.applyWorkspaceMeta(m, { reload });
        }
        return m;
      })
      .catch(() => null)
      .finally(() => {
        if (this._metaInflight === req) {
          this._metaInflight = null;
        }
      });
    this._metaInflight = req;
    return req;
  }

  _shouldProbeMeta() {
    return this._wsAvailable !== true || Boolean(this._wsFollowed);
  }

  _scheduleMetaProbe(delayMs = 300, { immediate = false } = {}) {
    if (!this._shouldProbeMeta()) {
      return;
    }
    if (this._metaProbeTimer) {
      if (!immediate) {
        return;
      }
      clearTimeout(this._metaProbeTimer);
    }
    this._metaProbeTimer = setTimeout(() => {
      this._metaProbeTimer = null;
      if (this._shouldProbeMeta()) {
        this._metaFetchedAt = Date.now();
        void this._refreshMeta({ force: true });
      }
    }, delayMs);
  }

  _syncPreviewEmpty() {
    const btn = this.doc.getElementById?.('wsPreviewBindBtn');
    if (!btn) {
      return;
    }
    const show = this._wsAvailable === false && !this.preview?.state;
    btn.classList.toggle('hidden', !show);
  }

  _ensureBrowseBar() {
    if (this.browseBar || !this.drawer || !this.doc?.createElement) {
      return this.browseBar;
    }
    const bar = this.doc.createElement('div');
    bar.id = 'wsBrowseBar';
    bar.className = 'ws-browse-bar hidden';
    const anchor = this.doc.getElementById?.('wsPanePrompts');
    if (anchor?.parentNode === this.drawer) {
      this.drawer.insertBefore(bar, anchor);
    } else {
      this.drawer.appendChild?.(bar);
    }
    this.browseBar = bar;
    return bar;
  }

  _syncBrowseBar() {
    const wt = this._cardWorktree;
    const bar = this._ensureBrowseBar();
    if (!bar) {
      return;
    }
    if (!wt && this._browseMode === 'auto') {
      bar.classList.add('hidden');
      bar.replaceChildren();
      return;
    }
    bar.classList.remove('hidden');
    bar.replaceChildren();
    const label = this.doc.createElement('span');
    label.className = 'muted ws-browse-label';
    label.textContent = '浏览目标';
    const mkBtn = (mode, text, active) => {
      const b = this.doc.createElement('button');
      b.type = 'button';
      b.className = 'btn subtle sm ws-browse-btn' + (active ? ' active' : '');
      b.setAttribute('data-ws-browse', mode);
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
      b.textContent = text;
      return b;
    };
    const inWorktree = this._browseMode === 'worktree' && Boolean(wt);
    bar.append(
      label,
      mkBtn('main', '主仓', !inWorktree),
      mkBtn(
        'worktree',
        wt ? '副本 · ' + (wt.name || 'worktree') : '副本（未创建）',
        inWorktree,
      ),
    );
    if (inWorktree) {
      const note = this.doc.createElement('span');
      note.className = 'chg-chip ws-browse-badge';
      note.textContent = '只读副本视图';
      const reset = mkBtn('auto', '恢复自动跟随', false);
      bar.append(note, reset);
    }
  }

  setBrowseMode(mode) {
    const tk = this.api?.threadKey || '';
    if (mode === 'worktree' && !this._cardWorktree?.path) {
      return;
    }
    const next = mode === 'worktree' ? 'worktree' : mode === 'main' ? 'main' : 'auto';
    this._browseMode = next;
    if (next === 'auto') {
      this._browseModeByThread.delete(tk);
      this.api?.setBrowseTarget?.('');
    } else if (next === 'worktree') {
      this._browseModeByThread.set(tk, 'worktree');
      this.api?.setBrowseTarget?.(this._cardWorktree.path);
    } else {
      this._browseModeByThread.set(tk, 'main');
      this.api?.setBrowseTarget?.('');
    }
    this._reloadBrowseTarget();
  }

  _reloadBrowseTarget() {
    if (this._metaProbeTimer) {
      clearTimeout(this._metaProbeTimer);
      this._metaProbeTimer = null;
    }
    this._metaFetchedAt = 0;
    this.api?.invalidate();
    this._loadedKey = '';
    this._wsAvailable = null;
    this._wsFollowed = false;
    this._wsWorkspace = '';
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.preview.clear();
    this._syncBrowseBar();
    if (this.isOpen() && this.activeTab === 'files') {
      this._loadedKey = String(this.api?.threadKey || '');
      void this.fileTree.loadRoot({ refresh: true }).then(() => {
        this.applyWorkspaceMeta(this.fileTree.meta, { reload: false });
        this._syncActivityUi();
      });
      return;
    }
    if (this.isOpen() && this.activeTab === 'changes') {
      void this.changes.refresh({ force: true });
    }
    this._ensureMeta({ force: true, reload: false });
  }

  applyWorkspaceMeta(m, { reload = true } = {}) {
    if (!m) {
      return;
    }
    if (m.worktree && typeof m.worktree === 'object') {
      this._cardWorktree = m.worktree.available ? m.worktree : null;
    }
    const browsingWorktree =
      m.browse_target === 'worktree' ||
      (this._browseMode === 'worktree' && Boolean(this._cardWorktree));
    this._syncBrowseBar();
    const available = Boolean(m.available);
    const nextWs = available ? String(m.workspace || '') : '';
    const becameAvailable = !this._wsAvailable && available;
    const rootChanged = available && nextWs !== this._wsWorkspace;
    this._wsAvailable = available;
    this._wsFollowed =
      available && Boolean(m.followed) && !browsingWorktree;
    this._wsWorkspace = nextWs;
    if (!browsingWorktree) {
      this.composer?.setFollowedWorkspace?.(this._wsFollowed ? nextWs : '');
    }
    this._syncPreviewEmpty();
    if (reload && (becameAvailable || rootChanged)) {
      this._loadedKey = '';
      if (!this.isOpen()) {
        return;
      }
      if (this.activeTab === 'files') {
        this._loadedKey = String(this.api?.threadKey || '');
        void this.fileTree.loadRoot({ refresh: true }).then(() => {
          this._syncActivityUi();
        });
      } else if (this.activeTab === 'changes') {
        void this.changes.refresh({ force: true }).then(() => {
          this._syncActivityUi();
        });
      } else if (this.activeTab === 'preview' && this.preview?.state) {
        this._dirty.preview = true;
        this._scheduleFlush(0);
      }
    }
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
    const split = this.isSplitOpen();
    if (!wide && !this.canSplit() && this._splitPinned) {
      this._splitPinned = false;
    }
    this.body?.classList.toggle('ws-drawer-split', split);
    this.toggleBtn?.classList.toggle('active', expanded);
    this.toggleBtn?.setAttribute('aria-expanded', String(expanded));
    const navBtn = this.doc.getElementById?.('promptNavBtn');
    navBtn?.classList.toggle('active', expanded && this.activeTab === 'prompts');
    navBtn?.setAttribute('aria-expanded', String(expanded));
    this.drawer?.classList.toggle('is-open', !wide && expanded);
    if (this.pinBtn) {
      this.pinBtn.classList.toggle('hidden', wide || !this.canSplit());
      this.pinBtn.classList.toggle('active', split);
      this.pinBtn.setAttribute('aria-pressed', String(split));
    }
    const modalOverlay = !wide && expanded && !split;
    if (this.backdrop) {
      this.backdrop.classList.toggle('hidden', !modalOverlay);
    }
    const modalPreview = modalOverlay || this._previewMax;
    if (this.feedEl) {
      this.feedEl.inert = modalPreview;
    }
    const chromeInert = modalOverlay || this._previewMax;
    if (this.bottomEl) {
      this.bottomEl.inert = chromeInert;
    }
    if (this.sidebarEl) {
      this.sidebarEl.inert = chromeInert;
    }
    if (this.topbarEl) {
      this.topbarEl.inert = chromeInert;
    }
    this._syncToggleIndicator(expanded);
  }

  _syncBadges(sum = null) {
    if (sum) {
      this._changeCount = Number(sum.changeCount) || 0;
    }
    if (this.changesBadge) {
      const n = this._changeCount;
      this.changesBadge.textContent = n > 99 ? '99+' : String(n);
      this.changesBadge.classList.toggle('hidden', n <= 0);
    }
    this._syncToggleIndicator(this.isOpen());
  }

  _syncToggleIndicator(expanded) {
    const unread = this.tracker.unread();
    const show = !expanded && (unread.writes > 0 || this._changeCount > 0);
    if (this.toggleDot) {
      this.toggleDot.classList.toggle('hidden', !show);
      this.toggleDot.classList.toggle('is-write', unread.writes > 0);
    }
    if (this.mobileBar) {
      const dir = this.tracker.activeDirectory();
      const recent = this.tracker.recentFiles(1);
      const has = Boolean(dir || recent.length || this._changeCount > 0);
      this.mobileBar.classList.toggle('hidden', !has || expanded);
      if (has && this.mobileBarText) {
        const parts = [];
        if (dir) {
          parts.push(dir);
        }
        if (this._changeCount > 0) {
          parts.push('改动 ' + String(this._changeCount));
        } else if (recent.length) {
          parts.push(recent[0].name);
        }
        this.mobileBarText.textContent = parts.join(' · ');
      }
    }
  }

  _syncActivityUi() {
    const recent = this.tracker.recentFiles(8);
    const activeDir = this.tracker.activeDirectory();
    this.fileTree.setSessionState({
      recent,
      activeDir,
      heatFor: (p) => this.tracker.heatFor(p),
    });
    this._syncToggleIndicator(this.isOpen());
    if (this.activeTab === 'files' && this.isOpen()) {
      this.tracker.markSeen();
      if (!this._userPinnedFile && !this.codeViewer.state) {
        const latestWrite = recent.find(
          (r) => r.op === 'write' && r.exists !== false && !isImagePath(r.path),
        );
        if (latestWrite) {
          this._userPinnedFile = true;
          this.fileTree.setActivePath(latestWrite.path, { scroll: true });
          void this.codeViewer.openPath(latestWrite.path, {
            line: latestWrite.line || 1,
          });
          this._notifyActiveFile(latestWrite.path);
        }
      }
    }
  }

  _scheduleActivitySync() {
    if (this._activityRaf) {
      return;
    }
    const raf =
      globalThis.requestAnimationFrame || ((fn) => setTimeout(fn, 16));
    this._activityRaf = raf(() => {
      this._activityRaf = 0;
      this._syncActivityUi();
    });
  }

  _cancelActivitySync() {
    if (!this._activityRaf) {
      return;
    }
    const cancel = globalThis.cancelAnimationFrame || ((id) => clearTimeout(id));
    cancel(this._activityRaf);
    this._activityRaf = 0;
  }

  _notifyActiveFile(path) {
    const next = String(path || '');
    if (this._lastNotifiedPath === next) {
      return;
    }
    this._lastNotifiedPath = next;
    const cards = this.feedEl?.querySelectorAll?.('.tool-card') || [];
    for (const card of cards) {
      const hit = Boolean(path) && card.getAttribute?.('data-tool-path') === path;
      if (card.classList.contains('is-ws-active') !== hit) {
        card.classList.toggle('is-ws-active', hit);
      }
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
      btn.setAttribute('tabindex', on ? '0' : '-1');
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
    if (next === 'files' || next === 'changes') {
      this.tracker.markSeen();
    }
    if (next === 'preview') {
      this.previewDot?.classList.add('hidden');
      this.preview.resume();
      this._ensureMeta();
    } else if (next === 'changes') {
      this._ensureMeta({ reload: false });
      void this.changes.refresh().then(() => {
        if (this.changes.status && this._wsAvailable === null) {
          this._wsAvailable = this.changes.status.available !== false;
          this._syncPreviewEmpty();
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
            this.applyWorkspaceMeta(this.fileTree.meta, { reload: false });
          }
        });
      }
      this._syncActivityUi();
      if (this._dirty.files || this._dirty.changes) {
        this._scheduleFlush(0);
      }
    }
    this._syncChrome();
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
    this._splitPinned = false;
    this.body.classList.remove(
      'ws-drawer-open', 'prompt-nav-open', 'ws-drawer-split',
    );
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
    this._cancelActivitySync();
    this._lastNotifiedPath = null;
    if (this._metaProbeTimer) {
      clearTimeout(this._metaProbeTimer);
      this._metaProbeTimer = null;
    }
    this._metaInflight = null;
    this._metaFetchedAt = 0;
    if (this._activityTimer) {
      clearTimeout(this._activityTimer);
      this._activityTimer = null;
    }
    if (this._previewMax) {
      this.setPreviewMax(false, { restoreFocus: false });
    }
    const key = String(tk || '');
    this._browseMode = this._browseModeByThread.get(key) || 'auto';
    if (this._browseMode === 'worktree') {
      this._browseMode = 'auto';
    }
    this.api?.setBrowseTarget?.('');
    this._cardWorktree = null;
    this._syncBrowseBar();
    this._turnArtifacts.clear();
    this.api?.setThread(tk);
    this.tracker.setThread(tk);
    this._userPinnedFile = false;
    this._changeCount = 0;
    this._dirty = { changes: false, files: false, preview: false, paths: new Set() };
    this._loadedKey = '';
    this._wsAvailable = null;
    this._wsFollowed = false;
    this._wsWorkspace = '';
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.preview.clear();
    this.previewDot?.classList.add('hidden');
    this._syncBadges({ changeCount: 0 });
    this._notifyActiveFile('');
    this._syncActivityUi();
    const open = this.isWide() ? this.isDockedOpen() : this.isOverlayOpen();
    this._syncPreviewEmpty();
    const tabLoadsSelf =
      open && (this.activeTab === 'files' || this.activeTab === 'changes');
    this._ensureMeta({ reload: !tabLoadsSelf });
    if (open && this.activeTab === 'changes') {
      void this.changes.refresh();
    } else if (open && this.activeTab === 'files') {
      this._loadedKey = String(tk || '');
      void this.fileTree.loadRoot().then(() => {
        if (this.fileTree.meta) {
          this.applyWorkspaceMeta(this.fileTree.meta, { reload: false });
        }
      });
    }
  }

  resetForLogout() {
    this._cancelActivitySync();
    this._lastNotifiedPath = null;
    if (this._metaProbeTimer) {
      clearTimeout(this._metaProbeTimer);
      this._metaProbeTimer = null;
    }
    this._metaInflight = null;
    this._metaFetchedAt = 0;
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
    this._splitPinned = false;
    this.tracker.clear();
    this._userPinnedFile = false;
    this._changeCount = 0;
    this._dirty = { changes: false, files: false, preview: false, paths: new Set() };
    this.body?.classList.remove(
      'ws-drawer-open', 'prompt-nav-open', 'ws-drawer-split',
    );
    this.body?.classList.add('ws-drawer-closed');
    this.drawer?.classList.remove('is-open');
    this.api?.setBrowseTarget?.('');
    this.api?.setThread('');
    this._browseModeByThread.clear();
    this._turnArtifacts.clear();
    this.annotations.clearAll();
    this._browseMode = 'auto';
    this._cardWorktree = null;
    this._syncBrowseBar();
    this._loadedKey = '';
    this._wsAvailable = null;
    this._wsFollowed = false;
    this._wsWorkspace = '';
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.preview.clear();
    this._syncBadges({ changeCount: 0 });
    this.previewDot?.classList.add('hidden');
    this._notifyActiveFile('');
    this._activateTab('prompts');
    this._syncChrome();
  }

  openFile(path, { line = 1, endLine = 0, expect = '', target = '' } = {}) {
    if (!path) {
      return;
    }
    this._userPinnedFile = true;
    if (isImagePath(path)) {
      this._openWithOptionalSplit('preview');
      void this.preview.openPath(path, { target });
      return;
    }
    this._openWithOptionalSplit('files');
    if (!target) {
      this.fileTree.setActivePath(path, { scroll: true });
    }
    void this.codeViewer.openPath(path, { line, endLine, expect, target });
    this._notifyActiveFile(path);
  }

  _openWithOptionalSplit(tab) {
    if (!this.isWide() && this.canSplit() && !this.isOverlayOpen()) {
      this._splitPinned = true;
      this.openTab(tab);
      this._applySavedWidth();
      return;
    }
    this.openTab(tab);
  }

  openDiffInChanges(path) {
    this.openTab('changes');
    void this.changes.refresh().then(() => this.changes.openDiff(path));
  }

  openPreviewPath(path, { anchor = '', target = '' } = {}) {
    if (!path) {
      return;
    }
    this.openTab('preview');
    return this.preview.openPath(path, { anchor, target });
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

  onStepTools(payload, meta = {}) {
    const { wrote, refs } = this.tracker.recordStep(payload, {
      specialist: meta.specialist || 'main',
    });
    if (!refs.length && !wrote) {
      return;
    }
    if (this._wsAvailable !== true || (this._wsFollowed && wrote)) {
      this._scheduleMetaProbe(300);
    }
    const mutating = wrote || refs.some((r) => r.op === 'bash');
    const taskId = String(meta.taskId || '');
    let previewWrite = false;
    for (const ref of refs) {
      if (!ref.path) {
        continue;
      }
      if (mutating) {
        this._dirty.paths.add(ref.path);
      }
      if (ref.op === 'write') {
        this.codeViewer.markExternalChange(ref.path);
        if (isPreviewablePath(ref.path)) {
          previewWrite = true;
        }

      }
    }
    const seq = Math.max(0, Number(meta.seq) || 0);
    if (taskId && seq > 0) {
      for (const tool of payload.tools || []) {
        if (
          !tool ||
          tool.done !== true ||
          tool.is_error ||
          !['write', 'edit', 'batch_edit'].includes(String(tool.name || ''))
        ) {
          continue;
        }
        for (const ref of extractToolFileRefs(tool)) {
          if (ref.op !== 'write' || !ref.path || !isDocArtifactPath(ref.path)) {
            continue;
          }
          let bucket = this._turnArtifacts.get(taskId);
          if (!bucket) {
            bucket = { paths: new Set(), minSeq: seq };
            this._turnArtifacts.set(taskId, bucket);
            while (this._turnArtifacts.size > 32) {
              this._turnArtifacts.delete(this._turnArtifacts.keys().next().value);
            }
          }
          bucket.minSeq = Math.min(bucket.minSeq, seq);
          bucket.paths.add(ref.path);
        }
      }
    }
    if (mutating) {
      this._dirty.changes = true;
      this._dirty.files = true;
    }
    if (previewWrite) {
      this._dirty.preview = true;
      if (this.activeTab !== 'preview') {
        this.previewDot?.classList.remove('hidden');
      }
    }
    this._scheduleActivitySync();
    if (mutating) {
      const idleMs = Date.now() - this._lastRefreshAt;
      this._scheduleFlush(idleMs > 2000 ? 0 : 400);
    }
  }

  async _emitTurnArtifacts(taskId) {
    const bucket = taskId ? this._turnArtifacts.get(taskId) : null;
    if (
      !bucket ||
      !bucket.paths?.size ||
      !bucket.minSeq ||
      !this.api?.touched
    ) {
      return;
    }
    this._turnArtifacts.delete(taskId);
    const tk = this.api.threadKey || '';
    if (this._metaInflight) {
      await this._metaInflight;
    }
    let data = null;
    try {
      data = await this.api.touched(
        Math.max(0, bucket.minSeq - 1),
        [...bucket.paths].slice(0, 20),
      );
    } catch {
      return;
    }
    if ((this.api?.threadKey || '') !== tk) {
      return;
    }
    const seen = new Set();
    const paths = [];
    for (const f of data?.files || []) {
      const p = String(f?.path || '');
      const wrote =
        Number(f?.ops?.write || 0) + Number(f?.ops?.edit || 0);
      const inTurn = Number(f?.last_seq || 0) >= bucket.minSeq;
      if (
        f?.exists !== false &&
        isDocArtifactPath(p) &&
        wrote > 0 &&
        inTurn &&
        !seen.has(p)
      ) {
        seen.add(p);
        paths.push(p);
      }
    }
    if (paths.length) {
      this.onTurnArtifacts?.(taskId, paths);
    }
  }

  onTurnSettled(taskId = '') {
    this._cancelActivitySync();
    void this._emitTurnArtifacts(String(taskId || ''));
    this._syncActivityUi();
    this.api?.invalidate();
    if (
      this._wsAvailable !== true ||
      (this._wsFollowed && (this._dirty.changes || this._dirty.files))
    ) {
      this._scheduleMetaProbe(0, { immediate: true });
    }
    if (
      this._dirty.changes ||
      this._dirty.files ||
      this._dirty.preview ||
      this.tracker.recentFiles(1).length
    ) {
      this._scheduleFlush(150, { settled: true });
    }
  }

  onWorkspaceChanged() {
    if (this._browseMode === 'worktree' && this._cardWorktree?.path) {
      this._reloadBrowseTarget();
      return;
    }
    if (this._metaProbeTimer) {
      clearTimeout(this._metaProbeTimer);
      this._metaProbeTimer = null;
    }
    this._metaFetchedAt = 0;
    this.api?.invalidate();
    this._loadedKey = '';
    this._wsAvailable = null;
    this._wsFollowed = false;
    this._wsWorkspace = '';
    this._changeCount = 0;
    this._dirty = { changes: false, files: false, preview: false, paths: new Set() };
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    if (this.isOpen() && this.activeTab === 'files') {
      this._loadedKey = String(this.api?.threadKey || '');
      void this.fileTree.loadRoot({ refresh: true }).then(() => {
        this.applyWorkspaceMeta(this.fileTree.meta, { reload: false });
        this._syncActivityUi();
      });
    } else {
      if (this.isOpen() && this.activeTab === 'changes') {
        void this.changes.refresh({ force: true });
      }
      this._ensureMeta({ force: true });
    }
  }

  onTurnActivity() {
    this._dirty.changes = true;
    this._dirty.preview = true;
    this._scheduleFlush(3000);
  }

  _scheduleFlush(delayMs = 400, { settled = false } = {}) {
    if (this._activityTimer) {
      if (!settled || delayMs >= 150) {
        return;
      }
      clearTimeout(this._activityTimer);
    }
    this._activityTimer = setTimeout(() => {
      this._activityTimer = null;
      this._flushActivity({ settled });
    }, delayMs);
  }

  _flushActivity({ settled = false } = {}) {
    const open = this.isOpen();
    if (!open || this.doc.visibilityState === 'hidden') {
      return;
    }
    this._lastRefreshAt = Date.now();
    const wantChanges = this._dirty.changes;
    const wantFiles = this._dirty.files;
    const wantPreview = this._dirty.preview;
    const paths = [...this._dirty.paths];
    this._dirty.changes = false;
    this._dirty.files = false;
    this._dirty.preview = false;
    this._dirty.paths.clear();
    if (this._wsAvailable !== true) {
      this._metaFetchedAt = Date.now();
      void this._refreshMeta({ force: true });
    }
    if (this.activeTab === 'changes' && (wantChanges || settled)) {
      this.api?.invalidate();
      void this.changes.refresh().then(() => {
        this._syncActivityUi();
      });
    } else if (this.activeTab === 'files') {
      if (wantFiles || settled || this.fileTree.meta?.available !== true) {
        if (this.fileTree.meta?.available === true) {
          void this.fileTree.invalidatePaths(paths);
        } else {
          this._loadedKey = String(this.api?.threadKey || '');
          void this.fileTree.loadRoot({ refresh: true }).then(() => {
            this.applyWorkspaceMeta(this.fileTree.meta, { reload: false });
            this._syncActivityUi();
          });
        }
      }
      if (wantChanges || settled) {
        void this.changes.refresh().then((data) => {
          if (data !== null) {
            this.tracker.mergeTouched(this.changes._lastTouched);
          }
          this._syncActivityUi();
        });
      }
    } else if (this.activeTab === 'preview' && wantPreview) {
      void this.preview.refreshActive({ fromWrite: true });
    }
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
      (!this.isDockedOpen() && !this.isSplitOpen()) ||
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
    if ((!this.isDockedOpen() && !this.isSplitOpen()) || this._previewMax) {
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
    if (!this.canSplit() && this._splitPinned) {
      this._splitPinned = false;
      this.body?.classList.remove('ws-drawer-split');
      if (!wide) {
        this._syncChrome();
      }
    }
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
    const trapOverlay =
      !this.isWide() && this.isOverlayOpen() && !this.isSplitOpen();
    if ((!this._previewMax && !trapOverlay) || ev.key !== 'Tab' || !this.drawer) {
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
      const browseBtn = ev.target?.closest?.('[data-ws-browse]');
      if (browseBtn) {
        this.setBrowseMode(browseBtn.getAttribute('data-ws-browse') || 'auto');
        return;
      }
      if (ev.target?.closest?.('[data-ws-bind-ws]')) {
        this.onFocusWorkspace?.();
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
    this.drawer?.addEventListener?.('keydown', (ev) => {
      const tabBtn = ev.target?.closest?.('[data-ws-tab]');
      if (
        tabBtn &&
        ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(ev.key)
      ) {
        ev.preventDefault?.();
        const order = ['prompts', 'changes', 'files', 'preview'];
        const ids = {
          prompts: 'wsTabPrompts',
          changes: 'wsTabChanges',
          files: 'wsTabFiles',
          preview: 'wsTabPreview',
        };
        const cur = order.indexOf(tabBtn.getAttribute('data-ws-tab'));
        let next = cur;
        if (ev.key === 'Home') {
          next = 0;
        } else if (ev.key === 'End') {
          next = order.length - 1;
        } else {
          const step = ev.key === 'ArrowRight' ? 1 : -1;
          next = (cur + step + order.length) % order.length;
        }
        const name = order[Math.max(0, next)];
        this._activateTab(name);
        this.doc.getElementById?.(ids[name])?.focus?.();
        return;
      }
      this._trapMaxFocus(ev);
    });
    this.pinBtn?.addEventListener?.('click', () => this.toggleSplit());
    this.mobileBar?.addEventListener?.('click', () => {
      this.openTab(this._changeCount > 0 ? 'changes' : 'files');
    });
    this.backdrop?.addEventListener?.('click', () => {
      this.closeOverlay();
    });
    this.doc.addEventListener?.('visibilitychange', () => {
      if (
        this.doc.visibilityState !== 'hidden' &&
        (this._dirty.changes || this._dirty.files || this._dirty.preview)
      ) {
        this._scheduleFlush(0);
      }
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
