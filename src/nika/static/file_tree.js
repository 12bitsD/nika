import { isPreviewablePath } from './artifact_preview.js';

export class FileTreeController {
  constructor(doc, root, { api, onOpenFile, onOpenSearch, onRefresh, onPreviewFile, onBindWorkspace } = {}) {
    this.doc = doc;
    this.root = root;
    this.api = api;
    this.onOpenFile = onOpenFile;
    this.onOpenSearch = onOpenSearch;
    this.onBindWorkspace = onBindWorkspace;
    this.onRefresh = onRefresh;
    this.onPreviewFile = onPreviewFile;
    this.cache = new Map();
    this.expanded = new Set();
    this.activePath = '';
    this.meta = null;
    this.recentItems = [];
    this.activeDir = '';
    this.heatFor = null;
    this._sessionSig = null;
    this._gen = 0;
    this._bind();
  }

  reset() {
    this._gen += 1;
    this.cache.clear();
    this.expanded.clear();
    this.activePath = '';
    this.activeDir = '';
    this.recentItems = [];
    this.meta = null;
    this._sessionSig = null;
    this.treeEl?.replaceChildren();
    this.recentEl?.replaceChildren();
  }

  setSessionState({ recent, activeDir, heatFor, onPreviewFile } = {}) {
    if (Array.isArray(recent)) {
      this.recentItems = recent;
    }
    if (typeof activeDir === 'string') {
      this.activeDir = activeDir;
    }
    if (heatFor !== undefined) {
      this.heatFor = heatFor;
    }
    if (onPreviewFile !== undefined) {
      this.onPreviewFile = onPreviewFile;
    }
    const sig = JSON.stringify([
      this.activeDir,
      this.activePath,
      this.recentItems.map((r) => [
        r.path, r.op, r.exists !== false, r.line || 0,
      ]),
    ]);
    if (sig === this._sessionSig) {
      return;
    }
    this._sessionSig = sig;
    if (this.meta?.available) {
      this._renderHead();
      this._renderRecent();
      this._renderTree();
    }
  }

  setActivePath(path, { scroll = false } = {}) {
    this.activePath = String(path || '');
    const parts = this.activePath.split('/');
    for (let i = 1; i < parts.length; i++) {
      this.expanded.add(parts.slice(0, i).join('/'));
    }
    for (const row of this.root?.querySelectorAll?.('.ft-row') || []) {
      row.classList.toggle(
        'active', row.getAttribute('data-tree-path') === this.activePath,
      );
    }
    for (const row of this.recentEl?.querySelectorAll?.('.ft-recent-row') || []) {
      row.classList.toggle(
        'active', row.getAttribute('data-tree-path') === this.activePath,
      );
    }
    if (this.meta?.available) {
      void this._expandAncestors().then(() => {
        if (scroll) {
          this.scrollToActive();
        }
      });
    }
  }

  scrollToActive() {
    if (!this.activePath || !this.treeEl) {
      return;
    }
    const rows = this.treeEl.querySelectorAll?.('.ft-row') || [];
    for (const row of rows) {
      if (row.getAttribute('data-tree-path') === this.activePath) {
        row.scrollIntoView?.({ block: 'nearest' });
        return;
      }
    }
  }

  revealDir(dirPath) {
    const clean = String(dirPath || '').trim();
    if (!clean || !this.meta?.available) {
      return Promise.resolve();
    }
    const parts = clean.split('/');
    for (let i = 1; i <= parts.length; i++) {
      this.expanded.add(parts.slice(0, i).join('/'));
    }
    return this.invalidatePaths([clean]);
  }

  async _expandAncestors() {
    const gen = this._gen;
    const parts = this.activePath.split('/');
    for (let i = 1; i < parts.length; i++) {
      const dir = parts.slice(0, i).join('/');
      if (!this.cache.has(dir)) {
        const data = await this.api?.tree(dir);
        if (gen !== this._gen) {
          return;
        }
        if (data?.entries) {
          this.cache.set(dir, data.entries);
        }
      }
    }
    if (gen === this._gen) {
      this._renderTree();
    }
  }

  async loadRoot({ refresh = false } = {}) {
    const gen = ++this._gen;
    if (refresh) {
      this.cache.clear();
    }
    const meta = await this.api?.meta({ refresh });
    if (gen !== this._gen) {
      return;
    }
    this.meta = meta;
    if (meta?.available) {
      if (typeof meta.active_dir === 'string' && meta.active_dir && !this.activeDir) {
        this.activeDir = meta.active_dir;
      }
      const data = await this.api?.tree('');
      if (gen !== this._gen) {
        return;
      }
      if (data?.entries) {
        this.cache.set('', data.entries);
      }
    }
    this._sessionSig = null;
    this._renderAll();
  }

