import {
  formatDispatchElapsed,
  normalizeDispatchStatus,
  registerDispatchTicker,
  unregisterDispatchTicker,
} from './dispatch_card.js';
import { stripProtocolEnvelope } from './feed_provenance.js';
import {
  boardVisibleForAgent,
  summarizeBoardTasks,
} from './orchestration_state.js';
import { canStopTask } from './task_stop_state.js';

function cleanBoardTitle(raw) {
  const text = String(raw || '');
  if (!text.startsWith('[RuntimeContext:') && !text.includes('[MessageContext]')) {
    return text.replace(/\s+/g, ' ').slice(0, 120);
  }
  return stripProtocolEnvelope(text, { channel: 'peer' }).cleanText.replace(/\s+/g, ' ').slice(0, 120);
}

const STATUS_ORDER = Object.freeze({
  running: 0,
  need_decision: 1,
  queued: 2,
  blocked: 3,
  done: 4,
  stopped: 5,
  failed: 6,
  interrupted: 7,
  handoff: 8,
});

const SETTLED_BOARD_STATUSES = new Set([
  'done',
  'stopped',
  'failed',
  'interrupted',
  'handoff',
]);

const MAX_SETTLED_ITEMS = 20;

const ROW_LABELS = Object.freeze({
  running: '执行中',
  queued: '排队中',
  need_decision: '待拍板',
  blocked: '受阻',
  done: '已完成',
  stopped: '已停止',
  failed: '失败',
  interrupted: '已中断',
  handoff: '已转交',
});

function el(doc, tag, cls, text = '') {
  const node = doc.createElement(tag);
  if (cls) node.className = cls;
  if (text) node.textContent = text;
  return node;
}

function parseTime(v) {
  const t = Date.parse(v || '');
  return Number.isFinite(t) ? t : 0;
}

