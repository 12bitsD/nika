// Pure monotonic thread metadata & run-latch store (no DOM, no sockets).
// Server snapshots carry (epoch, activity_seq) read from one WAL transaction;
// live SSE events advance per-thread stamps/watermarks so an older or
// same-watermark in-flight poll can never clobber fresher live state.
import {
  applyThreadActivityPayload,
  mergeSlimActivityRow,
} from './store.js';
import { TERMINAL_TASK_STATUS_SET } from './task_status.js';

// RunLatch also treats the state_sync pseudo-state 'stopped' as settled.
export const TERMINAL_RUN_STATUSES = new Set([
  ...TERMINAL_TASK_STATUS_SET,
  'stopped',
]);

const MAX_RUN_LATCHES = 64;

const ACTIVITY_KEYS = [
  'activity_state', 'running_count', 'queued_count', 'waiting_count',
  'has_waiting', 'running_specs', 'active_task_id',
];

const LIFECYCLE_KINDS = new Set([
  'task_started', 'final', 'agent_report', 'error', 'need_decision',
]);

const IDLE_ACTIVITY = Object.freeze({
  activity_state: 'idle',
  running_count: 0,
  queued_count: 0,
  waiting_count: 0,
  has_waiting: false,
  running_specs: Object.freeze([]),
  active_task_id: null,
});

function numSeq(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
}

function parseMs(v) {
  if (!v) return NaN;
  const t = Date.parse(v);
  return Number.isFinite(t) ? t : NaN;
}

export function isResumePayload(p) {
  if (!p || typeof p !== 'object') return false;
  return p.state === 'resumed'
    || (p.state === 'decided' && Boolean(p.decision) && p.decision !== 'reject');
}

export function terminalEventStatus(ev) {
  const p = ev?.payload || {};
  if (ev?.kind === 'final') {
    return p.alert_reason === 'blocked' ? 'blocked' : 'done';
  }
  if (ev?.kind === 'agent_report') {
    const rep = p.report_status || p.status || '';
    if (rep === 'need_decision') return '';
    return rep === 'blocked' ? 'blocked' : 'done';
  }
  if (ev?.kind === 'error') return 'failed';
  if (ev?.kind === 'state_sync') {
    const s = String(p.state || '');
    if (s === 'blocked' || s === 'interrupted' || s === 'stopped') return s;
    if (s === 'settled') return 'done';
    if (s === 'decided' && p.decision === 'reject') return 'stopped';
  }
  return '';
}

export class ThreadStore {
  constructor() {
    this.retiredEpochs = new Set();
    this.reset();
  }

  reset() {
    this.epoch = '';
    this.maxSeq = 0;
    this.stamp = 0;
    this.lastActivityChanged = false;
    this.retiredEpochs.clear();
    this.entries?.clear();
    this.runs?.clear();
    this.entries = new Map();
    this.runs = new Map();
  }

  adoptEpoch(epoch) {
    const ep = String(epoch || '');
    if (!ep) return false;
    if (this.retiredEpochs.has(ep)) return null;
    if (!this.epoch) {
      this.epoch = ep;
      return false;
    }
    if (ep === this.epoch) return false;
    this.retiredEpochs.add(this.epoch);
    while (this.retiredEpochs.size > 16) {
      this.retiredEpochs.delete(this.retiredEpochs.values().next().value);
    }
    this.maxSeq = 0;
    this.stamp = 0;
    this.lastActivityChanged = false;
    this.entries.clear();
    this.runs.clear();
    this.epoch = ep;
    return true;
  }

  threadSeq(tk) {
    return this.entries.get(tk)?.lastSseSeq || 0;
  }

  threadStamp(tk) {
    return this.entries.get(tk)?.stamp || 0;
  }

  localGen(tk) {
    return this.entries.get(tk)?.localGen || 0;
  }

  bumpLocal(tk) {
    if (!tk) return 0;
    const entry = this._entry(tk);
    entry.localGen += 1;
    entry.stamp = ++this.stamp;
    entry.activitySub = entry.stamp;
    return entry.localGen;
  }

  bindRows(rows) {
    for (const row of rows || []) {
      if (row?.thread_key) this._entry(row.thread_key, row);
    }
  }

