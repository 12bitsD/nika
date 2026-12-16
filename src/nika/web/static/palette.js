import { isImeComposing } from './controls.js';
import {
  SEARCH_CATEGORIES,
  buildFilePaletteItems,
  filterHitsByCategory,
} from './palette_items.js';
import { isSlashQuery, matchSlashEntries } from './slash_skills.js';
import { appendHighlightedText } from './find_bar.js';
import { AGENTS, SOURCES, THEMES } from './store.js';

export const SEARCH_DEBOUNCE_MS = 180;

const PLACEHOLDERS = {
  files: '搜索当前工作区文件… (Enter 侧栏打开 · Tab 引用路径)',
  sessions: '搜索会话…',
  theme: '选择界面主题…',
  agent: '选择执行分身…',
  model: '切换当前分身模型…',
  source: '按来源筛选会话…',
  search: '搜索消息、附件产物、审批与报错… (Tab 切分类 · Esc 返回)',
  workspace: '搜索并绑定工作区文件夹… (Enter 绑定 · Esc 关闭)',
  root: '搜索会话或命令…',
};

export class CommandPalette {
  constructor(doc, els, actions) {
    this.doc = doc;
    this.els = els;
    this.actions = actions;
    this.mode = 'root';
    this.items = [];
    this.index = 0;
    this.slashMatches = [];
    this.slashIndex = 0;
    this.previousFocus = null;
    this.builders = {
      theme: () => this.themeItems(),
      agent: () => this.agentItems(),
      model: () => this.modelItems(),
      source: () => this.sourceItems(),
      sessions: () => this.actions.sessionItems(),
      search: () => this.searchItems(),
      workspace: () => this.workspaceItems(),
      root: () => this.rootItems(),
    };
    this._modelCache = [];
    this._modelSeq = 0;
    this._fileCache = [];
    this._fileSeq = 0;
    this._filesLoaded = false;
    this._searchSeq = 0;
    this._searchAbort = null;
    this._searchItems = [];
    this._searchQuery = '';
    this._wsSeq = 0;
    this._wsAbort = null;
    this._wsItems = [];
    this.searchCategory = 'all';
    this.includeArchived = false;
    this._searchTimer = null;
    this._composing = false;
    this.els.searchTabs =
      els.searchTabs || doc.getElementById?.('paletteSearchTabs') || null;
    this.bindSearchInput();
  }

  bindSearchInput() {
    const input = this.els.input;
    if (!input?.addEventListener) {
      return;
    }
    input.addEventListener('compositionstart', () => {
      this._composing = true;
    });
    input.addEventListener('compositionend', () => {
      this._composing = false;
      if (this.mode === 'search') {
        this.scheduleSearch(0);
      }
    });
    input.addEventListener('input', (e) => {
      this._composing = isImeComposing(e);
      if (this.mode === 'search') {
        this.scheduleSearch(this._composing ? -1 : SEARCH_DEBOUNCE_MS);
      }
    });
  }

  scheduleSearch(delay = SEARCH_DEBOUNCE_MS) {
    if (this._searchTimer !== null) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    if (delay < 0 || this._composing) {
      return;
    }
    this._searchTimer = setTimeout(() => {
      this._searchTimer = null;
      if (this.isOpen() && this.mode === 'search' && !this._composing) {
        void this.searchGlobal(this.els.input.value);
      }
    }, delay);
  }