  async refresh() {
    await this.loadRoot({ refresh: true });
    if (this.meta?.available && this.expanded.size) {
      const gen = this._gen;
      const dirs = [...this.expanded];
      await Promise.all(dirs.map(async (dir) => {
        const data = await this.api?.tree(dir);
        if (gen === this._gen && data?.entries) {
          this.cache.set(dir, data.entries);
        }
      }));
      if (gen === this._gen) {
        this._renderTree();
      }
    }
    this.onRefresh?.();
  }

  async invalidatePaths(paths = []) {
    if (!this.meta?.available) {
      return;
    }
    const dirtyDirs = new Set(['']);
    for (const d of this.expanded) {
      dirtyDirs.add(d);
    }
    for (const raw of paths || []) {
      const parts = String(raw || '').split('/');
      for (let i = 1; i < parts.length; i++) {
        const dir = parts.slice(0, i).join('/');
        if (this.expanded.has(dir) || dir === this.activeDir) {
          dirtyDirs.add(dir);
        }
      }
      if (this.activeDir) {
        const ap = this.activeDir.split('/');
        for (let i = 1; i <= ap.length; i++) {
          this.expanded.add(ap.slice(0, i).join('/'));
          dirtyDirs.add(ap.slice(0, i).join('/'));
        }
      }
    }
    for (const dir of dirtyDirs) {
      this.cache.delete(dir);
    }
    const gen = ++this._gen;
    const wanted = ['', ...[...dirtyDirs].filter((d) => d !== '')];
    await Promise.all(wanted.map(async (dir) => {
      const data = await this.api?.tree(dir);
      if (gen === this._gen && data?.entries) {
        this.cache.set(dir, data.entries);
      }
    }));
    if (gen === this._gen) {
      this._sessionSig = null;
      this._renderHead();
      this._renderRecent();
      this._renderTree();
    }
  }

  async toggleDir(path) {
    if (this.expanded.has(path)) {
      this.expanded.delete(path);
      this._renderTree();
      return;
    }
    this.expanded.add(path);
    if (!this.cache.has(path)) {
      const gen = this._gen;
      const data = await this.api?.tree(path);
      if (gen !== this._gen) {
        return;
      }
      this.cache.set(path, data?.entries || []);
    }
    this._renderTree();
  }

  _captureView() {
    const active = this.doc.activeElement;
    const row = active?.closest?.('.ft-row, .ft-recent-row');
    return {
      scrollTop: this.root?.scrollTop || 0,
      focusPath: row?.getAttribute?.('data-tree-path') || '',
    };
  }

  _restoreView(snap) {
    if (this.root && typeof snap.scrollTop === 'number') {
      this.root.scrollTop = snap.scrollTop;
    }
    if (!snap.focusPath) {
      return;
    }
    const all = [
      ...(this.recentEl?.querySelectorAll?.('.ft-recent-row') || []),
      ...(this.treeEl?.querySelectorAll?.('.ft-row') || []),
    ];
    const hit = all.find((r) => r.getAttribute('data-tree-path') === snap.focusPath);
    hit?.focus?.({ preventScroll: true });
  }

  _renderHead() {
    if (!this.headEl) {
      return;
    }
    this.headEl.replaceChildren();
    const titleWrap = this.doc.createElement('div');
    titleWrap.className = 'ft-title-wrap';
    const titleRow = this.doc.createElement('div');
    titleRow.className = 'ft-title-row';
    const title = this.doc.createElement('span');
    title.className = 'ft-title';
    title.textContent = this.meta?.root_name || this.meta?.workspace || '工作区';
    title.title = this.meta?.workspace || '';
    titleRow.appendChild(title);
    if (this.meta?.available) {
      const srcTag = this.doc.createElement('span');
      srcTag.className = 'ft-src' + (this.meta.followed ? ' is-followed' : '');
      srcTag.textContent = this.meta.followed ? '自动跟随' : '显式绑定';
      srcTag.title = this.meta.followed
        ? '根据本会话分身读写目录自动定位项目根'
        : '由 /ws 显式指定的工作区';
      titleRow.appendChild(srcTag);
    }
    titleWrap.appendChild(titleRow);
    if (this.activeDir) {
      const crumb = this.doc.createElement('div');
      crumb.className = 'ft-crumb';
      crumb.textContent = this.activeDir;
      crumb.title = '当前活跃目录: ' + this.activeDir;
      titleWrap.appendChild(crumb);
    }
    const searchBtn = this.doc.createElement('button');
    searchBtn.type = 'button';
    searchBtn.className = 'btn subtle sm';
    searchBtn.textContent = '⌘P 搜索';
    searchBtn.setAttribute('data-ft-search', '');
    const refreshBtn = this.doc.createElement('button');
    refreshBtn.type = 'button';
    refreshBtn.className = 'icon-btn sm';
    refreshBtn.textContent = '↻';
    refreshBtn.title = '刷新文件树';
    refreshBtn.setAttribute('aria-label', '刷新文件树');
    refreshBtn.setAttribute('data-ft-refresh', '');
    this.headEl.append(titleWrap, searchBtn, refreshBtn);
  }