  _entry(tk, fallbackRow = null) {
    let entry = this.entries.get(tk);
    if (!entry) {
      entry = {
        row: fallbackRow || null,
        activitySeq: 0,
        activitySub: 0,
        stamp: 0,
        lastSseSeq: 0,
        localGen: 0,
        titleSeq: 0,
        titleStamp: 0,
        titleUpdatedAt: String(fallbackRow?.updated_at || ''),
        specDone: new Map(),
        activeBySpec: new Map(),
      };
      this.entries.set(tk, entry);
    } else if (fallbackRow) {
      entry.row = fallbackRow;
    }
    return entry;
  }

  _canApplyActivity(entry, S, startStamp) {
    if (entry.stamp > startStamp) return false;
    if (!S) return entry.activitySeq === 0 && entry.activitySub === 0;
    return S > entry.activitySeq
      || (S === entry.activitySeq && entry.activitySub === 0);
  }

  mergeThreads(
    data,
    { rows = null, startStamp = Infinity, preserveMissing = false } = {},
  ) {
    const epochChanged = this.adoptEpoch(data?.epoch);
    if (epochChanged === null) {
      return { threads: null, dropped: true, epochChanged: false };
    }
    const S = numSeq(data?.activity_seq);
    if (S) this.maxSeq = Math.max(this.maxSeq, S);
    const existingRows = rows ? Array.from(rows) : [];
    this.bindRows(existingRows);
    const out = [];
    const seen = new Set();
    for (const inc of data?.threads || []) {
      const tk = inc?.thread_key;
      if (!tk) continue;
      seen.add(tk);
      const entry = this._entry(tk);
      const prev = entry.row;
      const next = { ...inc };
      if (this._canApplyActivity(entry, S, startStamp)) {
        entry.activitySeq = S;
        entry.activitySub = 0;
      } else if (prev) {
        for (const k of ACTIVITY_KEYS) {
          if (k in prev) next[k] = prev[k];
        }
      }
      const incUpd = String(inc.updated_at || '');
      const prevUpd = String(prev?.updated_at || '');
      const floorUpd = String(entry.titleUpdatedAt || '');
      const titleStale = entry.titleStamp > startStamp
        || Boolean(S && entry.titleSeq && S < entry.titleSeq)
        || Boolean(incUpd && floorUpd && incUpd < floorUpd)
        || Boolean(prev && incUpd && prevUpd && incUpd < prevUpd);
      if (titleStale && prev) {
        next.title = prev.title;
        next.custom_title = prev.custom_title;
        if (prevUpd > incUpd) next.updated_at = prevUpd;
      } else if (incUpd && incUpd > floorUpd) {
        entry.titleUpdatedAt = incUpd;
      }
      const row = prev ? Object.assign(prev, next) : next;
      entry.row = row;
      out.push(row);
    }
    if (preserveMissing) {
      for (const row of existingRows) {
        const tk = row?.thread_key;
        if (!tk || seen.has(tk) || row.archived_at || row.purged_at) continue;
        const entry = this._entry(tk, row);
        if (entry.stamp > startStamp || (S && entry.activitySeq > S)) {
          out.push(entry.row);
        }
      }
    }
    return { threads: out, epochChanged };
  }

  mergeSlimActivity(data, { rows = null, startStamp = Infinity } = {}) {
    const epochChanged = this.adoptEpoch(data?.epoch);
    if (epochChanged === null) {
      return { changed: new Set(), dropped: true, epochChanged: false };
    }
    const S = numSeq(data?.activity_seq);
    if (S) this.maxSeq = Math.max(this.maxSeq, S);
    const list = rows
      ? Array.from(rows)
      : [...this.entries.values()].map((e) => e.row).filter(Boolean);
    const activity = data?.activity || {};
    const changed = new Set();
    for (const row of list) {
      const tk = row?.thread_key;
      if (!tk) continue;
      const entry = this._entry(tk, row);
      if (!this._canApplyActivity(entry, S, startStamp)) continue;
      const payload = Object.prototype.hasOwnProperty.call(activity, tk)
        ? activity[tk]
        : IDLE_ACTIVITY;
      if (mergeSlimActivityRow(row, payload)) changed.add(tk);
      entry.activitySeq = S;
      entry.activitySub = 0;
    }
    return { changed, epochChanged };
  }