  renderSearchTabs() {
    const host = this.els.searchTabs;
    if (!host) {
      return;
    }
    if (this.mode !== 'search') {
      host.classList.add('hidden');
      return;
    }
    host.classList.remove('hidden');
    host.textContent = '';
    for (const cat of SEARCH_CATEGORIES) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className =
        'palette-search-tab' +
        (this.searchCategory === cat.id ? ' active' : '');
      btn.setAttribute('role', 'tab');
      btn.setAttribute(
        'aria-selected',
        this.searchCategory === cat.id ? 'true' : 'false',
      );
      btn.dataset.category = cat.id;
      btn.textContent = cat.label;
      btn.onclick = () => this.setSearchCategory(cat.id);
      host.appendChild(btn);
    }
  }

  setSearchCategory(category) {
    const next = SEARCH_CATEGORIES.some((c) => c.id === category)
      ? category
      : 'all';
    if (next === this.searchCategory && this._searchQuery) {
      return;
    }
    this.searchCategory = next;
    this.index = 0;
    this.renderSearchTabs();
    if (this.els.input.value.trim()) {
      void this.searchGlobal(this.els.input.value);
    } else {
      this.render();
    }
    this.els.input.focus?.();
  }

  isOpen() {
    return !this.els.overlay.classList.contains('hidden');
  }

  open(mode = 'root', opts = {}) {
    if (!this.isOpen() || !this.previousFocus) {
      this.previousFocus = this.doc.activeElement || null;
    }
    if (mode === 'search') {
      this.resetSearch();
    }
    if (mode === 'workspace') {
      this.resetWorkspaceSearch();
    }
    const initialQuery =
      mode === 'workspace'
        ? String(typeof opts === 'string' ? opts : opts?.query || '')
        : '';
    this.mode = mode;
    this.index = 0;
    this.els.overlay.classList.remove('hidden');
    this.els.input.value = initialQuery;
    this.els.input.placeholder = PLACEHOLDERS[mode] || PLACEHOLDERS.root;
    this.render();
    this.els.input.focus();
    if (initialQuery && this.els.input.setSelectionRange) {
      this.els.input.setSelectionRange(initialQuery.length, initialQuery.length);
    }
    this.actions.onVisibilityChange?.();
    if (mode === 'workspace') {
      void this.searchWorkspaces(initialQuery);
    }
    if (mode === 'root' || mode === 'sessions') {
      this.actions.refreshThreads();
    }
    if (mode === 'files') {
      const seq = ++this._fileSeq;
      Promise.resolve(this.actions.fileItems?.() || []).then((data) => {
        if (this.mode === 'files' && seq === this._fileSeq) {
          this._fileCache = Array.isArray(data) ? data : data?.files || [];
          this._filesLoaded = true;
          this.render();
        }
      });
    }
    if (mode === 'model') {
      const seq = ++this._modelSeq;
      Promise.resolve(this.actions.modelItems?.() || []).then((items) => {
        if (this.mode === 'model' && seq === this._modelSeq) {
          this._modelCache = items;
          this.render();
        }
      });
    }
  }

  resetWorkspaceSearch() {
    this._wsSeq += 1;
    this._wsAbort?.abort();
    this._wsAbort = null;
    this._wsItems = [];
  }

  workspaceItems() {
    return this._wsItems;
  }

  async searchWorkspaces(value) {
    const q = String(value || '').trim();
    const qLower = q.toLowerCase();
    const seq = ++this._wsSeq;
    this._wsAbort?.abort();
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    this._wsAbort = controller;
    const autoItem = {
      label: '自动跟随（清除显式绑定）',
      hint: 'auto',
      serverQuery: qLower,
      run: () => {
        this.close();
        void this.actions.bindWorkspace?.('');
      },
    };
    const loadingItem = { label: q ? '正在搜索文件夹…' : '正在加载工作区目录…', hint: '', serverQuery: qLower, run: () => {} };
    this._wsItems = q ? [loadingItem, autoItem] : [autoItem, loadingItem];
    this.render();
    let data = null;
    try {
      data = await this.actions.searchWorkspaces?.(q, {
        signal: controller?.signal,
      });
    } catch (err) {
      if (err?.name === 'AbortError') {
        return;
      }
      data = null;
    }
    if (seq !== this._wsSeq || this.mode !== 'workspace' || !this.isOpen()) {
      return;
    }
    const rows = Array.isArray(data?.results) ? data.results : [];
    const items = [];
    for (const r of rows) {
      if (!r || typeof r.path !== 'string' || !r.path) {
        continue;
      }
      const target = r.path;
      const name = r.name || target.split('/').pop() || target;
      items.push({
        label: target,
        hint: (r.is_project ? '项目目录' : '文件夹') + (name !== target ? ' · ' + name : ''),
        serverQuery: qLower,
        run: () => {
          this.close();
          void this.actions.bindWorkspace?.(target);
        },
      });
    }
    if (rows.length === 0) {
      items.push({
        label: data?.available === false ? '工作区搜索不可用' : (q ? '未找到匹配的文件夹' : '配置的工作区根目录下暂无文件夹'),
        hint: q,
        serverQuery: qLower,
        run: () => {},
      });
    } else if (data?.truncated) {
      items.push({
        label: '仅显示部分匹配目录，请细化关键词',
        hint: 'partial',
        serverQuery: qLower,
        isNotice: true,
        run: () => {},
      });
    }
    if (q) {
      items.push(autoItem);
    } else {
      items.unshift(autoItem);
    }
    this._wsItems = items;
    this.index = rows.length ? (q ? 0 : 1) : 0;
    this.render();
  }

  resetSearch() {
    this._searchSeq += 1;
    this._searchAbort?.abort();
    this._searchAbort = null;
    this._searchItems = [];
    this._searchQuery = '';
  }

  searchItems() {
    if (!this._searchQuery) {
      return [
        {
          label: '输入关键词、代码符号或报错信息…',
          hint: '全文检索',
          run: () => {},
        },
      ];
    }
    return this._searchItems;
  }

  async searchGlobal(value) {
    const q = String(value || '').trim();
    if (!q) {
      this.resetSearch();
      this.render();
      return;
    }
    if (this._composing) {
      return;
    }
    const seq = ++this._searchSeq;
    const category = this.searchCategory || 'all';
    this._searchAbort?.abort();
    const controller = new AbortController();
    this._searchAbort = controller;
    this._searchQuery = q;
    let data = null;
    try {
      data = await this.actions.searchMessages(q, {
        signal: controller.signal,
        category,
        include_archived: this.includeArchived,
      });
    } catch (err) {
      if (err?.name !== 'AbortError' && seq === this._searchSeq) {
        this._searchItems = [
          { label: '搜索失败，请稍后重试', hint: '', run: () => {} },
        ];
        this.render();
      }
      return;
    }
    if (
      seq !== this._searchSeq ||
      this.mode !== 'search' ||
      !this.isOpen() ||
      this.els.input.value.trim() !== q
    ) {
      return;
    }
    const rawHits = Array.isArray(data?.hits) ? data.hits : [];
    const hits = filterHitsByCategory(rawHits, category);
    this._searchItems = this.actions.searchItems(hits, q);
    if (!this._searchItems.length) {
      const timedOut = data?.reason === 'timeout';
      this._searchItems = [
        {
          label: timedOut
            ? '搜索超时，请输入 ≥3 个字或缩小时间/来源范围'
            : '当前分类下没有匹配结果',
          hint: timedOut ? 'timeout' : q,
          run: () => {},
        },
      ];
    } else if (data?.partial) {
      this._searchItems.push({
        label:
          data?.reason === 'timeout'
            ? '搜索超时，仅显示近期部分结果，请细化关键词'
            : '仅显示前 ' + String(hits.length || 50) + ' 条，请细化关键词',
        hint: 'partial',
        isNotice: true,
        run: () => {},
      });
    }
    const backlog = Number(data?.backlog) || 0;
    if (data?.lagging || backlog > 0) {
      this._searchItems.push({
        label: backlog > 0
          ? `索引正在追赶（积压 ${backlog} 条），最新消息可能稍有延迟`
          : '搜索索引滞后，部分新消息尚未入库',
        hint: 'lagging',
        isNotice: true,
        run: () => {},
      });
    }
    this.index = 0;
    this.render();
  }

  modelItems() {
    return this._modelCache.length
      ? this._modelCache
      : [{ label: '正在加载可用模型…', hint: '', run: () => {} }];
  }

  close() {
    if (!this.isOpen()) {
      return;
    }
    if (this._searchTimer !== null) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    this._searchSeq += 1;
    this._searchAbort?.abort();
    this._wsSeq += 1;
    this._wsAbort?.abort();
    this.els.overlay.classList.add('hidden');
    this.actions.onVisibilityChange?.();
    const prev = this.previousFocus;
    this.previousFocus = null;
    const canRestore =
      prev && typeof prev.focus === 'function' && prev.isConnected !== false;
    if (canRestore) {
      prev.focus();
    } else {
      this.actions.focusComposer?.();
    }
  }

  rootItems() {
    return [
      ...this.actions.commands(),
      ...this.actions.sessionItems(),
    ];
  }

  themeItems() {
    const current = this.actions.getContext().theme;
    return THEMES.map((t) => ({
      label: (t.id === current ? '● ' : '○ ') + t.label,
      hint: t.id + ' · ' + t.hint,
      run: () => {
        this.actions.applyTheme(t.id);
        this.close();
      },
    }));
  }

  agentItems() {
    const current = this.actions.getContext().specialist || 'main';
    return AGENTS.map((agent) => ({
      label: agent + (current === agent ? ' · 当前' : ''),
      hint: 'specialist',
      run: () => {
        this.actions.setSpecialist(agent);
        this.close();
      },
    }));
  }

  sourceItems() {
    return SOURCES.map((s) => ({
      label: s.label,
      hint: s.id || 'all',
      run: () => {
        this.actions.selectSource(s.id);
        this.open('sessions');
      },
    }));
  }

  collectItems() {
    const rawQuery = this.els.input.value.trim();
    if (this.mode === 'files') {
      if (!this._fileCache.length) {
        const label = this._filesLoaded
          ? '当前工作区暂无可搜索文件'
          : '正在加载工作区文件…';
        return [{ label, hint: '', run: () => {} }];
      }
      return buildFilePaletteItems(this._fileCache, rawQuery, {
        onOpen: (path) => {
          this.close();
          this.actions.openFile?.(path);
        },
        onQuote: (path) => {
          this.close();
          this.actions.quoteFile?.(path);
        },
      });
    }
    const builder = this.builders[this.mode] || this.builders.root;
    const query = rawQuery.toLowerCase();
    const all = builder();
    if (!query || this.mode === 'search') {
      return all;
    }
    return all.filter((it) => {
      if (it.serverQuery && it.serverQuery === query) {
        return true;
      }
      return (it.label + ' ' + it.hint).toLowerCase().includes(query);
    });
  }

  render() {
    this.renderSearchTabs();
    this.items = this.collectItems();
    const maxIdx = Math.max(0, this.items.length - 1);
    this.index = Math.max(0, Math.min(this.index, maxIdx));
    const list = this.els.list;
    list.innerHTML = '';
    if (!this.items.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'palette-section';
      empty.textContent = '没有匹配结果';
      list.appendChild(empty);
      this.els.input.removeAttribute?.('aria-activedescendant');
      return;
    }
    let lastSection = '';
    this.items.forEach((item, i) => {
      const showSection =
        item.section && item.section !== lastSection && this.mode === 'root';
      if (showSection) {
        lastSection = item.section;
        const sec = this.doc.createElement('div');
        sec.className = 'palette-section';
        sec.textContent = item.section;
        list.appendChild(sec);
      }
      list.appendChild(this.buildRow(item, i, list));
    });
    const active = list.querySelector('.palette-item.active');
    if (active) {
      this.els.input.setAttribute('aria-activedescendant', active.id);
      active.scrollIntoView?.({ block: 'nearest' });
    }
  }

  buildRow(item, i, list) {
    const row = this.doc.createElement('div');
    const active = i === this.index;
    row.id = 'pal-opt-' + String(i);
    row.className = 'palette-item' + (active ? ' active' : '');
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', active ? 'true' : 'false');
    const main = this.doc.createElement('span');
    main.className = 'item-main';
    if (item.snippet != null) {
      const title = this.doc.createElement('span');
      title.className = 'item-search-title';
      title.textContent = item.label;
      const snip = this.doc.createElement('span');
      snip.className = 'item-search-snippet';
      appendHighlightedText(
        this.doc,
        snip,
        item.snippet,
        item.hl_start,
        item.hl_end,
      );
      main.append(title, snip);
    } else {
      main.textContent = item.label;
    }
    const hint = this.doc.createElement('span');
    hint.className = 'item-hint';
    hint.textContent = item.hint || '';
    row.append(main, hint);
    row.onmouseenter = () => {
      this.index = i;
      list.querySelectorAll('.palette-item').forEach((el, j) => {
        const on = j === i;
        el.classList.toggle('active', on);
        el.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      this.els.input.setAttribute('aria-activedescendant', row.id);
    };
    row.onclick = () => {
      item.run();
    };
    return row;
  }

  handleKey(event) {
    if (isImeComposing(event)) {
      return;
    }
    const key = event.key;
    if (key === 'Tab') {
      if (event.shiftKey) {
        return;
      }
      event.preventDefault();
      if (this.mode === 'files' && this.items[this.index]?.quote) {
        this.items[this.index].quote();
        return;
      }
      if (this.mode === 'search') {
        const idx = SEARCH_CATEGORIES.findIndex(
          (c) => c.id === this.searchCategory,
        );
        const next = SEARCH_CATEGORIES[(idx + 1) % SEARCH_CATEGORIES.length];
        this.setSearchCategory(next.id);
        return;
      }
      this.els.input.focus();
    } else if (key === 'ArrowDown') {
      event.preventDefault();
      this.index = Math.min(this.index + 1, this.items.length - 1);
      this.render();
    } else if (key === 'ArrowUp') {
      event.preventDefault();
      this.index = Math.max(this.index - 1, 0);
      this.render();
    } else if (key === 'Enter') {
      event.preventDefault();
      this.items[this.index]?.run();
    } else if (key === 'Escape') {
      event.preventDefault();
      event.stopPropagation?.();
      this.backOrClose();
    }
  }

  backOrClose() {
    if (this.mode !== 'root') {
      this.open('root');
      return;
    }
    this.close();
  }

  updateSlash(value) {
    if (!isSlashQuery(value)) {
      this.hideSlash();
      return;
    }
    this.slashMatches = matchSlashEntries(
      value,
      this.actions.slashCommands(),
      this.actions.slashSkills?.() || [],
    );
    this.slashIndex = 0;
    this.renderSlash();
  }

  renderSlash() {
    const menu = this.els.slashMenu;
    const input = this.doc.getElementById('msgInput');
    if (!this.slashMatches.length) {
      this.hideSlash();
      return;
    }
    menu.innerHTML = '';
    let lastSection = '';
    let activeRow = null;
    this.slashMatches.forEach((c, i) => {
      if (c.section && c.section !== lastSection) {
        const head = this.doc.createElement('div');
        head.className = 'palette-section';
        head.textContent = c.section;
        menu.appendChild(head);
        lastSection = c.section;
      }
      const active = i === this.slashIndex;
      const row = this.doc.createElement('div');
      row.id = 'slash-opt-' + String(i);
      row.className = 'slash-item' + (active ? ' active' : '');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', active ? 'true' : 'false');
      const cmd = this.doc.createElement('span');
      cmd.className = 'cmd';
      cmd.textContent = c.cmd;
      const desc = this.doc.createElement('span');
      desc.className = 'muted';
      desc.textContent = c.desc || '';
      desc.title = c.desc || '';
      row.append(cmd, desc);
      row.onmousedown = (e) => {
        e.preventDefault();
        this.pickSlash(i);
      };
      menu.appendChild(row);
      if (active) {
        activeRow = row;
      }
    });
    menu.classList.remove('hidden');
    input?.setAttribute('aria-expanded', 'true');
    const activeId = 'slash-opt-' + String(this.slashIndex);
    input?.setAttribute('aria-activedescendant', activeId);
    activeRow?.scrollIntoView?.({ block: 'nearest' });
  }

  hideSlash() {
    this.slashMatches = [];
    this.els.slashMenu.classList.add('hidden');
    const input = this.doc.getElementById('msgInput');
    input?.setAttribute('aria-expanded', 'false');
    input?.removeAttribute?.('aria-activedescendant');
  }

  pickSlash(i) {
    const command = this.slashMatches[i];
    if (!command) {
      return;
    }
    if (command.kind === 'skill' && this.actions.fillComposer) {
      this.hideSlash();
      this.actions.fillComposer(command.cmd + ' ');
      return;
    }
    this.actions.clearComposer();
    command.run();
  }

  moveSlash(delta) {
    const count = this.slashMatches.length;
    this.slashIndex = (this.slashIndex + delta + count) % count;
    this.renderSlash();
  }

  handleSlashKey(event) {
    if (isImeComposing(event)) {
      return false;
    }
    if (!this.slashMatches.length) {
      return false;
    }
    const key = event.key;
    if (key === 'Tab' && event.shiftKey) {
      this.hideSlash();
      return false;
    }
    if (key === 'Enter' && !event.shiftKey) {
      const current = this.slashMatches[this.slashIndex];
      const value = this.doc.getElementById('msgInput')?.value?.trim();
      if (current?.kind === 'skill' && value === current.cmd) {
        this.hideSlash();
        return false;
      }
      event.preventDefault();
      this.pickSlash(this.slashIndex);
      return true;
    }
    const actions = {
      ArrowDown: () => this.moveSlash(1),
      ArrowUp: () => this.moveSlash(-1),
      Tab: () => this.pickSlash(this.slashIndex),
      Escape: () => {
        event.stopPropagation?.();
        this.hideSlash();
      },
    };
    const fn = actions[key];
    if (!fn) {
      return false;
    }
    event.preventDefault();
    fn();
    return true;
  }
}
