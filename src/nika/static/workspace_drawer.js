import { ChangesPanelController } from './changes_panel.js';
import { CodeViewerController } from './code_viewer.js';
import { FileTreeController } from './file_tree.js';
import { STORAGE_KEYS, readText, writeText } from './store.js';

const WIDE_MIN_WIDTH = 1680;
const VALID_TABS = new Set(['prompts', 'changes', 'files', 'preview']);

export class WorkspaceDrawerController {
  constructor(doc, win, { api, composer, onNotify, onOpenSearch } = {}) {
    this.doc = doc;
    this.win = win;
    this.api = api;
    this.composer = composer;
    this.onNotify = onNotify;
    this.activeTab = 'prompts';
    this.body = doc.querySelector?.('.studio-body') || null;
    this.drawer = doc.getElementById?.('wsDrawer') || null;
    this.backdrop = doc.getElementById?.('wsDrawerBackdrop') || null;
    this.feedEl = doc.getElementById?.('feed') || null;
    this.toggleBtn = doc.getElementById?.('promptNavBtn') || null;
    this.rollbackOverlay = doc.getElementById?.('wsRollbackOverlay') || null;
    this.rollbackPathEl = doc.getElementById?.('wsRollbackPath') || null;
    this._rollbackPath = '';
    this._prevFocus = null;
    this._loadedKey = '';
    this._wsAvailable = null;
    this._activityTimer = null;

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
      },
    );
    this.snippetViewer = new CodeViewerController(
      doc,
      doc.getElementById?.('wsSnippetViewer'),
      {
        api: null,
        onQuote: (ref) => insertPrompt(ref),
        onSendToAgent: (text) => insertPrompt(text),
      },
    );
    this.changes = new ChangesPanelController(
      doc,
      doc.getElementById?.('wsPaneChanges'),
      {
        api,
        onOpenFile: (path) => this.openFile(path),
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

  _applyInitialDockState() {
    if (!this.body) {
      return;
    }
    const closed = readText(STORAGE_KEYS.drawerClosed, '0') === '1';
    this.body.classList.toggle('ws-drawer-closed', closed);
    this.body.classList.toggle('prompt-nav-closed', closed);
    this._syncChrome();
  }

  _syncChrome() {
    const expanded = this.isWide()
      ? !this.body?.classList.contains('ws-drawer-closed')
      : Boolean(this.body?.classList.contains('ws-drawer-open'));
    this.toggleBtn?.classList.toggle('active', expanded);
    this.toggleBtn?.setAttribute('aria-expanded', String(expanded));
    this.drawer?.classList.toggle('is-open', !this.isWide() && expanded);
    if (this.backdrop) {
      this.backdrop.classList.toggle(
        'hidden', !(!this.isWide() && expanded),
      );
    }
    if (this.feedEl) {
      this.feedEl.inert = !this.isWide() && expanded;
    }
  }

  _activateTab(tab) {
    const next = VALID_TABS.has(tab) ? tab : 'prompts';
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
    if (next === 'changes') {
      this._wsAvailable = Boolean(this.changes.status?.available ?? this._wsAvailable);
      void this.changes.refresh().then(() => {
        if (this.changes.status) {
          this._wsAvailable = this.changes.status.available !== false;
        }
      });
    } else if (next === 'prompts' || next === 'preview') {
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
    if (this.isWide()) {
      const closed = this.body.classList.contains('ws-drawer-closed');
      if (!closed && this.activeTab === tab) {
        this.body.classList.add('ws-drawer-closed', 'prompt-nav-closed');
        writeText(STORAGE_KEYS.drawerClosed, '1');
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
    if (!this.body?.classList.contains('ws-drawer-open')) {
      return;
    }
    this.body.classList.remove('ws-drawer-open', 'prompt-nav-open');
    this.drawer?.classList.remove('is-open');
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
    this.api?.setThread(tk);
    this._loadedKey = '';
    this._wsAvailable = null;
    this.fileTree.reset();
    this.changes.clear();
    this.codeViewer.clear();
    this.snippetViewer.clear();
    this.doc.getElementById?.('wsPreviewPlaceholder')?.classList.remove('hidden');
    this.doc.getElementById?.('wsSnippetViewer')?.classList.add('hidden');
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

  openFile(path, { line = 1, endLine = 0 } = {}) {
    if (!path) {
      return;
    }
    this.openTab('files');
    this.fileTree.setActivePath(path);
    void this.codeViewer.openPath(path, { line, endLine });
  }

  openSnippet({ name = 'snippet.txt', lang = '', text = '' } = {}) {
    this.openTab('preview');
    const placeholder = this.doc.getElementById?.('wsPreviewPlaceholder');
    const viewer = this.doc.getElementById?.('wsSnippetViewer');
    placeholder?.classList.add('hidden');
    viewer?.classList.remove('hidden');
    this.snippetViewer.openSnippet({ name, lang, text });
  }

  onTurnActivity() {
    if (this._activityTimer) {
      clearTimeout(this._activityTimer);
    }
    this._activityTimer = setTimeout(() => {
      this._activityTimer = null;
      const open = this.isWide() ? this.isDockedOpen() : this.isOverlayOpen();
      if (
        open &&
        this.activeTab === 'changes' &&
        this.doc.visibilityState !== 'hidden'
      ) {
        this.api?.invalidate();
        void this.changes.refresh();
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
    this.backdrop?.addEventListener?.('mousedown', () => {
      this.closeOverlay();
    });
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