  mergeHistoryActivity(tk, data, { row = null, startStamp = Infinity } = {}) {
    const epochChanged = this.adoptEpoch(data?.epoch);
    if (epochChanged === null) {
      return { applied: false, dropped: true, epochChanged: false };
    }
    const S = numSeq(data?.activity_seq ?? data?.latest_seq);
    if (S) this.maxSeq = Math.max(this.maxSeq, S);
    const entry = this._entry(tk, row);
    for (const turn of data?.turns || []) {
      if (!turn?.task_id || !TERMINAL_RUN_STATUSES.has(turn.status)) continue;
      const tSeq = numSeq(turn.last_seq);
      const prev = this.runLatch(tk, turn.task_id);
      if (!prev || !prev.seq || !tSeq || tSeq >= prev.seq) {
        this.latchRun(tk, turn.task_id, {
          status: turn.status,
          seq: tSeq,
          settledAt: turn.completed_at || turn.updated_at || '',
          startedAt: turn.started_at || '',
          specialist: turn.specialist || '',
        });
      }
    }
    if (!this._canApplyActivity(entry, S, startStamp)) {
      return { applied: false, epochChanged };
    }
    if (entry.row && data?.thread_activity) {
      applyThreadActivityPayload(entry.row, data.thread_activity);
    }
    entry.activitySeq = S;
    entry.activitySub = 0;
    return { applied: true, epochChanged };
  }

  applySseActivity(tk, detail, { seq = 0, row = null } = {}) {
    const s = numSeq(seq);
    if (s) this.maxSeq = Math.max(this.maxSeq, s);
    const entry = this._entry(tk, row);
    if (s && entry.activitySeq) {
      if (s < entry.activitySeq) return false;
      if (s === entry.activitySeq && entry.activitySub === 0) return false;
    }
    entry.stamp = ++this.stamp;
    entry.activitySub = entry.stamp;
    if (s) {
      entry.lastSseSeq = Math.max(entry.lastSseSeq, s);
      entry.activitySeq = Math.max(entry.activitySeq, s);
    }
    this.lastActivityChanged = Boolean(
      entry.row && detail && applyThreadActivityPayload(entry.row, detail),
    );
    return true;
  }

  noteLifecycle(tk, seq = 0) {
    if (!tk) return;
    const s = numSeq(seq);
    if (s) this.maxSeq = Math.max(this.maxSeq, s);
    const entry = this._entry(tk);
    entry.stamp = ++this.stamp;
    entry.activitySub = entry.stamp;
    if (s) entry.lastSseSeq = Math.max(entry.lastSseSeq, s);
  }

  applyTitle(tk, payload, { seq = 0, createdAt = '', row = null } = {}) {
    const entry = this._entry(tk, row);
    const s = numSeq(seq);
    if (s) this.maxSeq = Math.max(this.maxSeq, s);
    if (s && entry.titleSeq && s < entry.titleSeq) return false;
    entry.titleStamp = ++this.stamp;
    if (s) entry.titleSeq = Math.max(entry.titleSeq, s);
    if (createdAt && createdAt > entry.titleUpdatedAt) {
      entry.titleUpdatedAt = createdAt;
    } else if (!createdAt && entry.row?.updated_at) {
      const now = new Date().toISOString();
      if (now > entry.titleUpdatedAt) entry.titleUpdatedAt = now;
    }
    return true;
  }

  applyGlobalSnapshot(snap) {
    const epochChanged = this.adoptEpoch(snap?.epoch);
    if (epochChanged === null) {
      return { epochChanged: false, dropped: true, cursor: 0 };
    }
    const cursor = numSeq(snap?.cursor ?? snap?.seq);
    if (cursor) this.maxSeq = Math.max(this.maxSeq, cursor);
    for (const t of snap?.tasks || []) {
      const tk = t?.thread_key;
      if (!tk) continue;
      if (TERMINAL_RUN_STATUSES.has(t.status)) {
        this.latchRun(tk, t.task_id, {
          status: t.status,
          specialist: t.specialist || '',
        });
      } else {
        this.noteLifecycle(tk, cursor);
      }
    }
    return { epochChanged, cursor };
  }

  _runs(tk) {
    let m = this.runs.get(tk);
    if (!m) {
      m = new Map();
      this.runs.set(tk, m);
    }
    return m;
  }