  _renderRecent() {
    if (!this.recentEl) {
      return;
    }
    this.recentEl.replaceChildren();
    if (!this.meta?.available || !this.recentItems.length) {
      this.recentEl.classList.add('hidden');
      return;
    }
    this.recentEl.classList.remove('hidden');
    const head = this.doc.createElement('div');
    head.className = 'ft-recent-head';
    head.textContent = '最近访问';
    this.recentEl.appendChild(head);
    for (const item of this.recentItems.slice(0, 8)) {
      const row = this.doc.createElement('div');
      row.className =
        'ft-recent-row' + (item.path === this.activePath ? ' active' : '') +
        (item.exists === false ? ' is-deleted' : '');
      row.setAttribute('data-tree-path', item.path);
      row.setAttribute('tabindex', '0');
      row.title = item.path;
      const dot = this.doc.createElement('span');
      dot.className = 'ft-heat-dot ' + (item.op === 'write' ? 'is-write' : 'is-read');
      const name = this.doc.createElement('span');
      name.className = 'ft-recent-name';
      name.textContent = item.name || item.path.split('/').pop() || item.path;
      row.append(dot, name);
      if (item.exists === false) {
        const del = this.doc.createElement('span');
        del.className = 'ft-tag muted';
        del.textContent = '已删除';
        row.appendChild(del);
      } else {
        const opTag = this.doc.createElement('span');
        opTag.className = 'ft-tag ' + (item.op === 'write' ? 'ft-write' : 'muted');
        opTag.textContent = item.op === 'write' ? '写' : '读';
        row.appendChild(opTag);
        const specs = item.specialists || [];
        if (specs.length) {
          const sp = this.doc.createElement('span');
          sp.className = 'ft-spec';
          sp.textContent = specs[specs.length - 1];
          row.appendChild(sp);
        }
        if (isPreviewablePath(item.path) && this.onPreviewFile) {
          const pv = this.doc.createElement('button');
          pv.type = 'button';
          pv.className = 'ft-preview-btn';
          pv.textContent = '预览';
          pv.setAttribute('data-ft-preview', item.path);
          row.appendChild(pv);
        }
      }
      this.recentEl.appendChild(row);
    }
  }

  _renderAll() {
    if (!this.root) {
      return;
    }
    this.headEl = this.doc.createElement('div');
    this.headEl.className = 'ft-head';
    this.recentEl = this.doc.createElement('div');
    this.recentEl.className = 'ft-recent hidden';
    this.treeEl = this.doc.createElement('div');
    this.treeEl.className = 'ft-tree';
    this.treeEl.setAttribute('role', 'tree');
    this.treeEl.setAttribute('aria-label', '工作区文件树');
    this._renderHead();
    this._renderRecent();
    this.root.replaceChildren(this.headEl, this.recentEl, this.treeEl);
    this._renderTree();
  }

  _renderTree() {
    if (!this.treeEl) {
      return;
    }
    const snap = this._captureView();
    this.treeEl.replaceChildren();
    if (!this.meta?.available) {
      const hint = this.doc.createElement('div');
      hint.className = 'ws-empty';
      hint.textContent =
        '当前会话未绑定工作区，可搜索文件夹绑定（/ws），或随分身读写自动定位项目。';
      if (this.onBindWorkspace) {
        const btn = this.doc.createElement('button');
        btn.type = 'button';
        btn.className = 'btn subtle sm ft-bind-btn';
        btn.setAttribute('data-ft-bind-ws', '');
        btn.textContent = '选择工作区';
        hint.appendChild(btn);
      }
      this.treeEl.appendChild(hint);
      return;
    }
    this._appendLevel('', 0);
    this._restoreView(snap);
  }

