import {
  AGENTS,
  SOURCES,
  STORAGE_KEYS,
  THEMES,
  formatTime,
  promptTitle,
  readJson,
  sourceLabel,
  writeJson,
} from './store.js';

export function renderAgentOptions(doc) {
  for (const id of ['specSel', 'mSpecSel']) {
    const select = doc.getElementById(id);
    select.innerHTML = '';
    for (const agent of ['', ...AGENTS]) {
      const opt = doc.createElement('option');
      opt.value = agent;
      opt.textContent = agent || 'auto';
      select.appendChild(opt);
    }
  }
}

export function renderSourceTabs(doc) {
  for (const id of ['sourceTabs', 'mSourceTabs']) {
    const box = doc.getElementById(id);
    box.innerHTML = '';
    for (const src of SOURCES) {
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.className = src.id ? 'src-tab' : 'src-tab active';
      btn.dataset.src = src.id;
      btn.setAttribute('role', 'tab');
      btn.textContent = src.label;
      box.appendChild(btn);
    }
  }
}

export function renderThemeControls(doc, onPick) {
  const dots = doc.getElementById('themeDots');
  const mobileList = doc.getElementById('mThemeList');
  dots.innerHTML = '';
  mobileList.innerHTML = '';
  for (const t of THEMES) {
    const dot = doc.createElement('button');
    dot.type = 'button';
    dot.className = 'theme-dot';
    dot.dataset.themeId = t.id;
    dot.style.background = t.swatch;
    dot.title = t.id + ' — ' + t.hint;
    dot.setAttribute('aria-label', '切换到主题 ' + t.id);
    dot.onclick = () => {
      onPick(t.id);
    };
    dots.appendChild(dot);

    const row = doc.createElement('button');
    row.type = 'button';
    row.className = 'm-theme-row';
    row.dataset.themeId = t.id;
    const left = doc.createElement('span');
    left.textContent = t.id + ' · ' + t.hint;
    const state = doc.createElement('span');
    state.className = 'm-theme-state muted';
    row.append(left, state);
    row.onclick = () => {
      onPick(t.id);
    };
    mobileList.appendChild(row);
  }
}

export function syncThemeControls(doc, themeId) {
  doc.querySelectorAll('.theme-dot').forEach((el) => {
    el.classList.toggle('active', el.dataset.themeId === themeId);
  });
  doc.querySelectorAll('.m-theme-row').forEach((el) => {
    const active = el.dataset.themeId === themeId;
    el.classList.toggle('active', active);
    const state = el.querySelector('.m-theme-state');
    if (state) {
      state.textContent = active ? '● active' : '○';
    }
  });
}

export function buildStarterButton(doc, starter, cls, onPick) {
  const btn = doc.createElement('button');
  btn.type = 'button';
  btn.className = cls;
  const tag = doc.createElement('span');
  tag.className = 'starter-tag';
  tag.textContent = '[' + starter.tag + ']';
  const label = doc.createElement('span');
  label.textContent = starter.label;
  btn.append(tag, label);
  btn.onclick = () => {
    onPick(starter);
  };
  return btn;
}

export function buildBootBanner(doc, starters) {
  const banner = doc.createElement('div');
  banner.className = 'boot-banner';
  banner.innerHTML =
    '<div class="boot-title">$ nika — personal superagent</div>' +
    '<div>1 main + 4 peers · WAL / ready</div>' +
    '<div class="muted">从下面挑一个任务开始，或直接输入' +
    '（<kbd>/</kbd> 命令 · <kbd>⌘K</kbd> 面板）</div>';
  const quick = doc.createElement('div');
  quick.className = 'boot-starters';
  for (const btn of starters) {
    quick.appendChild(btn);
  }
  banner.appendChild(quick);
  return banner;
}

export function renderStarterLists(doc, starters, onPick) {
  for (const id of ['starterList', 'mStarterList']) {
    const box = doc.getElementById(id);
    box.innerHTML = '';
    for (const starter of starters) {
      box.appendChild(buildStarterButton(doc, starter, 'starter-item', onPick));
    }
  }
}