  runLatch(tk, taskId) {
    if (!taskId) return null;
    return this.runs.get(tk)?.get(taskId) || null;
  }

  clearRunLatch(tk, taskId) {
    if (taskId) this.runs.get(tk)?.delete(taskId);
  }

  latchRun(
    tk,
    taskId,
    { status = 'done', seq = 0, settledAt = '', startedAt = '', specialist = '' } = {},
  ) {
    if (!taskId || !TERMINAL_RUN_STATUSES.has(status)) return;
    const m = this._runs(tk);
    const prev = m.get(taskId);
    const s = numSeq(seq);
    const next = {
      status,
      seq: Math.max(prev?.seq || 0, s),
      settledAt: settledAt || prev?.settledAt || '',
      startedAt: startedAt || prev?.startedAt || '',
    };
    m.delete(taskId);
    m.set(taskId, next);
    while (m.size > MAX_RUN_LATCHES) {
      m.delete(m.keys().next().value);
    }
    if (specialist) {
      this.latchSpecialistFloor(tk, specialist, {
        seq: s,
        settledAt: next.settledAt,
      });
    }
  }

  latchSpecialistFloor(tk, specialist, { seq = 0, settledAt = '' } = {}) {
    if (!specialist) return;
    const entry = this._entry(tk);
    const s = numSeq(seq);
    const prev = entry.specDone.get(specialist) || { seq: 0, settledAt: '' };
    entry.specDone.set(specialist, {
      seq: Math.max(prev.seq, s),
      settledAt: settledAt || prev.settledAt,
    });
  }

  isStaleRunEvent(tk, ev) {
    const p = ev?.payload || {};
    const seq = numSeq(ev?.seq);
    const tid = ev?.task_id || p.task_id || '';
    const latch = this.runLatch(tk, tid);
    if (isResumePayload(p)) {
      return Boolean(seq && latch?.seq && seq < latch.seq);
    }
    const settledMs0 = parseMs(latch?.settledAt);
    const evMs0 = parseMs(ev?.created_at);
    const notBeforeSettle = !(
      Number.isFinite(settledMs0)
      && Number.isFinite(evMs0)
      && evMs0 < settledMs0
    );
    const explicitRestart =
      ev?.kind === 'task_started'
      || (ev?.kind === 'state_sync' && p.state === 'running')
      || p.status === 'running';
    if (explicitRestart && notBeforeSettle && seq && latch?.seq && seq > latch.seq) {
      // Watchdog / runner restarted this task_id in place (started_at may be
      // unchanged); a run-start strictly newer than the terminal latch (and not
      // timestamped before settle) is live.
      return false;
    }
    if (latch) {
      if (seq && latch.seq && seq <= latch.seq) return true;
      const settledMs = parseMs(latch.settledAt);
      const startedMs = parseMs(p.started_at);
      if (Number.isFinite(settledMs)) {
        if (Number.isFinite(startedMs) && startedMs <= settledMs) return true;
        if (!p.started_at) {
          const evMs = parseMs(ev?.created_at);
          if (Number.isFinite(evMs) && evMs < settledMs) return true;
          if (!Number.isFinite(evMs) && latch.seq && !seq) return true;
        }
      }
    }
    // Specialist floor applies ONLY to events without an explicit task_id;
    // a distinct new task_id never inherits an older task's seq/terminal latch.
    if (!tid) {
      const spec = ev?.specialist || p.specialist || '';
      const floor = spec ? this.entries.get(tk)?.specDone?.get(spec) : null;
      if (floor && seq && floor.seq && seq < floor.seq) return true;
    }
    return false;
  }