  _appendLevel(dirPath, depth) {
    const entries = this.cache.get(dirPath) || [];
    if (!entries.length && depth === 0) {
      const empty = this.doc.createElement('div');
      empty.className = 'ws-empty';
      empty.textContent = '工作区暂无可显示的文件。';
      this.treeEl.appendChild(empty);
      return;
    }
    for (const entry of entries) {
      const isDir = entry.kind === 'dir';
      const row = this.doc.createElement('div');
      row.className = 'ft-row' + (entry.path === this.activePath ? ' active' : '');
      row.setAttribute('role', 'treeitem');
      row.setAttribute('tabindex', '0');
      row.setAttribute('data-tree-path', entry.path);
      row.setAttribute('data-tree-kind', entry.kind);
      row.style.paddingLeft = String(8 + depth * 14) + 'px';
      if (isDir) {
        row.setAttribute(
          'aria-expanded', this.expanded.has(entry.path) ? 'true' : 'false',
        );
      }
      const caret = this.doc.createElement('span');
      caret.className = 'ft-caret';
      caret.textContent = isDir
        ? (this.expanded.has(entry.path) ? '▾' : '▸')
        : '·';
      const label = this.doc.createElement('span');
      label.className = 'ft-name';
      label.textContent = entry.name;
      row.append(caret, label);
      const heat = this.heatFor ? this.heatFor(entry.path) : '';
      if (!isDir && heat) {
        const dot = this.doc.createElement('span');
        dot.className = 'ft-heat-dot ' + (heat === 'write' ? 'is-write' : 'is-read');
        dot.title = heat === 'write' ? '本会话已修改' : '本会话已读取';
        row.appendChild(dot);
      }
      if (entry.too_large) {
        const tag = this.doc.createElement('span');
        tag.className = 'ft-tag muted';
        tag.textContent = '>2M';
        row.appendChild(tag);
      }
      this.treeEl.appendChild(row);
      if (isDir && this.expanded.has(entry.path)) {
        this._appendLevel(entry.path, depth + 1);
      }
    }
  }

  _rows() {
    return Array.from(this.treeEl?.querySelectorAll?.('.ft-row') || []);
  }

  _activateRow(row) {
    if (!row) {
      return;
    }
    const path = row.getAttribute('data-tree-path');
    if (row.getAttribute('data-tree-kind') === 'dir') {
      void this.toggleDir(path);
    } else if (path) {
      this.setActivePath(path);
      this.onOpenFile?.(path);
    }
  }

  _bind() {
    if (!this.root?.addEventListener) {
      return;
    }
    this.root.addEventListener('click', (ev) => {
      if (ev.target?.closest?.('[data-ft-bind-ws]')) {
        this.onBindWorkspace?.();
        return;
      }
      if (ev.target?.closest?.('[data-ft-search]')) {
        this.onOpenSearch?.();
        return;
      }
      if (ev.target?.closest?.('[data-ft-refresh]')) {
        void this.refresh();
        return;
      }
      const pv = ev.target?.closest?.('[data-ft-preview]');
      if (pv) {
        this.onPreviewFile?.(pv.getAttribute('data-ft-preview'));
        return;
      }
      this._activateRow(ev.target?.closest?.('.ft-row, .ft-recent-row'));
    });
    this.root.addEventListener('keydown', (ev) => {
      const recentRow = ev.target?.closest?.('.ft-recent-row');
      if (recentRow && (ev.key === 'Enter' || ev.key === ' ')) {
        ev.preventDefault();
        this._activateRow(recentRow);
        return;
      }
      const rows = this._rows();
      const cur = ev.target?.closest?.('.ft-row');
      const idx = rows.indexOf(cur);
      if (ev.key === 'ArrowDown' && idx >= 0) {
        ev.preventDefault();
        rows[Math.min(rows.length - 1, idx + 1)]?.focus?.();
      } else if (ev.key === 'ArrowUp' && idx >= 0) {
        ev.preventDefault();
        rows[Math.max(0, idx - 1)]?.focus?.();
      } else if (ev.key === 'Enter' && cur) {
        ev.preventDefault();
        this._activateRow(cur);
      } else if ((ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') && cur) {
        const path = cur.getAttribute('data-tree-path');
        if (cur.getAttribute('data-tree-kind') === 'dir') {
          ev.preventDefault();
          if (ev.key === 'ArrowRight' && !this.expanded.has(path)) {
            void this.toggleDir(path);
          } else if (ev.key === 'ArrowLeft' && this.expanded.has(path)) {
            void this.toggleDir(path);
          }
        }
      }
    });
  }
}