export function syncSourceTabs(doc, sourceFilter) {
  doc.querySelectorAll('.src-tab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.src === sourceFilter);
  });
}

function fallbackTitle(threadKey) {
  const src = threadKey.split(':', 1)[0] || 'web';
  const rest = threadKey.slice(src.length + 1);
  const short = rest.length > 22 ? rest.slice(0, 22) + '…' : rest;
  return src + '/' + short;
}

export class ThreadListModel {
  constructor() {
    this.threads = [];
    this.byKey = new Map();
    this.localTitles = readJson(STORAGE_KEYS.titles, {});
    this.serverQuery = '';
    this.sourceFilter = '';
    this.showArchived = false;
    this.curThread = '';
  }

  setThreads(threads, query = '') {
    this.threads = threads;
    this.byKey = new Map(threads.map((t) => [t.thread_key, t]));
    this.serverQuery = String(query || '').trim().toLowerCase();
  }

  rememberTitle(threadKey, prompt) {
    const first = promptTitle(prompt);
    if (!first || first === '[附件]' || this.localTitles[threadKey]) {
      return;
    }
    const keys = Object.keys(this.localTitles);
    if (keys.length >= 256) {
      delete this.localTitles[keys[0]];
    }
    this.localTitles[threadKey] = first;
    writeJson(STORAGE_KEYS.titles, this.localTitles);
  }

  titleFor(threadKey) {
    const row = this.byKey.get(threadKey);
    if (row && row.title) {
      return row.title;
    }
    return this.localTitles[threadKey] || fallbackTitle(threadKey);
  }

  filtered(query) {
    const q = String(query || '').trim().toLowerCase();
    if (q && q === this.serverQuery) {
      return this.threads;
    }
    return this.threads.filter((t) => {
      if (!q) {
        return true;
      }
      const title = this.titleFor(t.thread_key);
      const haystack = title + ' ' + t.thread_key + ' ' + t.source;
      return haystack.toLowerCase().includes(q);
    });
  }

  select(threadKey) {
    this.curThread = threadKey;
  }

  setSource(src) {
    this.sourceFilter = src;
  }

  toggleArchived() {
    this.showArchived = !this.showArchived;
    return this.showArchived;
  }
}

function buildThreadRow(doc, model, row, onSelect) {
  const active = row.thread_key === model.curThread;
  const item = doc.createElement('div');
  item.className = 'thread-item' + (active ? ' active' : '');
  item.setAttribute('role', 'button');
  item.tabIndex = 0;
  const title = doc.createElement('div');
  title.className = 'th-title';
  const dot = row.active_task_id ? '● ' : '○ ';
  title.textContent = dot + model.titleFor(row.thread_key);
  const meta = doc.createElement('div');
  meta.className = 'th-meta';
  const src = doc.createElement('span');
  const arch = row.archived_at ? ' · archived' : '';
  const ws = row.workspace ? ' · ' + row.workspace : '';
  src.textContent = sourceLabel(row.source) + arch + ws;
  const time = doc.createElement('span');
  time.textContent = formatTime(row.updated_at);
  meta.append(src, time);
  item.append(title, meta);
  const activate = () => {
    onSelect(row.thread_key);
  };
  item.onclick = activate;
  item.onkeydown = (e) => {
    if (e.key === 'Enter') {
      activate();
    }
  };
  return item;
}

export class SidebarView {
  constructor(doc, model) {
    this.doc = doc;
    this.model = model;
  }

  renderContainer(container, query, onSelect) {
    if (!container) {
      return;
    }
    const rows = this.model.filtered(query);
    container.innerHTML = '';
    if (!rows.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'th-empty';
      empty.textContent = query
        ? '没有匹配的会话'
        : '暂无会话，点击 [+ new] 开始';
      container.appendChild(empty);
      return;
    }
    for (const row of rows) {
      const el = buildThreadRow(this.doc, this.model, row, onSelect);
      container.appendChild(el);
    }
  }
}