  shouldReopenTerminal(
    tk,
    ev,
    { terminal = false, isBlocked = false, settledAt = '', runStartedAt = '' } = {},
  ) {
    const p = ev?.payload || {};
    const seq = numSeq(ev?.seq);
    const latch = this.runLatch(tk, ev?.task_id || p.task_id || '');
    if (isResumePayload(p)) {
      return !(seq && latch?.seq && seq < latch.seq);
    }
    const settledMs0 = parseMs(latch?.settledAt || settledAt);
    const evMs0 = parseMs(ev?.created_at);
    // A restart needs its own clock at or after the settle time: an event with
    // no timestamp (or one dated before the settle) is a stale echo.
    const notBeforeSettle = !Number.isFinite(settledMs0)
      || (Number.isFinite(evMs0) && evMs0 >= settledMs0);
    // A run-start needs its own clock (`started_at`) or a `task_started` event:
    // a bare state_sync 'running' after a final is a stale echo, not a restart.
    const explicitRestart =
      ev?.kind === 'task_started'
      || (
        Boolean(p.started_at)
        && (
          p.state === 'running'
          || p.status === 'running'
          || p.status === 'queued'
          || p.state === 'queued'
        )
      );
    if (explicitRestart && notBeforeSettle && seq && latch?.seq && seq > latch.seq) {
      return true;
    }
    if (this.isStaleRunEvent(tk, ev)) return false;
    if (!terminal) return true;
    const authSettled = latch?.settledAt || '';
    const settledMs = parseMs(authSettled);
    const startedMs = parseMs(p.started_at);
    if (Number.isFinite(startedMs)) {
      const refMs = Number.isFinite(settledMs)
        ? settledMs
        : parseMs(settledAt || runStartedAt || latch?.startedAt);
      return Number.isFinite(refMs) ? startedMs > refMs : true;
    }
    if (!isBlocked) return false;
    if (Number.isFinite(settledMs)) {
      const evMs = parseMs(ev?.created_at);
      if (!Number.isFinite(evMs)) return false;
      return seq && latch?.seq && seq > latch.seq
        ? evMs >= settledMs
        : evMs > settledMs;
    }
    return !(latch?.seq && (!seq || seq <= latch.seq));
  }

  applySseEvent(tk, ev, { row = null } = {}) {
    if (!ev) return;
    const s = numSeq(ev.seq);
    if (s) {
      this.maxSeq = Math.max(this.maxSeq, s);
      if (tk) {
        const e = this._entry(tk, row);
        e.lastSseSeq = Math.max(e.lastSseSeq, s);
      }
    }
    const p = ev.payload || {};
    if (ev.kind === 'title_updated') {
      this.applyTitle(tk, p, { seq: s, createdAt: ev.created_at || '', row });
      return;
    }
    const term = terminalEventStatus(ev);
    const tid = ev.task_id || p.task_id || '';
    const spec = ev.specialist || p.specialist || '';
    if (term) {
      if (tid) {
        this.latchRun(tk, tid, {
          status: term,
          seq: s,
          settledAt: ev.created_at || '',
          startedAt: p.started_at || '',
          specialist: spec,
        });
        const entry = this.entries.get(tk);
        if (entry?.activeBySpec.get(spec) === tid) {
          entry.activeBySpec.delete(spec);
        }
      } else if (tk) {
        const entry = this._entry(tk);
        for (const [sp, activeTid] of entry.activeBySpec) {
          if (!spec || sp === spec) {
            this.latchRun(tk, activeTid, {
              status: term,
              seq: s,
              settledAt: ev.created_at || '',
              specialist: sp,
            });
            entry.activeBySpec.delete(sp);
          }
        }
        if (spec) {
          this.latchSpecialistFloor(tk, spec, {
            seq: s,
            settledAt: ev.created_at || '',
          });
        }
      }
    } else if (
      tid
      && (ev.kind === 'task_started' || p.state === 'running' || p.state === 'queued')
      && !this.isStaleRunEvent(tk, ev)
    ) {
      if (spec && tk) this._entry(tk).activeBySpec.set(spec, tid);
    }
    if (ev.kind === 'state_sync' && s) {
      for (const item of [...(p.agents || []), ...(p.dispatch_tasks || [])]) {
        if (item?.task_id && TERMINAL_RUN_STATUSES.has(item.status)) {
          this.latchRun(tk, item.task_id, {
            status: item.status,
            seq: s,
            settledAt: item.completed_at || item.updated_at || '',
            startedAt: item.started_at || '',
            specialist: item.specialist || '',
          });
        }
      }
    }
    if (p.thread_activity) {
      this.applySseActivity(tk, p.thread_activity, { seq: s, row });
    } else if (
      LIFECYCLE_KINDS.has(ev.kind)
      || (ev.kind === 'state_sync' && p.state !== 'switched' && p.state !== 'notice')
    ) {
      this.noteLifecycle(tk, s);
    }
  }
}

export const threadStore = new ThreadStore();
