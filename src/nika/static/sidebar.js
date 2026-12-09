import { setIconText } from './icons.js';
import {
  AGENTS,
  SOURCES,
  STORAGE_KEYS,
  THEMES,
  formatTime,
  promptTitle,
  readJson,
  sourceLabel,
  truncateTitle,
  writeJson,
} from './store.js';

function renderPaired(doc, ids, items, build) {
  for (const id of ids) {
    const box = doc.getElementById(id);
    if (!box) {
      continue;
    }
    box.innerHTML = '';
    for (const item of items) {
      box.appendChild(build(item));
    }
  }
}

export function renderAgentOptions(doc) {
  renderPaired(doc, ['specSel', 'mSpecSel'], ['', ...AGENTS], (agent) => {
    const opt = doc.createElement('option');
    opt.value = agent;
    opt.textContent = agent || 'auto';
    return opt;
  });
}

export function renderSourceTabs(doc) {
  renderPaired(doc, ['sourceTabs', 'mSourceTabs'], SOURCES, (src) => {
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = src.id ? 'src-tab' : 'src-tab active';
    btn.dataset.src = src.id;
    btn.setAttribute('role', 'tab');
    btn.setAttribute('aria-selected', src.id ? 'false' : 'true');
    btn.textContent = src.label;
    return btn;
  });
}

