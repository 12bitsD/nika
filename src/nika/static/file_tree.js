export class FileTreeController {
  constructor(doc, root, { api, onOpenFile, onOpenSearch, onRefresh } = {}) {
    this.doc = doc;
    this.root = root;
    this.api = api;
    this.onOpenFile = onOpenFile;
    this.onOpenSearch = onOpenSearch;
    this.onRefresh = onRefresh;
    this.cache = new Map();
    this.expanded = new Set();
    this.activePath = '';
    this.meta = null;
    this._gen = 0;
    this._bind();
  }

  reset() {
    this._gen += 1;
    this.cache.clear();
    this.expanded.clear();
    this.activePath = '';
    this.meta = null;
    this.treeEl?.replaceChildren();
  }

  setActivePath(path) {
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
    if (this.meta?.available) {
      void this._expandAncestors();
    }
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
      this.expanded.clear();
    }
    const meta = await this.api?.meta();
    if (gen !== this._gen) {
      return;
    }
    this.meta = meta;
    if (meta?.available) {
      const data = await this.api?.tree('');
      if (gen !== this._gen) {
        return;
      }
      if (data?.entries) {
        this.cache.set('', data.entries);
      }
    }
    this._renderAll();
  }

  async refresh() {
    await this.loadRoot({ refresh: true });
    this.onRefresh?.();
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

  _renderAll() {
    if (!this.root) {
      return;
    }
    const head = this.doc.createElement('div');
    head.className = 'ft-head';
    const title = this.doc.createElement('span');
    title.className = 'ft-title';
    title.textContent = this.meta?.root_name || this.meta?.workspace || '工作区';
    title.title = this.meta?.workspace || '';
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
    head.append(title, searchBtn, refreshBtn);

    this.treeEl = this.doc.createElement('div');
    this.treeEl.className = 'ft-tree';
    this.treeEl.setAttribute('role', 'tree');
    this.treeEl.setAttribute('aria-label', '工作区文件树');
    this.root.replaceChildren(head, this.treeEl);
    this._renderTree();
  }

  _renderTree() {
    if (!this.treeEl) {
      return;
    }
    this.treeEl.replaceChildren();
    if (!this.meta?.available) {
      const hint = this.doc.createElement('div');
      hint.className = 'ws-empty';
      hint.textContent =
        '当前会话未绑定工作区，可在输入框用 /ws <仓库名> 指定。';
      this.treeEl.appendChild(hint);
      return;
    }
    this._appendLevel('', 0);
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
    } else {
      this.setActivePath(path);
      this.onOpenFile?.(path);
    }
  }

  _bind() {
    if (!this.root?.addEventListener) {
      return;
    }
    this.root.addEventListener('click', (ev) => {
      if (ev.target?.closest?.('[data-ft-search]')) {
        this.onOpenSearch?.();
        return;
      }
      if (ev.target?.closest?.('[data-ft-refresh]')) {
        void this.refresh();
        return;
      }
      this._activateRow(ev.target?.closest?.('.ft-row'));
    });
    this.root.addEventListener('keydown', (ev) => {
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
