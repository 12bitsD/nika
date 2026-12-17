import { isImeComposing } from './controls.js';
import { setIconText } from './icons.js';
import {
  CLICK_SUPPRESS_MS,
  filterExtraGroupRows,
  isClickSuppressed,
  canApplySearchRestore,
  mergeLoadedUngrouped,
  isRowVisibleInSidebar,
  mergeStableOrder,
  reduceSearchScroll,
} from './sidebar_state.js';
import {
  AGENTS,
  SOURCES,
  STORAGE_KEYS,
  THEMES,
  formatTime,
  promptTitle,
  threadActivityLabel,
  threadStatusDot,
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
  renderPaired(doc, ['specSel', 'mSpecSel'], AGENTS, (agent) => {
    const opt = doc.createElement('option');
    opt.value = agent;
    opt.textContent = agent;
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
    seg.title = t.label + ' · ' + t.hint;
    seg.setAttribute('aria-label', t.label);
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

export function buildBootBanner(doc) {
  const banner = doc.createElement('div');
  banner.className = 'boot-banner';
  banner.innerHTML =
    '<div class="boot-title">今天想一起推进什么？</div>' +
    '<div class="boot-sub">1 个主理分身 + 4 个专家分身已就绪。' +
    '直接输入目标，或用 <kbd>/</kbd> 命令 · ' +
    '<kbd>⌘K</kbd> 命令面板开始</div>';
  return banner;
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
    this.groups = [];
    this.groupById = new Map();
    this.threadGroup = new Map();
    this.groupRevision = 0;
    this.collapsedOverride = new Map();
    this.previewExpanded = new Set();
    this.pendingGroupOps = new Map();
    this.pendingNewGroup = new Map();
    this.optimisticThreads = new Map();
    this.extraGroupThreads = new Map();
    this.extraUngroupedThreads = new Map();
    this.groupAliases = new Map();
    this.opSeq = 0;
    this.stableOrder = [];
    this.hasMoreUngrouped = false;
  }

  setThreads(
    threads,
    query = '',
    groups = [],
    { resetOrder = false, prependFresh = true } = {},
  ) {
    const nextQuery = String(query || '').trim().toLowerCase();
    if (nextQuery || nextQuery !== this.serverQuery) {
      this.extraUngroupedThreads.clear();
    }
    const mergedThreads = mergeLoadedUngrouped(
      threads,
      this.extraUngroupedThreads.values(),
      {
        showArchived: this.showArchived,
        isGrouped: (tk) => Boolean(this.pendingNewGroup.get(tk)),
      },
    );
    this.threads = mergedThreads;
    this.byKey = new Map(mergedThreads.map((t) => [t.thread_key, t]));
    this.serverQuery = nextQuery;
    if (Array.isArray(groups)) {
      this.groups = groups
        .map((g) => ({
          ...g,
          collapsed: this.collapsedOverride.has(g.group_id)
            ? this.collapsedOverride.get(g.group_id)
            : Boolean(g.collapsed),
        }))
        .sort((a, b) => (a.sort_order || 0) - (b.sort_order || 0));
      this.groupById = new Map(this.groups.map((g) => [g.group_id, g]));
      for (const gid of this.collapsedOverride.keys()) {
        if (!this.groupById.has(gid)) {
          this.collapsedOverride.delete(gid);
        }
      }
      for (const gid of this.extraGroupThreads.keys()) {
        if (!this.groupById.has(gid) || this.isGroupCollapsed(gid)) {
          this.extraGroupThreads.delete(gid);
        }
      }
      this.threadGroup = new Map(
        mergedThreads.map((t) => [
          t.thread_key,
          t.group_id || this.pendingNewGroup.get(t.thread_key) || '',
        ]),
      );
    }
    // Extra group pages stay scoped to their group so archived rows never
    // leak into the ungrouped view and manual sort_order is never clobbered.
    for (const [gid, map] of this.extraGroupThreads) {
      for (const row of filterExtraGroupRows(map.values?.() ?? map, {
        showArchived: this.showArchived,
      })) {
        const tk = row.thread_key;
        if (!this.byKey.has(tk)) {
          this.byKey.set(tk, row);
        }
        if (!this.threadGroup.has(tk)) {
          this.threadGroup.set(tk, row.group_id || gid);
        }
      }
    }
    for (const [tk, row] of this.optimisticThreads) {
      if (!this.byKey.has(tk)) {
        this.byKey.set(tk, row);
        this.threads.unshift(row);
        const g = this.groupById.get(row.group_id || '');
        if (g) {
          g.thread_count = (g.thread_count || 0) + 1;
          g.total_count = (g.total_count || 0) + 1;
        }
      }
      if (!this.threadGroup.has(tk)) {
        this.threadGroup.set(tk, row.group_id || '');
      }
    }
    for (const op of this.pendingGroupOps.values()) {
      this.projectGroupOp(op);
    }
    if (resetOrder || query) {
      this.stableOrder = [];
    } else {
      const freeKeys = this.threads
        .filter((t) => !this.groupOf(t.thread_key))
        .map((t) => t.thread_key);
      this.stableOrder = mergeStableOrder(this.stableOrder, freeKeys, {
        reset: resetOrder,
        prependFresh,
      });
      if (this.stableOrder.length && freeKeys.length > 1) {
        const rank = new Map(this.stableOrder.map((k, i) => [k, i]));
        const free = this.threads
          .filter((t) => !this.groupOf(t.thread_key))
          .sort(
            (a, b) =>
              (rank.get(a.thread_key) ?? 1e9) -
              (rank.get(b.thread_key) ?? 1e9),
          );
        const grouped = this.threads.filter((t) => this.groupOf(t.thread_key));
        this.threads = [...free, ...grouped];
      }
    }
  }

  appendUngroupedThreads(rows) {
    for (const row of rows || []) {
      if (!row || this.byKey.has(row.thread_key)) {
        continue;
      }
      this.byKey.set(row.thread_key, row);
      this.threads.push(row);
      if (!row.group_id) {
        this.extraUngroupedThreads.set(row.thread_key, row);
        this.stableOrder.push(row.thread_key);
      }
    }
  }

  projectGroupOp(op) {
    if (op.kind === 'create') {
      if (!this.groupById.has(op.tempId)) {
        const maxOrder = this.groups.reduce(
          (m, g) => Math.max(m, g.sort_order || 0),
          -1,
        );
        const g = {
          group_id: op.tempId,
          name: op.name,
          sort_order: maxOrder + 1,
          collapsed: false,
          created_at: new Date().toISOString(),
          thread_count: 0,
          active_count: 0,
          total_count: 0,
        };
        this.groups.push(g);
        this.groupById.set(op.tempId, g);
      }
      return;
    }
    if (op.kind === 'rename') {
      const g = this.groupById.get(op.gid);
      if (g) {
        g.name = op.name;
      }
      return;
    }
    if (op.kind === 'dissolve') {
      this.groups = this.groups.filter((item) => item.group_id !== op.gid);
      this.groupById.delete(op.gid);
      for (const [tk, gid] of this.threadGroup) {
        if (gid === op.gid) {
          this.threadGroup.set(tk, '');
          const row = this.byKey.get(tk);
          if (row) {
            row.group_id = null;
          }
        }
      }
      return;
    }
    if (op.kind === 'assign') {
      const prev = this.threadGroup.get(op.tk) || '';
      const row = this.byKey.get(op.tk);
      if (prev !== op.gid) {
        this.threadGroup.set(op.tk, op.gid);
        if (row) {
          row.group_id = op.gid || null;
        }
        const adjust = (id, delta) => {
          const g = this.groupById.get(id);
          if (g && !row?.archived_at) {
            g.thread_count = Math.max(0, (g.thread_count || 0) + delta);
            g.total_count = Math.max(0, (g.total_count || 0) + delta);
          }
        };
        adjust(prev, -1);
        adjust(op.gid, 1);
      }
      if (row) {
        row.sort_order = op.gid
          ? this.slotSortOrder(
              row,
              op.gid,
              op.targetKey,
              op.position,
            )
          : 0;
      }
      return;
    }
    if (op.kind === 'sort_group') {
      const members = this.threads
        .filter((t) => this.groupOf(t.thread_key) === op.gid)
        .sort((a, b) =>
          String(b.updated_at || '').localeCompare(String(a.updated_at || '')),
        );
      members.forEach((item, idx) => {
        item.sort_order = (members.length - idx) * 1024;
      });
    }
  }

  slotSortOrder(moved, gid, targetKey, position) {
    const members = this.threads
      .filter(
        (t) =>
          t.thread_key !== moved.thread_key &&
          this.groupOf(t.thread_key) === gid,
      )
      .sort((a, b) => {
        const diff = (b.sort_order || 0) - (a.sort_order || 0);
        return diff !== 0
          ? diff
          : String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
      });
    if (!members.length) {
      return 1024;
    }
    let idx = 0;
    if (targetKey) {
      const hit = members.findIndex((t) => t.thread_key === targetKey);
      if (hit >= 0) {
        idx = position === 'after' ? hit + 1 : hit;
      }
    }
    if (idx <= 0) {
      return (members[0].sort_order || 0) + 1024;
    }
    if (idx >= members.length) {
      return (members[members.length - 1].sort_order || 0) - 1024;
    }
    const upper = members[idx - 1].sort_order || 0;
    const lower = members[idx].sort_order || 0;
    if (upper - lower < 2) {
      const ordered = members.slice();
      ordered.splice(idx, 0, moved);
      const count = ordered.length;
      ordered.forEach((item, i) => {
        item.sort_order = (count - i) * 1024;
      });
      return (count - idx) * 1024;
    }
    return Math.floor((upper + lower) / 2);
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

  applyHistoryThread(row) {
    if (!row || !row.thread_key) {
      return;
    }
    const tk = row.thread_key;
    const prev = this.byKey.get(tk);
    const payloadTitle = String(row.title || '');
    // /history 顺带回传的 thread 元数据不含标题语义：compact 响应在没有自动
    // 标题时会用 thread_key 兜底，空值同理。这种载荷不能盖掉列表里已经算
    // 好的自动标题或用户自定义标题，否则点开会话就把行名打回 web:<ts>。
    const informative = Boolean(row.custom_title)
      || Boolean(payloadTitle && payloadTitle !== tk);
    const prevTitle = prev ? prev.title || '' : '';
    const prevCustom = prev ? prev.custom_title || '' : '';
    const next = prev ? Object.assign(prev, row) : { ...row };
    if (!informative) {
      next.title = prevTitle;
      next.custom_title = prevCustom;
    }
    this.byKey.set(tk, next);
    if (informative) {
      this.localTitles[tk] = truncateTitle(row.custom_title || payloadTitle);
    }
  }

  setCustomTitle(threadKey, title) {
    const cleaned = truncateTitle(title);
    const row = this.byKey.get(threadKey);
    if (row) {
      row.custom_title = cleaned;
      if (cleaned) {
        row.title = cleaned;
      }
    }
    // localTitles 只是「行缺席时」的兜底副本：清空自定义名时一起删掉，否则
    // 行不在本页列表里时 titleFor 仍会回落到这个陈旧名字。
    if (cleaned) {
      this.localTitles[threadKey] = cleaned;
    } else {
      delete this.localTitles[threadKey];
    }
    writeJson(STORAGE_KEYS.titles, this.localTitles);
  }

  filtered(query) {
    const q = String(query || '').trim().toLowerCase();
    const visible = this.threads.filter((t) =>
      isRowVisibleInSidebar(t, { showArchived: this.showArchived }),
    );
    if (!q || q === this.serverQuery) {
      return visible;
    }
    return visible.filter((t) => {
      const title = this.titleFor(t.thread_key);
      const haystack = title + ' ' + t.thread_key + ' ' + t.source;
      return haystack.toLowerCase().includes(q);
    });
  }

  select(threadKey) {
    this.curThread = threadKey;
  }

  setSource(src) {
    if (this.sourceFilter !== src) {
      this.extraUngroupedThreads.clear();
      this.hasMoreUngrouped = false;
    }
    this.sourceFilter = src;
    this.stableOrder = [];
  }

  toggleArchived() {
    this.showArchived = !this.showArchived;
    this.extraUngroupedThreads.clear();
    this.hasMoreUngrouped = false;
    this.stableOrder = [];
    return this.showArchived;
  }

  beginGroupOp(op, rollback) {
    const id = ++this.opSeq;
    this.groupRevision += 1;
    this.pendingGroupOps.set(id, { ...op, rollback });
    this.projectGroupOp(op);
    return id;
  }

  commitGroupOp(id) {
    this.pendingGroupOps.delete(id);
  }

  rollbackGroupOp(id) {
    const op = this.pendingGroupOps.get(id);
    if (!op) {
      return;
    }
    this.pendingGroupOps.delete(id);
    this.groupRevision += 1;
    op.rollback();
  }

  hasNewerGroupOp(id, match) {
    let seen = false;
    for (const [opId, op] of this.pendingGroupOps) {
      if (opId === id) {
        seen = true;
      } else if (seen && match(op)) {
        return true;
      }
    }
    return false;
  }

  dropGroupOp(id) {
    if (this.pendingGroupOps.delete(id)) {
      this.groupRevision += 1;
    }
  }

  groupOf(threadKey) {
    return this.threadGroup.get(threadKey) || '';
  }

  isGroupCollapsed(gid) {
    if (this.previewExpanded.has(gid)) {
      return false;
    }
    if (this.collapsedOverride.has(gid)) {
      return this.collapsedOverride.get(gid);
    }
    return Boolean(this.groupById.get(gid)?.collapsed);
  }

  setGroupCollapsedLocal(gid, collapsed) {
    this.collapsedOverride.set(gid, Boolean(collapsed));
    const g = this.groupById.get(gid);
    if (g) {
      g.collapsed = Boolean(collapsed);
    }
    this.groupRevision += 1;
  }

  clearCollapsedOverride(gid) {
    if (this.collapsedOverride.delete(gid)) {
      this.groupRevision += 1;
    }
  }

  mergeGroupThreads(gid, rows) {
    const visible = filterExtraGroupRows(rows, {
      showArchived: this.showArchived,
    });
    this.extraGroupThreads.set(
      gid,
      new Map(visible.map((r) => [r.thread_key, r])),
    );
    for (const row of visible) {
      if (!this.byKey.has(row.thread_key)) {
        this.byKey.set(row.thread_key, row);
      }
      this.threadGroup.set(row.thread_key, row.group_id || gid);
    }
  }

  assignThreadLocal(threadKey, gid) {
    const prev = this.groupOf(threadKey);
    if (prev === gid) {
      return;
    }
    this.threadGroup.set(threadKey, gid);
    const row = this.byKey.get(threadKey);
    if (row) {
      row.group_id = gid || null;
    }
    const bump = (id, delta) => {
      const g = this.groupById.get(id);
      if (g && !row?.archived_at) {
        g.thread_count = Math.max(0, (g.thread_count || 0) + delta);
        g.total_count = Math.max(0, (g.total_count || 0) + delta);
      }
    };
    if (prev) {
      bump(prev, -1);
    }
    if (gid) {
      bump(gid, 1);
    }
  }

  remapGroupId(tempId, group) {
    this.groupAliases.set(tempId, group.group_id);
    const idx = this.groups.findIndex((g) => g.group_id === tempId);
    const merged = {
      ...group,
      collapsed: this.isGroupCollapsed(tempId),
    };
    if (idx >= 0) {
      this.groups[idx] = merged;
    } else {
      this.groups.push(merged);
    }
    this.groupById.delete(tempId);
    this.groupById.set(group.group_id, merged);
    if (this.collapsedOverride.has(tempId)) {
      this.collapsedOverride.set(
        group.group_id,
        this.collapsedOverride.get(tempId),
      );
      this.collapsedOverride.delete(tempId);
    }
    for (const [tk, gid] of this.threadGroup) {
      if (gid === tempId) {
        this.threadGroup.set(tk, group.group_id);
      }
    }
    for (const [tk, gid] of this.pendingNewGroup) {
      if (gid === tempId) {
        this.pendingNewGroup.set(tk, group.group_id);
      }
    }
    for (const row of this.optimisticThreads.values()) {
      if (row.group_id === tempId) {
        row.group_id = group.group_id;
      }
    }
    this.groupRevision += 1;
  }

  noteNewThreadInGroup(threadKey, gid) {
    this.pendingNewGroup.set(threadKey, gid);
    if (!this.byKey.has(threadKey)) {
      const row = {
        thread_key: threadKey,
        source: 'web',
        title: '',
        custom_title: '',
        workspace: '',
        active_task_id: '',
        archived_at: null,
        updated_at: new Date().toISOString(),
        group_id: gid || null,
      };
      this.optimisticThreads.set(threadKey, row);
      this.byKey.set(threadKey, row);
      this.threads = [row, ...this.threads];
    }
    this.assignThreadLocal(threadKey, gid);
    this.setGroupCollapsedLocal(gid, false);
  }

  clearPendingNewThread(threadKey) {
    this.pendingNewGroup.delete(threadKey);
    this.optimisticThreads.delete(threadKey);
  }

  discardPendingNewThread(threadKey) {
    const gid = this.pendingNewGroup.get(threadKey) || '';
    this.pendingNewGroup.delete(threadKey);
    if (this.optimisticThreads.delete(threadKey)) {
      this.byKey.delete(threadKey);
      this.threads = this.threads.filter(
        (t) => t.thread_key !== threadKey,
      );
      this.threadGroup.delete(threadKey);
      const g = this.groupById.get(gid);
      if (g) {
        g.thread_count = Math.max(0, (g.thread_count || 0) - 1);
        g.total_count = Math.max(0, (g.total_count || 0) - 1);
      }
      this.groupRevision += 1;
    }
  }
}

function isInside(root, node) {
  let cur = node;
  while (cur) {
    if (cur === root) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

function matchesSource(row, src) {
  if (!src) {
    return true;
  }
  if (src === 'feishu') {
    return row.source === 'feishu' || Boolean(row.source?.startsWith('feishu_'));
  }
  return row.source === src;
}

let _pointerMediaFn = null;
let _pointerFineMql = null;
let _anyPointerFineMql = null;

function finePointer() {
  const mm = globalThis.matchMedia;
  if (typeof mm !== 'function') {
    return false;
  }
  if (_pointerMediaFn !== mm || !_pointerFineMql || !_anyPointerFineMql) {
    _pointerMediaFn = mm;
    _pointerFineMql = mm('(pointer: fine)') || null;
    _anyPointerFineMql = mm('(any-pointer: fine)') || null;
  }
  return Boolean(_pointerFineMql?.matches || _anyPointerFineMql?.matches);
}

function isThreadDrag(event, dragTk) {
  const types = event.dataTransfer?.types;
  if (types && typeof types.includes === 'function') {
    return types.includes('application/x-nika-thread');
  }
  return Boolean(dragTk);
}

function finishInputEdit(host, input) {
  delete host.dataset.renaming;
  host.classList.remove('renaming');
  if (input.parentNode === host) {
    host.removeChild(input);
  }
}

function startInlineRename(doc, model, item, titleEl, row, onRename) {
  if (item.querySelector('.th-rename-input')) {
    return;
  }
  const dot = threadStatusDot(row);
  const current = model.titleFor(row.thread_key);
  const input = doc.createElement('input');
  input.type = 'text';
  input.className = 'th-rename-input';
  input.setAttribute('maxlength', '20');
  input.setAttribute('aria-label', '重命名会话（20 字以内）');
  input.value = current;
  let done = false;
  item.dataset.renaming = '1';
  const restore = () => {
    finishInputEdit(item, input);
    titleEl.textContent = dot + model.titleFor(row.thread_key);
    syncThreadRowMeta(model, item, row);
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
      // restore below shows the last known model title
    } finally {
      restore();
    }
  };
  input.onclick = (e) => e.stopPropagation();
  input.ondblclick = (e) => e.stopPropagation();
  input.onkeydown = (e) => {
    e.stopPropagation();
    if (isImeComposing(e)) return;
    if (e.key === 'Enter') {
      e.preventDefault();
      return commit();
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
  const item = doc.createElement('div');
  item.setAttribute('role', 'button');
  item.tabIndex = 0;
  item.dataset.threadKey = row.thread_key;
  item._row = row;
  item._hooks = hooks;
  const title = doc.createElement('div');
  title.className = 'th-title';
  const meta = doc.createElement('div');
  meta.className = 'th-meta';
  const src = doc.createElement('span');
  src.className = 'th-meta-src';
  const act = doc.createElement('span');
  act.className = 'th-meta-act';
  const time = doc.createElement('span');
  time.className = 'th-meta-time';
  meta.append(src, act, time);
  item.append(title, meta);
  const begin = (e) => {
    e.stopPropagation();
    startInlineRename(
      doc,
      model,
      item,
      title,
      item._row,
      item._hooks.onRename,
    );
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
  const menuBtn = doc.createElement('button');
  menuBtn.type = 'button';
  menuBtn.className = 'th-menu-btn';
  menuBtn.textContent = '⋯';
  menuBtn.title = '会话操作';
  menuBtn.setAttribute('aria-label', '会话操作');
  menuBtn.setAttribute('aria-haspopup', 'menu');
  menuBtn.setAttribute('aria-expanded', 'false');
  const forkBtn = doc.createElement('button');
  forkBtn.type = 'button';
  forkBtn.className = 'th-fork-btn';
  forkBtn.textContent = '⑂';
  forkBtn.title = '分叉会话';
  forkBtn.setAttribute('aria-label', '分叉会话');
  forkBtn.onclick = (e) => {
    e.stopPropagation();
    void item._hooks.onFork?.(item._row.thread_key);
  };
  item.append(forkBtn, editBtn, menuBtn);
  syncThreadRow(doc, model, item, row, hooks);
  return item;
}

function syncThreadRow(doc, model, item, row, hooks = {}) {
  item._row = row;
  item._hooks = hooks;
  const active = row.thread_key === model.curThread;
  const nextClass = 'thread-item' + (active ? ' active' : '');
  if (item.className !== nextClass) {
    item.className = nextClass;
  }
  const state = row.activity_state || (row.active_task_id ? 'running' : 'idle');
  if (item.dataset.activity !== state) {
    item.dataset.activity = state;
  }
  const waiting = Boolean(row.has_waiting || row.activity_state === 'waiting');
  if (waiting && item.dataset.waiting !== '1') {
    item.dataset.waiting = '1';
  } else if (!waiting && item.dataset.waiting) {
    delete item.dataset.waiting;
  }
  const drag = finePointer() && item.dataset.renaming !== '1';
  const dragAttr = drag ? 'true' : 'false';
  if (item.getAttribute('draggable') !== dragAttr) {
    item.setAttribute('draggable', dragAttr);
  }
  if (item.draggable !== drag) {
    item.draggable = drag;
  }
  const title = item.children[0];
  if (item.dataset.renaming !== '1') {
    const dot = threadStatusDot(row);
    const text = dot + model.titleFor(row.thread_key);
    if (title.textContent !== text) {
      title.textContent = text;
    }
  }
  syncThreadRowMeta(model, item, row);
}

function syncThreadRowMeta(model, item, row) {
  const actLabel = threadActivityLabel(row);
  const actFullLabel = threadActivityLabel(row, { fullSpecs: true });
  const arch = row.archived_at ? ' · 已归档' : '';
  const ws = row.workspace ? ' · ' + row.workspace : '';
  const metaPrefix = sourceLabel(row.source) + arch + ws;
  const srcFullText = metaPrefix + (actFullLabel ? ' · ' + actFullLabel : '');
  const timeText = formatTime(row.updated_at);
  const rowTitle = model.titleFor(row.thread_key);
  const tipText = rowTitle + '\n' + srcFullText;
  const ariaText =
    rowTitle + '，' + srcFullText + (timeText ? '，' + timeText : '');
  if (item.title !== tipText) {
    item.title = tipText;
  }
  if (item.getAttribute('aria-label') !== ariaText) {
    item.setAttribute('aria-label', ariaText);
  }
  const meta = item.querySelector('.th-meta');
  if (!meta) {
    return;
  }
  const srcEl = meta.querySelector('.th-meta-src');
  const actEl = meta.querySelector('.th-meta-act');
  const timeEl = meta.querySelector('.th-meta-time');
  if (srcEl && srcEl.textContent !== metaPrefix) {
    srcEl.textContent = metaPrefix;
  }
  if (actEl && actEl.textContent !== actLabel) {
    actEl.textContent = actLabel;
  }
  if (timeEl && timeEl.textContent !== timeText) {
    timeEl.textContent = timeText;
  }
}

function buildGroupHeader(doc, gid, bodyId) {
  const head = doc.createElement('div');
  head.className = 'th-group-head';
  head.dataset.groupId = gid;
  const toggle = doc.createElement('button');
  toggle.type = 'button';
  toggle.className = 'th-group-toggle';
  toggle.setAttribute('aria-controls', bodyId);
  const chevron = doc.createElement('span');
  chevron.className = 'th-group-chevron';
  chevron.setAttribute('aria-hidden', 'true');
  const name = doc.createElement('span');
  name.className = 'th-group-name';
  name.title = '双击重命名分组';
  const count = doc.createElement('span');
  count.className = 'th-group-count';
  toggle.append(chevron, name, count);
  const newBtn = doc.createElement('button');
  newBtn.type = 'button';
  newBtn.className = 'th-group-new';
  newBtn.textContent = '+';
  newBtn.title = '在该分组新建对话';
  newBtn.setAttribute('aria-label', '在该分组新建对话');
  const menuBtn = doc.createElement('button');
  menuBtn.type = 'button';
  menuBtn.className = 'th-group-menu-btn';
  menuBtn.textContent = '⋯';
  menuBtn.title = '分组操作';
  menuBtn.setAttribute('aria-label', '分组操作');
  menuBtn.setAttribute('aria-haspopup', 'menu');
  menuBtn.setAttribute('aria-expanded', 'false');
  head.append(toggle, newBtn, menuBtn);
  return head;
}

function syncGroupHeader(
  doc,
  model,
  head,
  group,
  collapsed,
  hasCurrent,
  bodyId,
) {
  const gid = group.group_id;
  head.dataset.groupId = gid;
  const activeRun = (group.active_count || 0) > 0 || hasCurrent;
  head.className =
    'th-group-head' +
    (hasCurrent ? ' has-current' : '') +
    (collapsed ? ' collapsed' : '') +
    (head.dataset.renaming === '1' ? ' renaming' : '');
  const toggle = head.children[0];
  toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  toggle.setAttribute('aria-controls', bodyId);
  const chevron = toggle.children[0];
  const chevText = collapsed ? '▸' : '▾';
  if (chevron.textContent !== chevText) {
    chevron.textContent = chevText;
  }
  const nameEl = toggle.children[1];
  if (nameEl.textContent !== group.name) {
    nameEl.textContent = group.name;
  }
  const countEl = toggle.children[2];
  const countText = String(group.thread_count || 0);
  if (countEl.textContent !== countText) {
    countEl.textContent = countText;
  }
  let badge = toggle.children[3];
  if (activeRun && !badge) {
    badge = doc.createElement('span');
    badge.className = 'th-group-active';
    badge.title = '有会话正在运行';
    const sr = doc.createElement('span');
    sr.className = 'sr-only';
    sr.textContent = '有会话正在运行';
    badge.textContent = '●';
    badge.appendChild(sr);
    toggle.appendChild(badge);
  } else if (!activeRun && badge) {
    toggle.removeChild(badge);
  }
}

function buildGroupBody(doc, gid, bodyId) {
  const body = doc.createElement('div');
  body.id = bodyId;
  body.className = 'th-group-body';
  body.setAttribute('role', 'group');
  body.dataset.groupBodyId = gid;
  return body;
}

function placeChild(parent, el, index, pinned) {
  const kids = parent.children;
  if (kids[index] === el) {
    return;
  }
  if (pinned && el.parentNode === parent) {
    return;
  }
  const ref = kids[index] || null;
  if (el.parentNode) {
    el.parentNode.removeChild(el);
  }
  parent.insertBefore(el, ref);
}

function reconcileChildren(parent, desired, protectedEls) {
  const desiredSet = new Set(desired);
  for (const el of protectedEls) {
    if (el.parentNode === parent && !desiredSet.has(el)) {
      desired.push(el);
      desiredSet.add(el);
    }
  }
  for (let i = 0; i < desired.length; i += 1) {
    placeChild(parent, desired[i], i, protectedEls.has(desired[i]));
  }
  for (const child of [...parent.children]) {
    if (!desiredSet.has(child) && !protectedEls.has(child)) {
      parent.removeChild(child);
    }
  }
}

function startGroupInput(doc, head, initial, placeholder, onSubmit, onCancel) {
  const existing = head.querySelector('.th-rename-input');
  if (existing) {
    existing.focus();
    existing.select();
    return;
  }
  const input = doc.createElement('input');
  input.type = 'text';
  input.className = 'th-rename-input';
  input.setAttribute('maxlength', '20');
  input.setAttribute('aria-label', '分组名称（20 字以内）');
  if (placeholder) {
    input.setAttribute('placeholder', placeholder);
  }
  input.value = initial;
  head.dataset.renaming = '1';
  head.classList.add('renaming');
  let done = false;
  const cleanup = () => {
    finishInputEdit(head, input);
    onCancel?.();
  };
  const commit = async () => {
    if (done) {
      return;
    }
    done = true;
    const next = input.value.trim().replace(/\s+/g, ' ');
    if (!next) {
      cleanup();
      return;
    }
    try {
      await onSubmit(next);
    } finally {
      cleanup();
    }
  };
  input.onclick = (e) => e.stopPropagation();
  input.ondblclick = (e) => e.stopPropagation();
  input.onkeydown = (e) => {
    e.stopPropagation();
    if (isImeComposing(e)) return;
    if (e.key === 'Enter') {
      e.preventDefault();
      return commit();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      done = true;
      cleanup();
    }
  };
  input.onblur = () => {
    void commit();
  };
  head.appendChild(input);
  input.focus();
  input.select();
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

function groupHeadFromEvent(container, target) {
  let cur = target;
  while (cur && cur !== container) {
    if (cur.classList?.contains('th-group-head')) {
      return cur;
    }
    cur = cur.parentNode;
  }
  return null;
}

function closestClass(container, target, cls) {
  let cur = target;
  while (cur && cur !== container) {
    if (cur.classList?.contains(cls)) {
      return cur;
    }
    cur = cur.parentNode;
  }
  return null;
}

function containerScope(container) {
  return container.id === 'mThreadList' ? 'm' : 'd';
}

function isNativeControl(container, target) {
  let cur = target;
  while (cur && cur !== container) {
    if (cur.tagName === 'BUTTON' || cur.tagName === 'INPUT') {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

function dropSlot(hit) {
  if (!hit?.row) {
    return null;
  }
  return {
    targetKey: hit.row.dataset.threadKey,
    position: hit.before ? 'before' : 'after',
  };
}

function dropGroupFromEvent(container, target) {
  let cur = target;
  while (cur && cur !== container) {
    if (cur.dataset?.groupId && !cur.dataset?.threadKey) {
      return { gid: cur.dataset.groupId, el: cur };
    }
    if (cur.dataset?.groupBodyId && !cur.dataset?.threadKey) {
      return { gid: cur.dataset.groupBodyId, el: cur };
    }
    cur = cur.parentNode;
  }
  return { gid: '', el: container };
}

export class SidebarView {
  constructor(doc, model) {
    this.doc = doc;
    this.model = model;
    this.bound = new WeakMap();
    this.cache = new WeakMap();
    this.containerHooks = new WeakMap();
    this.lastRender = new WeakMap();
    this.dragTk = '';
    this.dragContainer = null;
    this.dropEl = null;
    this.insertEl = null;
    this.insertBefore = null;
    this.scrollRaf = null;
    this.scrollState = null;
    this.globalDragBound = false;
    this.springGid = '';
    this.springTimer = null;
    this.touch = null;
    this.dragRenderPass = false;
    this.newGroupBound = false;
    this.suppressClickUntil = 0;
    this.mouseDownRow = null;
    this.searchScroll = new WeakMap();
    this.swallowHandler = null;
    this.swallowTimer = null;
  }

  clearClickSuppressor() {
    if (this.swallowHandler) {
      this.doc.removeEventListener?.('click', this.swallowHandler, true);
      this.swallowHandler = null;
    }
    if (this.swallowTimer !== null) {
      clearTimeout(this.swallowTimer);
      this.swallowTimer = null;
    }
    this.suppressClickUntil = 0;
  }

  suppressNextClick() {
    this.clearClickSuppressor();
    this.suppressClickUntil = Date.now() + CLICK_SUPPRESS_MS;
    const swallow = (e) => {
      if (!isClickSuppressed(this.suppressClickUntil, Date.now())) {
        this.clearClickSuppressor();
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      this.clearClickSuppressor();
    };
    this.swallowHandler = swallow;
    this.doc.addEventListener?.('click', swallow, { capture: true });
    this.swallowTimer = setTimeout(() => {
      this.clearClickSuppressor();
    }, CLICK_SUPPRESS_MS + 20);
  }

  rerenderNow(container) {
    const last = this.lastRender.get(container);
    if (!last) {
      return;
    }
    this.dragRenderPass = true;
    try {
      this.renderContainer(container, last.query, last.onSelect, last.hooks);
    } finally {
      this.dragRenderPass = false;
    }
  }

  beginDrag(container, tk) {
    this.dragTk = tk;
    this.dragContainer = container;
    this.rerenderNow(container);
  }

  cleanupDrag({ completed = false } = {}) {
    const container = this.dragContainer;
    this.stopAutoScroll();
    this.clearSpring();
    const t = this.touch;
    if (t) {
      if (t.timer) {
        clearTimeout(t.timer);
      }
      if (t.active) {
        if (t.row?.hasPointerCapture?.(t.pointerId)) {
          t.row.releasePointerCapture?.(t.pointerId);
        }
        t.ghost?.remove?.();
      }
    }
    this.touch = null;
    this.clearDropHighlight();
    this.model.previewExpanded.clear();
    this.dragTk = '';
    this.dragContainer = null;
    this.mouseDownRow = null;
    if (!completed) {
      this.clearClickSuppressor();
    }
    if (container) {
      this.rerenderNow(container);
    }
  }

  bindGlobalDragCleanup() {
    if (this.globalDragBound) {
      return;
    }
    this.globalDragBound = true;
    const abort = () => {
      if (this.dragTk || this.touch) {
        this.cleanupDrag();
      }
    };
    globalThis.addEventListener?.('blur', abort);
    this.doc.addEventListener?.('visibilitychange', () => {
      if (this.doc.visibilityState === 'hidden') {
        abort();
      }
    });
    this.doc.addEventListener?.('keydown', (e) => {
      if (
        e.key === 'Escape' &&
        (this.dragTk || this.touch) &&
        e.target?.tagName !== 'INPUT' &&
        e.target?.tagName !== 'TEXTAREA'
      ) {
        e.preventDefault();
        e.stopPropagation?.();
        this.cleanupDrag();
      }
    });
  }

  clearSpring() {
    if (this.springTimer !== null) {
      clearTimeout(this.springTimer);
      this.springTimer = null;
    }
    this.springGid = '';
  }

  armSpring(container, gid) {
    if (this.springGid === gid) {
      return;
    }
    this.clearSpring();
    this.springGid = gid;
    this.springTimer = setTimeout(() => {
      this.springTimer = null;
      this.springGid = '';
      if (!this.dragTk || !this.model.groupById.has(gid)) {
        return;
      }
      this.model.previewExpanded.add(gid);
      this.rerenderNow(container);
      const hooks = this.containerHooks.get(container)?.hooks || {};
      hooks.onLoadGroup?.(gid);
    }, 400);
  }

  resolveDropTarget(container, target, clientY) {
    const bar = closestClass(container, target, 'th-ungroup-drop');
    if (bar) {
      return { gid: '', el: bar, row: null, before: true };
    }
    const row = rowFromEvent(container, target);
    if (row && row.dataset.threadKey !== this.dragTk) {
      const rect = row.getBoundingClientRect?.();
      const before = rect ? clientY < rect.top + rect.height / 2 : true;
      let cur = row.parentNode;
      while (cur && cur !== container) {
        if (cur.dataset?.groupBodyId) {
          return { gid: cur.dataset.groupBodyId, el: cur, row, before };
        }
        cur = cur.parentNode;
      }
      return { gid: '', el: container, row, before };
    }
    const hit = dropGroupFromEvent(container, target);
    return { ...hit, row: null, before: true };
  }

  updateDragTarget(container, target, clientY) {
    this.updateAutoScroll(container, clientY);
    const hit = this.resolveDropTarget(container, target, clientY);
    if (
      hit.el === this.dropEl &&
      hit.row === this.insertEl &&
      hit.before === this.insertBefore
    ) {
      return hit;
    }
    if (this.dropEl && this.dropEl !== hit.el) {
      this.dropEl.classList.remove('drag-over');
    }
    if (
      this.insertEl &&
      (this.insertEl !== hit.row || this.insertBefore !== hit.before)
    ) {
      this.insertEl.classList.remove('drop-before', 'drop-after');
    }
    this.dropEl = hit.el;
    this.insertEl = hit.row;
    this.insertBefore = hit.before;
    if (!hit.row) {
      this.dropEl.classList.add('drag-over');
    } else {
      hit.row.classList.add(hit.before ? 'drop-before' : 'drop-after');
    }
    const gid = hit.row ? '' : hit.el.dataset?.groupId;
    if (
      gid &&
      gid !== '__draft__' &&
      this.model.isGroupCollapsed(gid) &&
      !this.model.sourceFilter
    ) {
      this.armSpring(container, gid);
    } else {
      this.clearSpring();
    }
    return hit;
  }

  newGroupButtonFor(el) {
    for (const id of ['newGroupBtn', 'mNewGroupBtn']) {
      const btn = this.doc.getElementById(id);
      if (btn && el && (el === btn || isInside(btn, el))) {
        return btn;
      }
    }
    return null;
  }

  highlightNewGroupButton(el) {
    const active = this.newGroupButtonFor(el);
    for (const id of ['newGroupBtn', 'mNewGroupBtn']) {
      this.doc
        .getElementById(id)
        ?.classList.toggle('drag-over', Boolean(active && active.id === id));
    }
    return active;
  }

  bindNewGroupButtons() {
    if (this.newGroupBound) {
      return;
    }
    this.newGroupBound = true;
    for (const id of ['newGroupBtn', 'mNewGroupBtn']) {
      const btn = this.doc.getElementById(id);
      if (!btn) {
        continue;
      }
      btn.addEventListener('dragover', (e) => {
        if (!this.dragTk || !isThreadDrag(e, this.dragTk)) {
          return;
        }
        e.preventDefault();
        if (e.dataTransfer) {
          e.dataTransfer.dropEffect = 'move';
        }
        btn.classList.add('drag-over');
        this.clearSpring();
      });
      btn.addEventListener('dragleave', () => {
        btn.classList.remove('drag-over');
      });
      btn.addEventListener('drop', (e) => {
        if (!this.dragTk || !isThreadDrag(e, this.dragTk)) {
          return;
        }
        e.preventDefault();
        e.stopPropagation();
        const tk =
          e.dataTransfer?.getData('application/x-nika-thread') || this.dragTk;
        const container = this.dragContainer;
        btn.classList.remove('drag-over');
        this.cleanupDrag({ completed: true });
        const hooks = container
          ? this.containerHooks.get(container)?.hooks
          : null;
        if (tk) {
          hooks?.onDropNewGroup?.(tk);
        }
      });
    }
  }

  activateTouchDrag(container) {
    const t = this.touch;
    if (!t) {
      return;
    }
    t.timer = null;
    t.active = true;
    globalThis.navigator?.vibrate?.(10);
    t.row?.setPointerCapture?.(t.pointerId);
    const ghost = this.doc.createElement('div');
    ghost.className = 'th-drag-ghost';
    ghost.textContent = this.model.titleFor(t.tk);
    (this.doc.body || container).appendChild(ghost);
    t.ghost = ghost;
    this.beginDrag(container, t.tk);
    this.moveTouchGhost(t.x, t.y);
  }

  moveTouchGhost(x, y) {
    const ghost = this.touch?.ghost;
    if (ghost) {
      ghost.style.left = String(x + 10) + 'px';
      ghost.style.top = String(y + 8) + 'px';
    }
  }

  findScrollable(container) {
    let cur = container;
    while (cur && cur !== this.doc.body) {
      if (
        cur.getBoundingClientRect &&
        (cur.scrollHeight || 0) > (cur.clientHeight || 0) &&
        (cur.clientHeight || 0) > 0
      ) {
        return cur;
      }
      cur = cur.parentNode;
    }
    const side = this.doc.querySelector?.('.side-scroll');
    return side?.getBoundingClientRect ? side : container;
  }

  updateAutoScroll(container, clientY) {
    const scroller = this.findScrollable(container);
    const rect = scroller?.getBoundingClientRect?.();
    if (!rect || typeof clientY !== 'number') {
      this.stopAutoScroll();
      return;
    }
    const zone = 48;
    let speed = 0;
    if (clientY < rect.top + zone) {
      const dist = Math.max(0, clientY - rect.top);
      speed = -Math.ceil(((zone - dist) / zone) * 14);
    } else if (clientY > rect.bottom - zone) {
      const dist = Math.max(0, rect.bottom - clientY);
      speed = Math.ceil(((zone - dist) / zone) * 14);
    }
    if (!speed) {
      this.stopAutoScroll();
      return;
    }
    this.scrollState = { scroller, speed };
    if (typeof globalThis.requestAnimationFrame !== 'function') {
      this.stepAutoScroll();
      return;
    }
    this.startAutoScroll();
  }

  stepAutoScroll() {
    const st = this.scrollState;
    if (!st) {
      return;
    }
    const el = st.scroller;
    const cur = el.scrollTop || 0;
    const max = Math.max(0, (el.scrollHeight || 0) - (el.clientHeight || 0));
    const next = Math.max(0, cur + st.speed);
    el.scrollTop = max > 0 ? Math.min(max, next) : next;
  }

  startAutoScroll() {
    if (this.scrollRaf !== null) {
      return;
    }
    let sync = true;
    const tick = () => {
      if (sync) {
        this.stepAutoScroll();
        this.scrollRaf = setTimeout(() => {
          this.scrollRaf = null;
          if (this.scrollState && this.dragTk) {
            this.startAutoScroll();
          }
        }, 16);
        return;
      }
      this.scrollRaf = null;
      if (!this.scrollState || !this.dragTk) {
        return;
      }
      this.stepAutoScroll();
      if (this.scrollState && this.dragTk) {
        this.scrollRaf = globalThis.requestAnimationFrame(tick);
      }
    };
    const id = globalThis.requestAnimationFrame(tick);
    sync = false;
    this.scrollRaf = id;
  }

  stopAutoScroll() {
    if (this.scrollRaf !== null) {
      globalThis.cancelAnimationFrame?.(this.scrollRaf);
      clearTimeout(this.scrollRaf);
      this.scrollRaf = null;
    }
    this.scrollState = null;
  }

  cancelPendingTouch() {
    if (this.touch?.active) {
      this.cleanupDrag();
      return;
    }
    if (this.touch?.timer) {
      clearTimeout(this.touch.timer);
    }
    this.touch = null;
  }

  bindTouchDrag(container) {
    const hooks = () => this.containerHooks.get(container)?.hooks || {};
    container.addEventListener(
      'touchmove',
      (e) => {
        if (this.touch?.active) {
          e.preventDefault();
        }
      },
      { passive: false },
    );
    container.addEventListener('pointerdown', (e) => {
      if (e.pointerType === 'mouse') {
        const row = rowFromEvent(container, e.target);
        if (row && !isNativeControl(container, e.target)) {
          this.mouseDownRow = row;
          row.draggable = true;
          row.setAttribute('draggable', 'true');
        }
        return;
      }
      if (finePointer() && e.pointerType !== 'touch' && e.pointerType !== 'pen') {
        return;
      }
      if (isNativeControl(container, e.target)) {
        return;
      }
      const row = rowFromEvent(container, e.target);
      if (!row || row.dataset.renaming === '1') {
        return;
      }
      this.cancelPendingTouch();
      this.touch = {
        tk: row.dataset.threadKey,
        row,
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        x: e.clientX,
        y: e.clientY,
        active: false,
        ghost: null,
        lastHit: null,
        timer: setTimeout(() => this.activateTouchDrag(container), 320),
      };
    });
    container.addEventListener('pointermove', (e) => {
      const t = this.touch;
      if (!t || e.pointerId !== t.pointerId) {
        return;
      }
      t.x = e.clientX;
      t.y = e.clientY;
      if (!t.active) {
        if (Math.hypot(e.clientX - t.startX, e.clientY - t.startY) > 8) {
          this.cancelPendingTouch();
        }
        return;
      }
      e.preventDefault?.();
      this.moveTouchGhost(t.x, t.y);
      const hitEl = this.doc.elementFromPoint?.(t.x, t.y) || container;
      t.lastHit = hitEl;
      if (this.highlightNewGroupButton(hitEl)) {
        this.stopAutoScroll();
        this.clearDropHighlight();
        this.clearSpring();
        return;
      }
      this.updateDragTarget(container, hitEl, t.y);
    });
    container.addEventListener('pointerup', (e) => {
      const t = this.touch;
      if (!t || e.pointerId !== t.pointerId) {
        return;
      }
      if (!t.active) {
        this.cancelPendingTouch();
        return;
      }
      const hitEl =
        this.doc.elementFromPoint?.(e.clientX, e.clientY) ||
        t.lastHit ||
        container;
      const newBtn = this.newGroupButtonFor(hitEl);
      const hit = newBtn
        ? null
        : this.resolveDropTarget(container, hitEl, e.clientY);
      const tk = t.tk;
      this.suppressNextClick();
      this.cleanupDrag({ completed: true });
      if (newBtn) {
        hooks().onDropNewGroup?.(tk);
      } else if (hit && hit.gid !== '__draft__') {
        hooks().onMoveThread?.(tk, hit.gid, dropSlot(hit));
      }
    });
    container.addEventListener('pointercancel', (e) => {
      if (this.touch || e.pointerType !== 'mouse') {
        this.cleanupDrag();
      }
    });
  }

  cacheFor(container) {
    let map = this.cache.get(container);
    if (!map) {
      map = new Map();
      this.cache.set(container, map);
    }
    return map;
  }

  clearDropHighlight() {
    if (this.dropEl) {
      this.dropEl.classList.remove('drag-over');
      this.dropEl = null;
    }
    if (this.insertEl) {
      this.insertEl.classList.remove('drop-before', 'drop-after');
      this.insertEl = null;
    }
    this.insertBefore = null;
    for (const id of ['newGroupBtn', 'mNewGroupBtn']) {
      this.doc.getElementById(id)?.classList.remove('drag-over');
    }
  }

  bindContainer(container, onSelect, hooks = {}) {
    this.containerHooks.set(container, { onSelect, hooks });
    if (this.bound.has(container)) {
      return;
    }
    this.bound.set(container, true);
    this.bindGlobalDragCleanup();
    this.bindNewGroupButtons();
    this.bindTouchDrag(container);
    const current = () => this.containerHooks.get(container) || { hooks: {} };
    container.addEventListener('click', (e) => {
      if (Date.now() < this.suppressClickUntil) {
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      if (isNativeControl(container, e.target)) {
        const rowMenuBtn = closestClass(container, e.target, 'th-menu-btn');
        if (rowMenuBtn) {
          const row = rowFromEvent(container, rowMenuBtn);
          if (row) {
            current().hooks.onOpenThreadMenu?.(
              row.dataset.threadKey,
              rowMenuBtn,
              null,
            );
          }
          return;
        }
        const moreBtn = closestClass(container, e.target, 'th-group-more');
        if (moreBtn) {
          if (moreBtn.dataset.loadMoreUngrouped) {
            current().hooks.onLoadMoreUngrouped?.();
          } else if (moreBtn.dataset.loadGroup) {
            current().hooks.onLoadGroup?.(moreBtn.dataset.loadGroup);
          }
          return;
        }
        const head = groupHeadFromEvent(container, e.target);
        const gid = head?.dataset.groupId;
        if (!gid) {
          return;
        }
        if (closestClass(container, e.target, 'th-group-toggle')) {
          if (gid !== '__draft__') {
            current().hooks.onToggleGroup?.(gid);
          }
        } else if (closestClass(container, e.target, 'th-group-new')) {
          current().hooks.onNewInGroup?.(gid);
        } else if (closestClass(container, e.target, 'th-group-menu-btn')) {
          const btn = closestClass(container, e.target, 'th-group-menu-btn');
          current().hooks.onOpenGroupMenu?.(gid, btn, null);
        }
        return;
      }
      const head = groupHeadFromEvent(container, e.target);
      if (head) {
        const gid = head.dataset.groupId;
        if (gid && gid !== '__draft__') {
          current().hooks.onToggleGroup?.(gid);
        }
        return;
      }
      const row = rowFromEvent(container, e.target);
      if (row) {
        current().onSelect?.(row.dataset.threadKey);
      }
    });
    container.addEventListener('dblclick', (e) => {
      const nameEl = closestClass(container, e.target, 'th-group-name');
      if (!nameEl) {
        return;
      }
      const head = groupHeadFromEvent(container, nameEl);
      const gid = head?.dataset.groupId;
      if (gid && gid !== '__draft__') {
        e.stopPropagation();
        this.beginGroupRename(container, gid);
      }
    });
    container.addEventListener('keydown', (e) => {
      if (
        e.key === 'Escape' &&
        (this.dragTk || this.touch) &&
        e.target?.tagName !== 'INPUT'
      ) {
        e.preventDefault();
        e.stopPropagation();
        this.cleanupDrag();
        return;
      }
      if ((e.key === 'F10' && e.shiftKey) || e.key === 'ContextMenu') {
        const row = rowFromEvent(container, e.target);
        const head = groupHeadFromEvent(container, e.target);
        const anchor = row || head;
        if (anchor && anchor.dataset.groupId !== '__draft__') {
          e.preventDefault();
          if (row) {
            current().hooks.onOpenThreadMenu?.(
              row.dataset.threadKey,
              anchor,
              null,
            );
          } else {
            current().hooks.onOpenGroupMenu?.(
              head.dataset.groupId,
              anchor,
              null,
            );
          }
        }
        return;
      }
      if (e.key !== 'Enter' && e.key !== ' ') {
        return;
      }
      if (isNativeControl(container, e.target)) {
        return;
      }
      const head = groupHeadFromEvent(container, e.target);
      if (head) {
        e.preventDefault();
        const gid = head.dataset.groupId;
        if (gid && gid !== '__draft__') {
          current().hooks.onToggleGroup?.(gid);
        }
        return;
      }
      const row = rowFromEvent(container, e.target);
      if (row) {
        e.preventDefault();
        current().onSelect?.(row.dataset.threadKey);
      }
    });
    container.addEventListener('contextmenu', (e) => {
      if (isNativeControl(container, e.target)) {
        return;
      }
      const row = rowFromEvent(container, e.target);
      const head = groupHeadFromEvent(container, e.target);
      const coords =
        typeof e.clientX === 'number'
          ? { x: e.clientX, y: e.clientY }
          : null;
      if (row) {
        e.preventDefault();
        current().hooks.onOpenThreadMenu?.(
          row.dataset.threadKey,
          row,
          coords,
        );
      } else if (head && head.dataset.groupId !== '__draft__') {
        e.preventDefault();
        current().hooks.onOpenGroupMenu?.(
          head.dataset.groupId,
          head,
          coords,
        );
      }
    });
    container.addEventListener('dragstart', (e) => {
      const row = rowFromEvent(container, e.target);
      const fromMouse = Boolean(row && row === this.mouseDownRow);
      this.mouseDownRow = null;
      if (!row || row.dataset.renaming === '1' || (!finePointer() && !fromMouse)) {
        e.preventDefault();
        return;
      }
      e.dataTransfer?.setData('application/x-nika-thread', row.dataset.threadKey);
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = 'move';
      }
      this.beginDrag(container, row.dataset.threadKey);
    });
    container.addEventListener('dragover', (e) => {
      if (!this.dragTk || !isThreadDrag(e, this.dragTk)) {
        return;
      }
      e.preventDefault();
      if (e.dataTransfer) {
        e.dataTransfer.dropEffect = 'move';
      }
      this.updateDragTarget(container, e.target, e.clientY);
    });
    container.addEventListener('dragleave', (e) => {
      if (!this.dragTk || !isThreadDrag(e, this.dragTk)) {
        return;
      }
      if (e.target && !isInside(e.target, e.relatedTarget)) {
        this.clearSpring();
        this.clearDropHighlight();
      }
    });
    container.addEventListener('drop', (e) => {
      if (!this.dragTk || !isThreadDrag(e, this.dragTk)) {
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      const tk =
        e.dataTransfer?.getData('application/x-nika-thread') || this.dragTk;
      const hit = this.resolveDropTarget(container, e.target, e.clientY);
      this.cleanupDrag({ completed: true });
      if (tk && hit.gid !== '__draft__') {
        current().hooks.onMoveThread?.(tk, hit.gid, dropSlot(hit));
      }
    });
    container.addEventListener('dragend', () => {
      if (this.dragTk || this.touch) {
        this.cleanupDrag();
      }
    });
  }

  beginRename(container, tk) {
    const item = this.cacheFor(container).get('t:' + tk);
    if (item && item._row) {
      startInlineRename(
        this.doc,
        this.model,
        item,
        item.children[0],
        item._row,
        item._hooks?.onRename || (() => {}),
      );
    }
  }

  beginGroupRename(container, gid) {
    const head = this.cacheFor(container).get('g:' + gid);
    const group = this.model.groupById.get(gid);
    if (!head || !group) {
      return;
    }
    const hooks = this.containerHooks.get(container)?.hooks || {};
    startGroupInput(
      this.doc,
      head,
      group.name,
      '',
      async (name) => {
        if (name !== group.name) {
          await hooks.onRenameGroup?.(gid, name);
        }
      },
      () => {
        const nameEl = head.children[0]?.children[1];
        if (nameEl) {
          nameEl.textContent = group.name;
        }
      },
    );
  }

  beginNewGroup(container, afterCreate) {
    if (!container) {
      return;
    }
    const cache = this.cacheFor(container);
    const hooks = this.containerHooks.get(container)?.hooks || {};
    let head = cache.get('g:__draft__');
    if (!head) {
      head = buildGroupHeader(this.doc, '__draft__', '');
      head.children[0].children[0].textContent = '▾';
      head.children[0].children[1].textContent = '新建分组';
      cache.set('g:__draft__', head);
    }
    if (container.children[0] !== head) {
      container.insertBefore(head, container.children[0] || null);
    }
    startGroupInput(
      this.doc,
      head,
      '',
      '分组名称（20 字以内）',
      async (name) => {
        const gid = await hooks.onCreateGroup?.(name);
        if (gid && afterCreate) {
          await afterCreate(gid);
        }
      },
      () => {
        cache.delete('g:__draft__');
        if (head.parentNode === container) {
          container.removeChild(head);
        }
      },
    );
  }

  renderContainer(container, query, onSelect, hooks = {}) {
    if (!container) {
      return;
    }
    this.lastRender.set(container, { query, onSelect, hooks });
    if (this.dragTk && !this.dragRenderPass) {
      return;
    }
    this.bindContainer(container, onSelect, hooks);
    const rows = this.model.filtered(query);
    const q = String(query || '').trim();
    const cache = this.cacheFor(container);
    const activeEl = this.doc.activeElement || null;
    const wasInside = Boolean(activeEl && isInside(container, activeEl));
    const activeRow = wasInside
      ? rowFromEvent(container, activeEl) || groupHeadFromEvent(container, activeEl)
      : null;
    const prevSearch = this.searchScroll.get(container) || {
      query: '',
      preSearchTop: 0,
      preSearchHeight: 0,
      pendingRestore: false,
    };
    let restoreSearchTop = null;
    let nextSearch = prevSearch;
    if (!prevSearch.query && q) {
      nextSearch = reduceSearchScroll(prevSearch, {
        type: 'search-start',
        query: q,
        scrollTop: container.scrollTop || 0,
        scrollHeight: container.scrollHeight || 0,
      });
    } else if (q) {
      nextSearch = reduceSearchScroll(prevSearch, {
        type: 'search-input',
        query: q,
      });
    } else if (prevSearch.query) {
      nextSearch = reduceSearchScroll(prevSearch, { type: 'search-clear' });
    }
    if (nextSearch.pendingRestore) {
      restoreSearchTop = nextSearch.preSearchTop;
    }
    this.searchScroll.set(container, nextSearch);
    const protectedEls = new Set();
    for (const el of cache.values()) {
      if (el.dataset?.renaming === '1') {
        protectedEls.add(el);
      }
    }
    const usedKeys = new Set();
    const moreUngroupedEl = () => {
      const key = 'gm:__ungrouped__';
      usedKeys.add(key);
      let btn = cache.get(key);
      if (!btn) {
        btn = this.doc.createElement('button');
        btn.type = 'button';
        btn.className = 'th-group-more';
        btn.dataset.loadMoreUngrouped = '1';
        btn.textContent = '加载更早会话';
        cache.set(key, btn);
      }
      return btn;
    };
    const showMoreUngrouped = Boolean(
      !q &&
        !this.model.sourceFilter &&
        this.model.hasMoreUngrouped &&
        rows.length &&
        hooks.onLoadMoreUngrouped,
    );
    const renderBody = () => {
    const threadEl = (row) => {
      const key = 't:' + row.thread_key;
      usedKeys.add(key);
      let el = cache.get(key);
      if (!el) {
        el = buildThreadRow(this.doc, this.model, row, hooks);
        cache.set(key, el);
      } else if (!protectedEls.has(el)) {
        syncThreadRow(this.doc, this.model, el, row, hooks);
      } else {
        el._row = row;
        el._hooks = hooks;
        const active = row.thread_key === this.model.curThread;
        el.classList.toggle('active', active);
      }
      return el;
    };

    if (!rows.length && !this.model.groups.length) {
      const emptyKey = 'empty';
      usedKeys.add(emptyKey);
      let empty = cache.get(emptyKey);
      if (!empty) {
        empty = this.doc.createElement('div');
        empty.className = 'th-empty';
        cache.set(emptyKey, empty);
      }
      const msg = query
        ? '没有匹配的会话'
        : '暂无会话，点击「新对话」开始';
      if (empty.textContent !== msg) {
        empty.textContent = msg;
      }
      reconcileChildren(container, [empty], protectedEls);
      this.pruneCache(cache, usedKeys);
      return;
    }

    const groups = q ? [] : this.model.groups;
    if (!groups.length) {
      const flat = rows.map(threadEl);
      if (showMoreUngrouped) {
        flat.push(moreUngroupedEl());
      }
      reconcileChildren(container, flat, protectedEls);
      this.pruneCache(cache, usedKeys);
      return;
    }

    const filtering = Boolean(this.model.sourceFilter);
    const visibleRows = filtering
      ? rows.filter((r) => matchesSource(r, this.model.sourceFilter))
      : rows;
    const byGroup = new Map();
    const ungrouped = [];
    for (const row of visibleRows) {
      const gid = this.model.groupOf(row.thread_key);
      if (gid && this.model.groupById.has(gid)) {
        if (!byGroup.has(gid)) {
          byGroup.set(gid, []);
        }
        byGroup.get(gid).push(row);
      } else {
        ungrouped.push(row);
      }
    }
    const desired = [];
    const curGid = this.model.groupOf(this.model.curThread);
    for (const group of groups) {
      const gid = group.group_id;
      const members = [...(byGroup.get(gid) || [])];
      const extra = this.model.extraGroupThreads?.get(gid);
      if (extra && !filtering && !this.model.isGroupCollapsed(gid)) {
        const seen = new Set(members.map((m) => m.thread_key));
        for (const row of filterExtraGroupRows(extra.values?.() ?? extra, {
          showArchived: this.model.showArchived,
        })) {
          if (!seen.has(row.thread_key)) {
            seen.add(row.thread_key);
            members.push(row);
          }
        }
      }
      const visibleCount = group.thread_count || members.length;
      if (filtering && !members.length) {
        continue;
      }
      if (!filtering && !visibleCount && (group.total_count || 0) > 0) {
        continue;
      }
      const collapsed = filtering
        ? false
        : this.model.isGroupCollapsed(gid);
      const hasCurrent = Boolean(curGid && curGid === gid);
      const headKey = 'g:' + gid;
      const bodyKey = 'gb:' + gid;
      usedKeys.add(headKey);
      usedKeys.add(bodyKey);
      const bodyId = 'tg-body-' + containerScope(container) + '-' + gid;
      let head = cache.get(headKey);
      const renamingAlias = [...protectedEls].find(
        (el) => this.model.groupAliases.get(el.dataset?.groupId) === gid,
      );
      if (!head && renamingAlias) {
        renamingAlias.dataset.groupId = gid;
        cache.set(headKey, renamingAlias);
        head = renamingAlias;
      } else if (!head) {
        head = buildGroupHeader(this.doc, gid, bodyId);
        cache.set(headKey, head);
      }
      syncGroupHeader(
        this.doc,
        this.model,
        head,
        group,
        collapsed,
        hasCurrent,
        bodyId,
      );
      let body = cache.get(bodyKey);
      if (!body) {
        body = buildGroupBody(this.doc, gid, bodyId);
        cache.set(bodyKey, body);
      }
      body.setAttribute('aria-label', group.name);
      body.classList.toggle('hidden', collapsed);
      body.classList.toggle('has-current', hasCurrent);
      members.sort((a, b) => {
        const diff = (b.sort_order || 0) - (a.sort_order || 0);
        return diff !== 0
          ? diff
          : String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
      });
      const bodyChildren = members.map(threadEl);
      const totalCount = group.thread_count || 0;
      if (
        !collapsed &&
        !filtering &&
        totalCount > members.length &&
        hooks.onLoadGroup
      ) {
        const moreKey = 'gm:' + gid;
        usedKeys.add(moreKey);
        let moreBtn = cache.get(moreKey);
        if (!moreBtn) {
          moreBtn = this.doc.createElement('button');
          moreBtn.type = 'button';
          moreBtn.className = 'th-group-more';
          cache.set(moreKey, moreBtn);
        }
        moreBtn.dataset.loadGroup = gid;
        const label = '查看全部 (' + String(totalCount) + ')';
        if (moreBtn.textContent !== label) {
          moreBtn.textContent = label;
        }
        bodyChildren.push(moreBtn);
      }
      reconcileChildren(body, bodyChildren, protectedEls);
      desired.push(head, body);
    }
    if (this.dragTk && this.model.groupOf(this.dragTk)) {
      usedKeys.add('ungroup-drop');
      let bar = cache.get('ungroup-drop');
      if (!bar) {
        bar = this.doc.createElement('div');
        bar.className = 'th-ungroup-drop';
        bar.dataset.ungroupDrop = '1';
        bar.textContent = '拖到这里移出分组';
        cache.set('ungroup-drop', bar);
      }
      desired.push(bar);
    }
    if (desired.length && ungrouped.length) {
      usedKeys.add('divider');
      let divider = cache.get('divider');
      if (!divider) {
        divider = this.doc.createElement('div');
        divider.className = 'th-group-divider';
        divider.setAttribute('role', 'separator');
        cache.set('divider', divider);
      }
      desired.push(divider);
    }
    for (const row of ungrouped) {
      desired.push(threadEl(row));
    }
    if (showMoreUngrouped && ungrouped.length) {
      desired.push(moreUngroupedEl());
    }
    if (!rows.length && !desired.length) {
      usedKeys.add('empty');
      let empty = cache.get('empty');
      if (!empty) {
        empty = this.doc.createElement('div');
        empty.className = 'th-empty';
        cache.set('empty', empty);
      }
      empty.textContent = query
        ? '没有匹配的会话'
        : '暂无会话，点击「新对话」开始';
      desired.push(empty);
    }
    reconcileChildren(container, desired, protectedEls);
    this.pruneCache(cache, usedKeys);
    };
    try {
      renderBody();
    } finally {
      if (restoreSearchTop !== null) {
        const sc = container;
        if (sc) {
          sc.scrollTop = restoreSearchTop;
          const maxTop = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
          if (
            canApplySearchRestore({
              pendingRestore: true,
              query: q,
              scrollTop: sc.scrollTop,
              targetTop: restoreSearchTop,
              maxTop,
              targetHeight: nextSearch.preSearchHeight || 0,
              scrollHeight: sc.scrollHeight || 0,
              loading: Boolean(this.model.loading),
            })
          ) {
            this.searchScroll.set(
              container,
              reduceSearchScroll(nextSearch, { type: 'restored' }),
            );
          }
        }
      }
      if (activeEl && this.doc.activeElement !== activeEl) {
        if (
          activeEl.isConnected !== false &&
          isInside(container, activeEl)
        ) {
          activeEl.focus?.({ preventScroll: true });
        } else if (wasInside && activeRow?.dataset?.threadKey) {
          const rep = cache.get('t:' + activeRow.dataset.threadKey);
          if (rep && isInside(container, rep)) {
            rep.focus?.({ preventScroll: true });
          }
        }
      }
    }
  }

  updateThreadTitle(threadKey) {
    const row = this.model.byKey.get(threadKey);
    if (!row) {
      return;
    }
    const dot = threadStatusDot(row);
    const text = dot + this.model.titleFor(threadKey);
    for (const id of ['threadList', 'mThreadList']) {
      const container = this.doc.getElementById(id);
      if (!container) {
        continue;
      }
      const item = this.cacheFor(container).get('t:' + threadKey);
      if (item && item.dataset?.renaming !== '1' && item.children[0]) {
        item.children[0].textContent = text;
        syncThreadRowMeta(this.model, item, row);
      }
    }
  }

  captureListAnchor(container) {
    const scroller = this.findScrollable(container);
    if (!scroller?.getBoundingClientRect || !container?.children) {
      return null;
    }
    const top = scroller.getBoundingClientRect().top;
    const rows = container.querySelectorAll?.('.th-group-head, .thread-item') || [];
    for (const el of rows) {
      if (el.classList?.contains('hidden') || el.parentNode?.classList?.contains('hidden')) {
        continue;
      }
      const r = el.getBoundingClientRect?.();
      if (r && r.bottom > top + 4) {
        return { el, top: r.top };
      }
    }
    return null;
  }

  restoreListAnchor(container, snap, fallbackEl = null) {
    const target =
      snap?.el?.isConnected &&
      !snap.el.parentNode?.classList?.contains('hidden')
        ? snap.el
        : fallbackEl?.isConnected
          ? fallbackEl
          : null;
    const scroller = this.findScrollable(container);
    if (!target?.getBoundingClientRect || !scroller || !snap) {
      return;
    }
    const dh = target.getBoundingClientRect().top - snap.top;
    if (Math.abs(dh) > 0.5) {
      scroller.scrollTop += dh;
    }
  }

  pruneCache(cache, usedKeys) {
    for (const [key, el] of cache) {
      if (
        !usedKeys.has(key) &&
        key !== 'g:__draft__' &&
        key !== 'ungroup-drop' &&
        el.dataset?.renaming !== '1'
      ) {
        cache.delete(key);
      }
    }
  }
}