export function renderThemeControls(doc, onPick) {
  const dots = doc.getElementById('themeDots');
  const mobileList = doc.getElementById('mThemeList');
  dots.innerHTML = '';
  mobileList.innerHTML = '';
  for (const t of THEMES) {
    const seg = doc.createElement('button');
    seg.type = 'button';
    seg.className = 'theme-seg';
    seg.dataset.themeId = t.id;
    seg.title = t.hint;
    seg.setAttribute('aria-pressed', 'false');
    setIconText(seg, t.icon, t.label, doc);
    seg.onclick = () => {
      onPick(t.id);
    };
    dots.appendChild(seg);

    const row = doc.createElement('button');
    row.type = 'button';
    row.className = 'm-theme-row';
    row.dataset.themeId = t.id;
    const left = doc.createElement('span');
    left.textContent = t.label + ' · ' + t.hint;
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
  doc.querySelectorAll('.theme-seg').forEach((el) => {
    const active = el.dataset.themeId === themeId;
    el.classList.toggle('active', active);
    el.setAttribute('aria-pressed', String(active));
  });
  doc.querySelectorAll('.m-theme-row').forEach((el) => {
    const active = el.dataset.themeId === themeId;
    el.classList.toggle('active', active);
    const state = el.querySelector('.m-theme-state');
    if (state) {
      state.textContent = active ? '✓ 使用中' : '';
    }
  });
}

export function buildStarterButton(doc, starter, cls, onPick) {
  const btn = doc.createElement('button');
  btn.type = 'button';
  btn.className = cls;
  const tag = doc.createElement('span');
  tag.className = 'starter-tag';
  tag.textContent = starter.tag;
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
    '<div class="boot-title">今天想一起推进什么？</div>' +
    '<div class="boot-sub">1 个主理分身 + 4 个专家分身已就绪。' +
    '从下方挑一个任务，或直接输入（<kbd>/</kbd> 命令 · ' +
    '<kbd>⌘K</kbd> 命令面板）</div>';
  const quick = doc.createElement('div');
  quick.className = 'boot-starters';
  for (const btn of starters) {
    quick.appendChild(btn);
  }
  banner.appendChild(quick);
  return banner;
}

export function renderStarterLists(doc, starters, onPick) {
  renderPaired(doc, ['mStarterList'], starters, (s) => {
    return buildStarterButton(doc, s, 'starter-item', onPick);
  });
}

export function syncSourceTabs(doc, sourceFilter) {
  doc.querySelectorAll('.src-tab').forEach((btn) => {
    const active = btn.dataset.src === sourceFilter;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
}

function fallbackTitle(threadKey) {
  const src = threadKey.split(':', 1)[0] || 'web';
  const rest = threadKey.slice(src.length + 1);
  return truncateTitle(src + '/' + rest);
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
    if (row && row.custom_title) {
      return truncateTitle(row.custom_title);
    }
    if (row && row.title) {
      return truncateTitle(row.title);
    }
    return this.localTitles[threadKey] || fallbackTitle(threadKey);
  }

  setCustomTitle(threadKey, title) {
    const cleaned = truncateTitle(title);
    const row = this.byKey.get(threadKey);
    if (row) {
      row.custom_title = cleaned;
      if (cleaned) {
        row.title = cleaned;
      }
    } else if (cleaned) {
      this.localTitles[threadKey] = cleaned;
      writeJson(STORAGE_KEYS.titles, this.localTitles);
    }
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

function startInlineRename(doc, model, item, titleEl, row, onRename) {
  if (item.querySelector('.th-rename-input')) {
    return;
  }
  const dot = row.active_task_id ? '● ' : '○ ';
  const current = model.titleFor(row.thread_key);
  const input = doc.createElement('input');
  input.type = 'text';
  input.className = 'th-rename-input';
  input.setAttribute('maxlength', '20');
  input.setAttribute('aria-label', '重命名会话（20 字以内）');
  input.value = current;
  let done = false;
  const restore = () => {
    titleEl.textContent = dot + model.titleFor(row.thread_key);
  };
  const commit = async () => {
    if (done) {
      return;
    }
    done = true;
    const next = input.value.trim().replace(/\s+/g, ' ');
    if (!next || next === current) {
      restore();
      return;
    }
    titleEl.textContent = dot + truncateTitle(next);
    try {
      await onRename(row.thread_key, next);
    } catch (err) {
      restore();
    }
  };
  input.onclick = (e) => e.stopPropagation();
  input.ondblclick = (e) => e.stopPropagation();
  input.onkeydown = (e) => {
    e.stopPropagation();
    if (e.key === 'Enter') {
      e.preventDefault();
      void commit();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      done = true;
      restore();
    }
  };
  input.onblur = () => {
    void commit();
  };
  titleEl.textContent = '';
  titleEl.appendChild(input);
  input.focus();
  input.select();
}

function buildThreadRow(doc, model, row, hooks = {}) {
  const active = row.thread_key === model.curThread;
  const item = doc.createElement('div');
  item.className = 'thread-item' + (active ? ' active' : '');
  item.setAttribute('role', 'button');
  item.tabIndex = 0;
  item.dataset.threadKey = row.thread_key;
  const title = doc.createElement('div');
  title.className = 'th-title';
  const dot = row.active_task_id ? '● ' : '○ ';
  title.textContent = dot + model.titleFor(row.thread_key);
  const meta = doc.createElement('div');
  meta.className = 'th-meta';
  const src = doc.createElement('span');
  const arch = row.archived_at ? ' · 已归档' : '';
  const ws = row.workspace ? ' · ' + row.workspace : '';
  src.textContent = sourceLabel(row.source) + arch + ws;
  const time = doc.createElement('span');
  time.textContent = formatTime(row.updated_at);
  meta.append(src, time);
  item.append(title, meta);
  if (hooks.onRename) {
    const begin = (e) => {
      e.stopPropagation();
      startInlineRename(doc, model, item, title, row, hooks.onRename);
    };
    title.title = '双击重命名（20 字以内）';
    title.ondblclick = begin;
    const editBtn = doc.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'th-rename-btn';
    editBtn.textContent = '✎';
    editBtn.title = '重命名会话（20 字以内）';
    editBtn.setAttribute('aria-label', '重命名会话');
    editBtn.onclick = begin;
    item.appendChild(editBtn);
  }
  return item;
}

function rowFromEvent(container, target) {
  let cur = target;
  while (cur && cur !== container) {
    if (cur.dataset?.threadKey) {
      return cur;
    }
    cur = cur.parentNode;
  }
  return null;
}

export class SidebarView {
  constructor(doc, model) {
    this.doc = doc;
    this.model = model;
    this.bound = new WeakMap();
  }

  bindContainer(container, onSelect) {
    if (this.bound.has(container)) {
      return;
    }
    this.bound.set(container, true);
    const activate = (target) => {
      const row = rowFromEvent(container, target);
      if (row) {
        onSelect(row.dataset.threadKey);
      }
    };
    container.addEventListener('click', (e) => activate(e.target));
    container.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        const row = rowFromEvent(container, e.target);
        if (row) {
          e.preventDefault();
          onSelect(row.dataset.threadKey);
        }
      }
    });
  }

  renderContainer(container, query, onSelect, hooks = {}) {
    if (!container) {
      return;
    }
    this.bindContainer(container, onSelect);
    const rows = this.model.filtered(query);
    container.innerHTML = '';
    if (!rows.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'th-empty';
      empty.textContent = query
        ? '没有匹配的会话'
        : '暂无会话，点击「新对话」开始';
      container.appendChild(empty);
      return;
    }
    for (const row of rows) {
      container.appendChild(
        buildThreadRow(this.doc, this.model, row, hooks),
      );
    }
  }
}
