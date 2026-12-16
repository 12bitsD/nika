import {
  formatDispatchElapsed,
  normalizeDispatchStatus,
  registerDispatchTicker,
  unregisterDispatchTicker,
} from './dispatch_card.js';
import { canStopTask } from './task_stop_state.js';

const STATUS_ORDER = Object.freeze({
  running: 0,
  need_decision: 1,
  queued: 2,
});

const ROW_LABELS = Object.freeze({
  running: '执行中',
  queued: '排队中',
  need_decision: '待拍板',
  blocked: '受阻',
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

export class DispatchBoard {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.items = new Map();
    this.rows = new Map();
    this.collapsed = false;
    this.activeAgent = '';
    this._tick = (now) => this.renderTimers(now);
    this._fetchTimer = null;
    this.epoch = 0;

    this.root = el(doc, 'section', 'dispatch-board hidden');
    this.root.setAttribute('aria-label', '分身任务列表');

    this.head = el(doc, 'button', 'dispatch-board-head');
    this.head.type = 'button';
    this.head.setAttribute('aria-expanded', 'true');
    this.headIcon = el(doc, 'span', 'dispatch-board-icon');
    this.headIcon.textContent = '☷';
    this.headIcon.setAttribute('aria-hidden', 'true');
    this.headTitle = el(doc, 'span', 'dispatch-board-title', '任务列表');
    this.headStats = el(doc, 'span', 'dispatch-board-stats');
    this.headChev = el(doc, 'span', 'dispatch-board-chev');
    this.headChev.textContent = '▸';
    this.headChev.setAttribute('aria-hidden', 'true');
    this.head.append(this.headIcon, this.headTitle, this.headStats, this.headChev);
    this.head.onclick = () => {
      this.collapsed = !this.collapsed;
      this.renderHead();
    };

    this.listEl = el(doc, 'div', 'dispatch-board-list');
    this.root.append(this.head, this.listEl);
  }

  setAgent(agent) {
    this.activeAgent = agent || '';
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
        });
      }
    }
    this.render();
  }

  applyTasks(tasks = []) {
    this.epoch += 1;
    const next = new Map();
    for (const raw of tasks || []) {
      if (!raw?.task_id) continue;
      const key = normalizeDispatchStatus(raw.status, raw.report_status);
      if (!Object.hasOwn(STATUS_ORDER, key)) continue;
      const prior = this.items.get(raw.task_id);
      next.set(raw.task_id, {
        task_id: raw.task_id,
        specialist: raw.specialist || '',
        sender_specialist: raw.sender_specialist || 'main',
        status: key,
        report_status: raw.report_status || '',
        mode: raw.mode || '',
        title: String(raw.title || '').replace(/\s+/g, ' ').slice(0, 120),
        started_at: raw.started_at || prior?.started_at || '',
        paused_ms: Number(prior?.paused_ms) || 0,
        paused_at: key === 'need_decision' ? prior?.paused_at || '' : '',
        created_at: raw.created_at || prior?.created_at || '',
        queue_position: Number(raw.queue_position) || 0,
        ahead_count: Number(raw.ahead_count) || 0,
        busy_elsewhere: Boolean(raw.busy_elsewhere),
        running_preview: raw.running_preview || '',
        activity: prior?.activity || '',
      });
    }
    this.items = next;
    this.render();
  }

  upsertFromCard(card) {
    this.epoch += 1;
    const s = card?.state;
    if (!s?.taskId || !s.specialist) return;
    const key = normalizeDispatchStatus(s.status, s.reportStatus);
    if (!Object.hasOwn(STATUS_ORDER, key)) {
      if (this.items.delete(s.taskId)) this.render();
      return;
    }
    const prior = this.items.get(s.taskId);
    const next = {
      task_id: s.taskId,
      specialist: s.specialist,
      sender_specialist: s.sender || 'main',
      status: key,
      report_status: s.reportStatus || '',
      mode: s.mode || '',
      title:
        String(s.goal || '').replace(/\s+/g, ' ').slice(0, 120) ||
        prior?.title ||
        '',
      started_at: s.startedAt || prior?.started_at || '',
      paused_ms: Number(s.pausedMs ?? prior?.paused_ms) || 0,
      paused_at: key === 'need_decision' ? s.pausedAt || prior?.paused_at || '' : '',
      created_at: s.createdAt || prior?.created_at || '',
      queue_position: s.queuePosition || prior?.queue_position || 0,
      ahead_count: s.aheadCount || prior?.aheadCount || 0,
      busy_elsewhere: Boolean(s.busyElsewhere),
      running_preview: s.runningPreview || prior?.runningPreview || '',
      activity: s.activity || prior?.activity || '',
    };
    if (prior && Object.keys(next).every((k) => prior[k] === next[k])) {
      return;
    }
    this.items.set(s.taskId, next);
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
          if (this.epoch !== epoch) return;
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
    if (this._fetchTimer) {
      clearTimeout(this._fetchTimer);
      this._fetchTimer = null;
    }
    unregisterDispatchTicker(this._tick);
    this.items.clear();
    this.rows.clear();
  }

  visibleItems() {
    const agent = this.activeAgent;
    const list = [...this.items.values()].filter((it) => {
      if (!agent) return true;
      return (it.sender_specialist || 'main') === agent;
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
    const counts = { running: 0, queued: 0, waiting: 0 };
    for (const it of this.visibleItems()) {
      if (it.status === 'running') counts.running += 1;
      else if (it.status === 'queued') counts.queued += 1;
      else if (it.status === 'need_decision') counts.waiting += 1;
    }
    const parts = [];
    if (counts.running) parts.push(`${counts.running} 执行中`);
    if (counts.queued) parts.push(`${counts.queued} 排队`);
    if (counts.waiting) parts.push(`${counts.waiting} 待处理`);
    this.headStats.textContent = parts.join(' · ');
    this.head.setAttribute('aria-expanded', String(!this.collapsed));
    this.root.classList.toggle('is-collapsed', this.collapsed);
    this.listEl.classList.toggle('hidden', this.collapsed);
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
    const locate = () => this.hooks.onLocate?.(item.task_id);
    root.onclick = () => locate();
    root.onkeydown = (e) => {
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
    for (const item of this.visibleItems()) {
      const row = this.rows.get(item.task_id);
      if (!row) continue;
      if (item.status === 'running') {
        hasRunning = true;
        const start = parseTime(item.started_at);
        const paused = Number(item.paused_ms) || 0;
        row.dur.textContent = start
          ? formatDispatchElapsed(Math.max(0, now - start - paused))
          : '…';
      } else {
        row.dur.textContent = '';
      }
    }
    if (hasRunning) registerDispatchTicker(this._tick);
    else unregisterDispatchTicker(this._tick);
  }

  render() {
    const list = this.visibleItems();
    this.root.classList.toggle('hidden', list.length === 0);
    this.renderHead();
    if (!list.length) {
      unregisterDispatchTicker(this._tick);
      for (const row of this.rows.values()) row.root.remove();
      this.rows.clear();
      return;
    }
    const alive = new Set(list.map((it) => it.task_id));
    for (const [id, row] of this.rows) {
      if (!alive.has(id)) {
        row.root.remove();
        this.rows.delete(id);
      }
    }
    let prev = null;
    for (const item of list) {
      const row = this.ensureRow(item);
      if (row.root.dataset.status !== item.status) {
        row.root.dataset.status = item.status;
        row.root.className = `dispatch-board-row status-${item.status}`;
      }
      row.spec.textContent = item.specialist;
      row.spec.dataset.specialist = item.specialist;
      row.spec.setAttribute('aria-label', `切换到 ${item.specialist}`);
      row.title.textContent = item.title || '（未命名派单任务）';
      row.badge.textContent = ROW_LABELS[item.status] || item.status;
      const stoppable = canStopTask(item.status);
      row.stopBtn.classList.toggle('hidden', !stoppable);
      row.stopBtn.dataset.stopTask = item.task_id;
      row.stopBtn.setAttribute('data-stop-task', item.task_id);
      row.stopBtn.setAttribute('aria-label', `停止 ${item.specialist} 的该任务`);

      let meta = '';
      if (item.status === 'running') {
        meta = item.activity || '正在执行…';
      } else if (item.status === 'queued') {
        if (item.ahead_count > 0) {
          const pos = Math.max(1, item.ahead_count - (item.running_preview ? 1 : 0));
          meta =
            item.ahead_count === 1
              ? '排队第 1 位 · 前面 1 个任务执行中'
              : `排队第 ${pos} 位 · 前面还有 ${item.ahead_count} 个任务`;
          if (item.busy_elsewhere) meta += ` · ${item.specialist} 正忙其他会话`;
        } else {
          meta = `等待 ${item.specialist} 接单…`;
        }
      } else if (item.status === 'need_decision') {
        meta = '等待牢大拍板后继续';
      } else if (item.status === 'blocked') {
        meta = '执行受阻，等待处理';
      }
      row.meta.textContent = meta;

      if (prev) {
        if (prev.root.nextSibling !== row.root) {
          this.listEl.insertBefore(row.root, prev.root.nextSibling);
        }
      } else if (this.listEl.firstChild !== row.root) {
        this.listEl.insertBefore(row.root, this.listEl.firstChild);
      }
      prev = row;
    }
    this.renderTimers();
  }
}