function isWithin(root, node) {
  let cur = node;
  while (cur) {
    if (cur === root) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

function isShownWithin(root, node) {
  let cur = node;
  while (cur) {
    if (cur.classList?.contains('hidden')) {
      return false;
    }
    if (cur === root) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

function compactBoardSummary(counts) {
  const parts = [];
  const slots = [
    ['running', '▶'],
    ['queued', '◷'],
    ['waiting', '?'],
    ['failed', '✗'],
    ['blocked', '■'],
  ];
  for (const [key, mark] of slots) {
    if (counts[key]) {
      parts.push(`${mark}${counts[key]}`);
    }
  }
  if (!parts.length && counts.done) {
    parts.push(`✓${counts.done}`);
  }
  if (!parts.length && counts.stopped) {
    parts.push(`⊘${counts.stopped}`);
  }
  return parts.join(' ');
}

function queuedMetaText(item) {
  if (!(item.ahead_count > 0)) {
    return `等待 ${item.specialist} 接单…`;
  }
  const offset = item.running_preview ? 1 : 0;
  const pos = Math.max(1, item.ahead_count - offset);
  let text =
    item.ahead_count === 1
      ? '排队第 1 位 · 前面 1 个任务执行中'
      : `排队第 ${pos} 位 · 前面还有 ${item.ahead_count} 个任务`;
  if (item.busy_elsewhere) {
    text += ` · ${item.specialist} 正忙其他会话`;
  }
  return text;
}

function rowMetaText(item) {
  if (item.status === 'running') {
    return item.activity || '正在执行…';
  }
  if (item.status === 'queued') {
    return queuedMetaText(item);
  }
  if (item.status === 'need_decision') {
    return '等待牢大拍板后继续';
  }
  if (item.status === 'blocked') {
    return '执行受阻，等待处理';
  }
  if (SETTLED_BOARD_STATUSES.has(item.status)) {
    const sum = String(item.summary || '').replace(/\s+/g, ' ').trim();
    return sum.length > 80 ? sum.slice(0, 80) + '…' : sum;
  }
  return '';
}

function renderBoardRow(row, item) {
  if (row.root.dataset.status !== item.status) {
    row.root.dataset.status = item.status;
    row.root.className = `dispatch-board-row status-${item.status}`;
  }
  row.spec.textContent = item.specialist;
  row.spec.dataset.specialist = item.specialist;
  row.spec.setAttribute('aria-label', `切换到 ${item.specialist}`);
  row.title.textContent = item.title || '（未命名派单任务）';
  row.badge.textContent = ROW_LABELS[item.status] || item.status;
  row.stopBtn.classList.toggle('hidden', !canStopTask(item.status));
  row.stopBtn.dataset.stopTask = item.task_id;
  row.stopBtn.setAttribute('data-stop-task', item.task_id);
  row.stopBtn.setAttribute('aria-label', `停止 ${item.specialist} 的该任务`);
  const meta = rowMetaText(item);
  if (row.meta.textContent !== meta) {
    row.meta.textContent = meta;
  }
}

export class DispatchBoard {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.items = new Map();
    this.rows = new Map();
    this.open = false;
    this.settledExpanded = false;
    this.activeAgent = '';
    this.dock = hooks.dock || doc.getElementById?.('dispatchBoardDock') || null;
    this._tick = (now) => this.renderTimers(now);
    this._fetchTimer = null;
    this.epoch = 0;

    this.root = el(doc, 'section', 'dispatch-board hidden');
    this.root.setAttribute('aria-label', '分身任务列表');

    this.head = el(doc, 'button', 'dispatch-board-head');
    this.head.type = 'button';
    this.head.setAttribute('aria-expanded', 'false');
    this.head.setAttribute('aria-controls', 'dispatchBoardPopover');
    this.head.setAttribute('aria-label', '任务列表');
    this.head.title = '查看任务列表';
    this.headIcon = el(doc, 'span', 'dispatch-board-icon');
    this.headIcon.textContent = '☷';
    this.headIcon.setAttribute('aria-hidden', 'true');
    this.headTitle = el(
      doc,
      'span',
      'dispatch-board-title dispatch-board-label',
      '任务',
    );
    this.headStats = el(doc, 'span', 'dispatch-board-stats');
    this.headChev = el(doc, 'span', 'dispatch-board-chev');
    this.headChev.textContent = '▾';
    this.headChev.setAttribute('aria-hidden', 'true');
    this.head.append(
      this.headIcon,
      this.headTitle,
      this.headStats,
      this.headChev,
    );
    this.head.onclick = () => this.togglePopover();

    this.popoverEl = el(doc, 'div', 'dispatch-board-popover hidden');
    this.popoverEl.id = 'dispatchBoardPopover';
    this.popoverEl.setAttribute('role', 'region');
    this.popoverEl.setAttribute('aria-label', '任务列表面板');
    this.listEl = el(doc, 'div', 'dispatch-board-list');
    this.activeListEl = el(doc, 'div', 'dispatch-board-active');
    this.settledWrapEl = el(doc, 'div', 'dispatch-board-settled hidden');
    this.settledToggleEl = el(doc, 'button', 'dispatch-board-settled-toggle');
    this.settledToggleEl.type = 'button';
    this.settledToggleEl.setAttribute('aria-expanded', 'false');
    this.settledToggleEl.setAttribute(
      'aria-controls',
      'dispatchBoardSettledList',
    );
    this.settledToggleLabel = el(doc, 'span', 'dispatch-board-settled-label');
    this.settledToggleChev = el(
      doc,
      'span',
      'dispatch-board-settled-chev',
      '▸',
    );
    this.settledToggleChev.setAttribute('aria-hidden', 'true');
    this.settledToggleEl.append(
      this.settledToggleLabel,
      this.settledToggleChev,
    );
    this.settledToggleEl.onclick = () => {
      if (this.settledWrapEl.classList.contains('hidden')) {
        return;
      }
      this.settledExpanded = !this.settledExpanded;
      this.syncSettledVisibility();
    };
    this.settledListEl = el(doc, 'div', 'dispatch-board-settled-list hidden');
    this.settledListEl.id = 'dispatchBoardSettledList';
    this.settledWrapEl.append(this.settledToggleEl, this.settledListEl);
    this.emptyEl = el(doc, 'div', 'dispatch-board-empty hidden');
    this.listEl.append(this.activeListEl, this.settledWrapEl, this.emptyEl);
    this.popoverEl.appendChild(this.listEl);
    this.root.append(this.head, this.popoverEl);

    this._onDocPointerDown = (e) => {
      if (!this.open || isWithin(this.root, e?.target)) {
        return;
      }
      this.closePopover();
    };
    doc.addEventListener?.('pointerdown', this._onDocPointerDown);
    this.disposed = false;
  }

  togglePopover() {
    if (this.open) {
      this.closePopover();
      return;
    }
    this.open = true;
    this.renderHead();
  }

  closePopover({ restoreFocus = false } = {}) {
    if (!this.open) {
      return;
    }
    const hadFocus = isWithin(this.popoverEl, this.doc.activeElement);
    this.open = false;
    this.renderHead();
    if (restoreFocus || hadFocus) {
      this.head.focus?.();
    }
  }

  reset() {
    this.epoch += 1;
    const hadFocus = isWithin(this.popoverEl, this.doc.activeElement);
    this.open = false;
    this.settledExpanded = false;
    this.items.clear();
    for (const row of this.rows.values()) {
      row.root.remove();
    }
    this.rows.clear();
    this.render();
    if (hadFocus) {
      this.head.focus?.();
    }
  }

  setAgent(agent) {
    const next = agent || '';
    if (next !== this.activeAgent) {
      this.closePopover();
      this.settledExpanded = false;
    }
    this.activeAgent = next;
    this.render();
  }

  seedFromCards(cards = []) {
    for (const card of cards) {
      const s = card?.state;
      if (!s?.taskId || !s.specialist) continue;
      const key = normalizeDispatchStatus(s.status, s.reportStatus);
      if (!Object.hasOwn(STATUS_ORDER, key)) continue;
      if (!this.items.has(s.taskId)) {
        this.items.set(s.taskId, {
          task_id: s.taskId,
          specialist: s.specialist,
          sender_specialist: s.sender || 'main',
          status: key,
          report_status: s.reportStatus || '',
          mode: s.mode || '',
          title: String(s.goal || '').replace(/\s+/g, ' ').slice(0, 120),
          started_at: s.startedAt || '',
          paused_ms: Number(s.pausedMs) || 0,
          paused_at: s.pausedAt || '',
          created_at: s.createdAt || '',
          queue_position: s.queuePosition || 0,
          ahead_count: s.aheadCount || 0,
          busy_elsewhere: Boolean(s.busyElsewhere),
          running_preview: s.runningPreview || '',
          activity: s.activity || '',
          summary: String(s.summary || '').slice(0, 160),
        });
      }
    }
    this.render();
  }

  pruneSettled(map) {
    let settledCount = 0;
    for (const item of map.values()) {
      if (SETTLED_BOARD_STATUSES.has(item.status)) settledCount += 1;
    }
    if (settledCount <= MAX_SETTLED_ITEMS) return;
    const settled = [...map.values()]
      .filter((it) => SETTLED_BOARD_STATUSES.has(it.status))
      .sort(
        (a, b) =>
          parseTime(a.updated_at || a.created_at) -
          parseTime(b.updated_at || b.created_at),
      );
    for (const old of settled.slice(0, settledCount - MAX_SETTLED_ITEMS)) {
      map.delete(old.task_id);
    }
  }

  applyTasks(tasks = []) {
    this.epoch += 1;
    const next = new Map();
    for (const raw of tasks || []) {
      if (!raw?.task_id) continue;
      const key = normalizeDispatchStatus(raw.status, raw.report_status);
      if (!Object.hasOwn(STATUS_ORDER, key)) continue;
      const prior = this.items.get(raw.task_id);
      const updatedAt = raw.updated_at || raw.completed_at || prior?.updated_at || '';
      if (
        prior &&
        SETTLED_BOARD_STATUSES.has(prior.status) &&
        !SETTLED_BOARD_STATUSES.has(key) &&
        updatedAt &&
        prior.updated_at &&
        parseTime(updatedAt) < parseTime(prior.updated_at)
      ) {
        continue;
      }
      next.set(raw.task_id, {
        task_id: raw.task_id,
        specialist: raw.specialist || '',
        sender_specialist: raw.sender_specialist || 'main',
        status: key,
        report_status: raw.report_status || '',
        mode: raw.mode || '',
        title: cleanBoardTitle(raw.title),
        started_at: raw.started_at || prior?.started_at || '',
        paused_ms: Number(prior?.paused_ms) || 0,
        paused_at: key === 'need_decision' ? prior?.paused_at || '' : '',
        created_at: raw.created_at || prior?.created_at || '',
        updated_at: updatedAt,
        queue_position: Number(raw.queue_position) || 0,
        ahead_count: Number(raw.ahead_count) || 0,
        busy_elsewhere: Boolean(raw.busy_elsewhere),
        running_preview: raw.running_preview || '',
        activity: prior?.activity || '',
        summary: raw.summary_preview
          ? String(raw.summary_preview).slice(0, 160)
          : prior?.summary || '',
      });
    }
    // Retain recently settled rows that the open-task snapshot omits, but let
    // explicit active entries (retry/resume of the same task_id) reactivate.
    for (const [id, prior] of this.items) {
      if (!next.has(id) && SETTLED_BOARD_STATUSES.has(prior.status)) {
        next.set(id, prior);
      }
    }
    this.pruneSettled(next);
    this.items = next;
    this.render();
  }

  upsertFromCard(card) {
    const s = card?.state;
    if (!s?.taskId || !s.specialist) return;
    this.upsert({
      task_id: s.taskId,
      specialist: s.specialist,
      sender_specialist: s.sender || 'main',
      status: s.status,
      report_status: s.reportStatus,
      mode: s.mode,
      title: s.goal || '',
      started_at: s.startedAt,
      paused_ms: s.pausedMs,
      paused_at: s.pausedAt,
      created_at: s.createdAt,
      updated_at: s.updatedAt || s.completedAt,
      queue_position: s.queuePosition,
      ahead_count: s.aheadCount,
      busy_elsewhere: s.busyElsewhere,
      running_preview: s.runningPreview,
      activity: s.activity,
      summary: String(s.summary || '').slice(0, 160),
    });
  }

  upsert(s) {
    this.epoch += 1;
    if (!s?.task_id) return;
    const key = normalizeDispatchStatus(s.status, s.report_status);
    if (!Object.hasOwn(STATUS_ORDER, key)) {
      if (this.items.delete(s.task_id)) this.render();
      return;
    }
    const prior = this.items.get(s.task_id);
    const updatedAt = s.updated_at || prior?.updated_at || '';
    if (
      prior &&
      SETTLED_BOARD_STATUSES.has(prior.status) &&
      !SETTLED_BOARD_STATUSES.has(key) &&
      updatedAt &&
      prior.updated_at &&
      parseTime(updatedAt) < parseTime(prior.updated_at)
    ) {
      return;
    }
    const next = {
      task_id: s.task_id,
      specialist: s.specialist || prior?.specialist || '',
      sender_specialist: s.sender_specialist || prior?.sender_specialist || 'main',
      status: key,
      report_status: s.report_status || '',
      mode: s.mode || prior?.mode || '',
      title:
        cleanBoardTitle(s.title) ||
        prior?.title ||
        '',
      started_at: s.started_at || prior?.started_at || '',
      paused_ms: Number(s.paused_ms ?? prior?.paused_ms) || 0,
      paused_at: key === 'need_decision' ? s.paused_at || prior?.paused_at || '' : '',
      created_at: s.created_at || prior?.created_at || '',
      updated_at: updatedAt,
      queue_position: s.queue_position || prior?.queue_position || 0,
      ahead_count: s.ahead_count || prior?.ahead_count || 0,
      busy_elsewhere: Boolean(s.busy_elsewhere),
      running_preview: s.running_preview || prior?.running_preview || '',
      activity: s.activity || prior?.activity || '',
      summary: String(s.summary || prior?.summary || '').slice(0, 160),
    };
    if (prior && Object.keys(next).every((k) => prior[k] === next[k])) {
      return;
    }
    this.items.set(s.task_id, next);
    this.pruneSettled(this.items);
    this.render();
  }

  setActivity(taskId, text, nowIso = '') {
    this.epoch += 1;
    const item = this.items.get(taskId);
    if (!item) return;
    const nextActivity = String(text || '').slice(0, 120);
    if (item.status !== 'queued' && item.activity === nextActivity) {
      return;
    }
    if (item.status === 'queued') {
      item.status = 'running';
      item.started_at = nowIso || item.started_at || new Date().toISOString();
    }
    item.activity = nextActivity;
    this.render();
  }

  scheduleBoardFetch() {
    if (this._fetchTimer || !this.hooks.fetchBoard) return;
    const epoch = this.epoch;
    this._fetchTimer = setTimeout(() => {
      this._fetchTimer = null;
      Promise.resolve(this.hooks.fetchBoard?.())
        .then((data) => {
          if (this.disposed || this.epoch !== epoch) return;
          if (Array.isArray(data?.dispatch_tasks)) {
            this.applyTasks(data.dispatch_tasks);
            this.hooks.onBoardTasks?.(data.dispatch_tasks);
          }
        })
        .catch(() => {});
    }, 60);
    this._fetchTimer?.unref?.();
  }

  dispose() {
    this.disposed = true;
    this.epoch += 1;
    if (this._fetchTimer) {
      clearTimeout(this._fetchTimer);
      this._fetchTimer = null;
    }
    this.doc.removeEventListener?.('pointerdown', this._onDocPointerDown);
    unregisterDispatchTicker(this._tick);
    this.items.clear();
    this.rows.clear();
    this.root.remove();
    if (this.dock && !this.dock.children.length) {
      this.dock.classList.add('hidden');
    }
  }

  visibleItems() {
    const agent = this.activeAgent;
    const list = [...this.items.values()].filter((it) => {
      return boardVisibleForAgent(it, agent);
    });
    return list.sort((a, b) => {
      const oa = STATUS_ORDER[a.status] ?? 9;
      const ob = STATUS_ORDER[b.status] ?? 9;
      if (oa !== ob) return oa - ob;
      if (a.status === 'queued') {
        const pa = a.queue_position || 999;
        const pb = b.queue_position || 999;
        if (pa !== pb) return pa - pb;
      }
      return parseTime(a.created_at) - parseTime(b.created_at);
    });
  }

  renderHead() {
    // Card-wide summary stays visible even when the focused tab has no rows.
    const summary = summarizeBoardTasks(this.items.values(), 'main');
    const text = summary.summaryText;
    if (this.headStats.textContent !== text) {
      this.headStats.textContent = text;
    }
    const short = compactBoardSummary(summary.counts);
    if (this.headStats.dataset.short !== short) {
      this.headStats.dataset.short = short;
    }
    const label = text ? `任务列表 · ${text}` : '任务列表';
    if (this.head.getAttribute('aria-label') !== label) {
      this.head.setAttribute('aria-label', label);
    }
    this.head.setAttribute('aria-expanded', String(this.open));
    this.root.classList.toggle('is-open', this.open);
    this.popoverEl.classList.toggle('hidden', !this.open);
  }

  syncSettledVisibility() {
    const expanded = String(this.settledExpanded);
    this.settledToggleEl.setAttribute('aria-expanded', expanded);
    const chev = this.settledExpanded ? '▾' : '▸';
    if (this.settledToggleChev.textContent !== chev) {
      this.settledToggleChev.textContent = chev;
    }
    const empty = this.settledWrapEl.classList.contains('hidden');
    const hideList = empty || !this.settledExpanded;
    this.settledListEl.classList.toggle('hidden', hideList);
  }

  renderSettledToggle(items) {
    const failed = items.filter((it) => it.status === 'failed').length;
    const failPart = failed ? `（含 ${failed} 条失败）` : '';
    const label = `已结束 · ${items.length} 条${failPart}`;
    if (this.settledToggleLabel.textContent !== label) {
      this.settledToggleLabel.textContent = label;
    }
    this.settledToggleEl.classList.toggle('has-failed', failed > 0);
    this.settledToggleEl.dataset.failedCount = String(failed);
    this.settledWrapEl.classList.toggle('hidden', !items.length);
    this.syncSettledVisibility();
  }

  ensureRow(item) {
    let row = this.rows.get(item.task_id);
    if (row) return row;
    const doc = this.doc;
    const root = el(doc, 'div', 'dispatch-board-row');
    root.dataset.taskId = item.task_id;
    root.setAttribute('role', 'button');
    root.tabIndex = 0;
    const dot = el(doc, 'span', 'dispatch-board-dot');
    dot.setAttribute('aria-hidden', 'true');
    const spec = el(doc, 'button', 'dispatch-board-spec');
    spec.type = 'button';
    spec.onclick = (e) => {
      e?.stopPropagation?.();
      const cur = this.items.get(item.task_id);
      if (cur?.specialist) this.hooks.onSwitch?.(cur.specialist);
    };
    const main = el(doc, 'div', 'dispatch-board-main');
    const title = el(doc, 'div', 'dispatch-board-name');
    const meta = el(doc, 'div', 'dispatch-board-meta');
    main.append(title, meta);
    const right = el(doc, 'div', 'dispatch-board-right');
    const badge = el(doc, 'span', 'dispatch-board-badge');
    const dur = el(doc, 'span', 'dispatch-board-dur');
    const stopBtn = el(doc, 'button', 'dispatch-board-stop hidden', '⏹ 停止');
    stopBtn.type = 'button';
    stopBtn.title = '只停止该任务（不影响同卡其他分身，文件改动不丢失）';
    stopBtn.onclick = (e) => {
      e?.stopPropagation?.();
      const cur = this.items.get(item.task_id);
      if (cur && canStopTask(cur.status)) {
        this.hooks.onStopTask?.(cur.task_id);
      }
    };
    right.append(badge, dur, stopBtn);
    root.append(dot, spec, main, right);
    const locate = () => {
      this.closePopover();
      this.hooks.onLocate?.(item.task_id);
    };
    root.onclick = (e) => {
      if (e?.target?.closest?.('button')) {
        return;
      }
      locate();
    };
    root.onkeydown = (e) => {
      if (e?.target !== root) {
        return;
      }
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        locate();
      }
    };
    row = { root, dot, spec, title, meta, badge, dur, stopBtn };
    this.rows.set(item.task_id, row);
    return row;
  }

  renderTimers(now = Date.now()) {
    let hasRunning = false;
    for (const [id, row] of this.rows) {
      const item = this.items.get(id);
      if (!item) continue;
      if (item.status === 'running') {
        hasRunning = true;
        const start = parseTime(item.started_at);
        const paused = Number(item.paused_ms) || 0;
        row.dur.textContent = start
          ? formatDispatchElapsed(Math.max(0, now - start - paused))
          : '…';
      } else if (row.dur.textContent) {
        row.dur.textContent = '';
      }
    }
    if (!hasRunning) {
      for (const it of this.items.values()) {
        if (it.status === 'running') {
          hasRunning = true;
          break;
        }
      }
    }
    if (hasRunning) registerDispatchTicker(this._tick);
    else unregisterDispatchTicker(this._tick);
  }

  placeRows(container, items) {
    items.forEach((item, idx) => {
      const row = this.ensureRow(item);
      renderBoardRow(row, item);
      if (container.children[idx] !== row.root) {
        row.root.remove();
        container.insertBefore(row.root, container.children[idx] || null);
      }
    });
  }

  restoreFocusIfHidden(prevFocus, hadPanelFocus) {
    if (!hadPanelFocus || isShownWithin(this.popoverEl, prevFocus)) {
      return;
    }
    const showSettled =
      this.open && !this.settledWrapEl.classList.contains('hidden');
    const target = showSettled ? this.settledToggleEl : this.head;
    target.focus?.();
  }

  renderEmptyState(list, hasAny) {
    const showEmpty = hasAny && !list.length;
    const who =
      this.activeAgent && this.activeAgent !== 'main'
        ? this.activeAgent
        : '当前视角';
    const stats = this.headStats.textContent;
    const emptyText = showEmpty
      ? `${who} 暂无任务${stats ? ' · 全卡 ' + stats : ''}`
      : '';
    if (this.emptyEl.textContent !== emptyText) {
      this.emptyEl.textContent = emptyText;
    }
    this.emptyEl.classList.toggle('hidden', !showEmpty);
  }

  render() {
    const prevFocus = this.doc.activeElement;
    const hadPanelFocus = isWithin(this.popoverEl, prevFocus);
    const list = this.visibleItems();
    const isActive = (it) => !SETTLED_BOARD_STATUSES.has(it.status);
    const activeItems = list.filter(isActive);
    const settledItems = list.filter((it) => !isActive(it));
    const hasAny = this.items.size > 0;
    if (!hasAny) {
      this.open = false;
    }
    this.root.classList.toggle('hidden', !hasAny);
    if (this.dock && this.root.parentNode === this.dock) {
      this.dock.classList.toggle('hidden', !hasAny);
    }
    this.renderHead();
    this.renderSettledToggle(settledItems);
    this.renderEmptyState(list, hasAny);
    const alive = new Set(list.map((it) => it.task_id));
    for (const [id, row] of this.rows) {
      if (!alive.has(id)) {
        row.root.remove();
        this.rows.delete(id);
      }
    }
    this.placeRows(this.activeListEl, activeItems);
    this.placeRows(this.settledListEl, settledItems);
    if (hasAny) {
      this.renderTimers();
    } else {
      unregisterDispatchTicker(this._tick);
    }
    this.restoreFocusIfHidden(prevFocus, hadPanelFocus);
  }
}
