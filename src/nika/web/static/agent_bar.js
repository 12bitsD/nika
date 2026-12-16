import { postControl } from './controls.js';
import {
  createTouchPickerState,
  describeAgentTab,
  pickAgentTabStatus,
  stepTouchPicker,
} from './orchestration_state.js';
import { HIDDEN_AGENTS, transitionAgentFocus } from './session_state.js';
import { AGENTS } from './store.js';
import {
  TERMINAL_RUN_STATUSES,
  isResumePayload,
  terminalEventStatus,
  threadStore,
} from './thread_store.js';

const CLOSED_STATES = new Set(['stopped', 'interrupted', 'archived', 'blocked']);
const SETTLED_KINDS = new Set(['final', 'agent_report', 'error']);
const LIFECYCLE_KINDS = new Set([
  'task_started', 'final', 'error', 'agent_report', 'need_decision', 'state_sync',
]);

function presenceOf(agent) {
  return {
    busyElsewhere: Boolean(agent.busy_elsewhere),
    runningPreview: String(agent.running_preview || ''),
    queuePosition: Number(agent.queue_position) || 0,
    aheadCount: Number(agent.ahead_count) || 0,
    localQueuedCount: Number(agent.local_queued_count) || 0,
  };
}

function visualStatus(status, presence) {
  if (status === 'running' || status === 'waiting') {
    return status;
  }
  if (presence?.busyElsewhere) {
    return 'busy';
  }
  if (status === 'queued' || (presence?.queuePosition || 0) > 1) {
    return 'queued';
  }
  return status;
}

export class AgentBar {
  constructor(doc, el, hooks) {
    this.doc = doc;
    this.el = el;
    this.hooks = hooks;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    this.presence = new Map();
    this.focus = 'main';
    this.threadKey = '';
    this.switchSeq = 0;
    this.resetEpoch = 0;
    this.eventSeq = 0;
    this.lifecycleSeq = 0;
    this.agentsReqSeq = 0;
    this.renderedSig = null;
    this.buttons = new Map();
    this.moreBtn = null;
    this.pickerSheet = null;
    this.pickerState = createTouchPickerState();
    this.waitingTasks = new Map();
  }

  noteWaiting(spec, tid) {
    if (!spec || !tid) return;
    let set = this.waitingTasks.get(spec);
    if (!set) {
      set = new Set();
      this.waitingTasks.set(spec, set);
    }
    set.add(tid);
  }

  clearWaiting(spec, tid = '') {
    if (!spec) return;
    if (!tid) {
      this.waitingTasks.delete(spec);
      return;
    }
    const set = this.waitingTasks.get(spec);
    if (!set) return;
    set.delete(tid);
    if (!set.size) this.waitingTasks.delete(spec);
  }

  hasWaiting(spec) {
    return Boolean(this.waitingTasks.get(spec)?.size);
  }

  reset(threadKey) {
    const next = transitionAgentFocus(this, { type: 'enter', threadKey });
    this.threadKey = next.threadKey;
    this.focus = next.focus;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    this.presence = new Map();
    this.settledTaskBySpec = new Map();
    this.switchSeq = 0;
    this.resetEpoch += 1;
    this.lifecycleSeq = 0;
    this.agentsReqSeq += 1;
    this.buttons.clear();
    this.waitingTasks.clear();
    this.closePicker();
    this.render();
    this.hooks.onFocus(this.focus);
  }

  dispose() {
    this.closePicker();
    this.buttons.clear();
  }

  closePicker() {
    if (this.pickerSheet) {
      this.pickerSheet.remove();
      this.pickerSheet = null;
    }
    this.pickerState = stepTouchPicker(this.pickerState, { type: 'close_sheet' });
    this.moreBtn?.setAttribute('aria-expanded', 'false');
  }

  togglePicker() {
    if (this.pickerSheet) {
      this.closePicker();
      return;
    }
    this.pickerState = stepTouchPicker(this.pickerState, { type: 'tap_more_agents' });
    const doc = this.doc;
    const sheet = doc.createElement('div');
    sheet.className = 'agent-picker-sheet';
    sheet.setAttribute('role', 'menu');
    sheet.setAttribute('aria-label', '选择分身');
    const catalog = (this.hooks.availableAgents?.() || AGENTS).filter(
      (a) => !HIDDEN_AGENTS.has(a),
    );
    for (const spec of catalog) {
      const item = doc.createElement('button');
      item.type = 'button';
      item.className = 'agent-picker-item' + (this.agents.has(spec) ? ' is-bound' : '');
      item.setAttribute('role', 'menuitem');
      const d = describeAgentTab({
        specialist: spec,
        status: visualStatus(this.agents.get(spec) || 'idle', this.presence.get(spec)),
        localQueuedCount: this.presence.get(spec)?.localQueuedCount || 0,
      });
      item.textContent = d.shortLabel + (spec === this.focus ? ' · 当前' : '');
      item.setAttribute('aria-label', d.fullLabel);
      item.onclick = () => {
        this.pickerState = stepTouchPicker(this.pickerState, {
          type: 'pick_agent',
          specialist: spec,
        });
        this.closePicker();
        void this.switchTo(spec);
      };
      sheet.appendChild(item);
    }
    const closeBtn = doc.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'agent-picker-close';
    closeBtn.textContent = '关闭';
    closeBtn.onclick = () => this.closePicker();
    sheet.appendChild(closeBtn);
    const host = this.el.parentNode || doc.body;
    host?.appendChild(sheet);
    this.pickerSheet = sheet;
    this.moreBtn?.setAttribute('aria-expanded', 'true');
  }

  activeSessionId() {
    return this.sessions.get(this.focus) || '';
  }

  load(data, threadKey = this.threadKey) {
    const prevKey = this.threadKey;
    const prevFocus = this.focus;
    const next = transitionAgentFocus(this, { type: 'sync', threadKey });
    if (next.threadKey !== (threadKey || '')) {
      return;
    }
    this.threadKey = next.threadKey;
    this.focus = next.focus;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    for (const t of data.turns || []) {
      if (t.kind === 'consult' && t.session_id) {
        this.consultSessions.add(t.session_id);
      }
    }
    this.settledTaskBySpec = new Map();
    this.waitingTasks.clear();
    const statusBySpec = new Map();
    for (const a of data.agents || []) {
      if (HIDDEN_AGENTS.has(a.specialist)) {
        continue;
      }
      const st = a.status || 'idle';
      statusBySpec.set(
        a.specialist,
        pickAgentTabStatus(statusBySpec.get(a.specialist) || 'idle', st),
      );
      if ((st === 'need_decision' || st === 'waiting') && a.task_id) {
        this.noteWaiting(a.specialist, a.task_id);
      }
      if (a.task_id && TERMINAL_RUN_STATUSES.has(a.status)) {
        this.settledTaskBySpec.set(a.specialist, a.task_id);
        threadStore.latchRun(this.threadKey, a.task_id, {
          status: a.status,
          specialist: a.specialist,
        });
      }
      this.presence.set(a.specialist, presenceOf(a));
      if (a.session_id) {
        this.sessions.set(a.specialist, a.session_id);
      }
    }
    for (const [spec, st] of statusBySpec) {
      this.agents.set(spec, st);
    }
    this.agents.set(this.focus, this.agents.get(this.focus) || 'idle');
    this.render();
    if (!prevKey || next.focus !== prevFocus || next.threadKey !== prevKey) {
      this.hooks.onFocus(this.focus);
    } else {
      this.hooks.onSession?.();
    }
  }

  trackSession(ev) {
    if (!ev.specialist || !ev.session_id) {
      return;
    }
    if (ev.kind === 'task_started' && ev.payload?.kind === 'consult') {
      this.consultSessions.add(ev.session_id);
      return;
    }
    if (this.consultSessions.has(ev.session_id)) {
      return;
    }
    const isNew = this.sessions.get(ev.specialist) !== ev.session_id;
    this.sessions.set(ev.specialist, ev.session_id);
    if (isNew) {
      this.hooks.onSession?.(ev.specialist, ev.session_id);
    }
  }

  statusForEvent(ev) {
    if (ev.kind === 'need_decision') {
      return 'waiting';
    }
    if (ev.kind === 'task_started' && ev.payload?.status === 'queued') {
      return 'queued';
    }
    if (!SETTLED_KINDS.has(ev.kind)) {
      return 'running';
    }
    if (ev.kind === 'error') {
      return 'failed';
    }
    const p = ev.payload || {};
    if (
      p.alert_reason === 'blocked'
      || p.report_status === 'blocked'
      || p.status === 'blocked'
    ) {
      return 'blocked';
    }
    return 'done';
  }

  eventThreadKey(ev = null) {
    return ev?.thread_key || this.threadKey || '';
  }

  allowsLiveStatus(spec, ev) {
    const tk = this.eventThreadKey(ev);
    const p = ev?.payload || {};
    const tid = ev?.task_id || p.task_id || '';
    if (threadStore.isStaleRunEvent(tk, ev)) {
      return false;
    }
    const cur = this.agents.get(spec) || '';
    const latch = threadStore.runLatch(tk, tid);
    const terminalNow = TERMINAL_RUN_STATUSES.has(cur);
    if (
      latch
      || (terminalNow && tid && this.settledTaskBySpec?.get(spec) === tid)
    ) {
      const ok = threadStore.shouldReopenTerminal(tk, ev, {
        terminal: true,
        isBlocked: cur === 'blocked' || latch?.status === 'blocked',
        settledAt: latch?.settledAt || '',
      });
      if (ok && tid && isResumePayload(p)) {
        threadStore.clearRunLatch(tk, tid);
      }
      return ok;
    }
    return true;
  }

  noteTerminal(spec, ev) {
    const tk = this.eventThreadKey(ev);
    const p = ev?.payload || {};
    const term = terminalEventStatus(ev);
    const tid = ev?.task_id || p.task_id || '';
    if (term) {
      if (tid) {
        if (spec) this.settledTaskBySpec?.set(spec, tid);
        threadStore.latchRun(tk, tid, {
          status: term,
          seq: ev.seq,
          settledAt: ev.created_at || '',
          startedAt: p.started_at || '',
          specialist: spec || p.specialist || '',
        });
      } else if (tk) {
        const entry = threadStore._entry(tk);
        for (const [sp, activeTid] of entry.activeBySpec) {
          if (!spec || sp === spec) {
            this.settledTaskBySpec?.set(sp, activeTid);
            threadStore.latchRun(tk, activeTid, {
              status: term,
              seq: ev.seq,
              settledAt: ev.created_at || '',
              specialist: sp,
            });
          }
        }
        if (spec) {
          threadStore.latchSpecialistFloor(tk, spec, {
            seq: ev.seq,
            settledAt: ev.created_at || '',
          });
        }
      }
    } else if (
      tid
      && (ev?.kind === 'task_started' || p.state === 'running' || p.state === 'queued')
      && !threadStore.isStaleRunEvent(tk, ev)
    ) {
      threadStore._entry(tk).activeBySpec.set(spec, tid);
      if (this.settledTaskBySpec?.get(spec) !== tid) {
        this.settledTaskBySpec?.delete(spec);
      }
    }
  }

  applyEvent(ev) {
    this.eventSeq += 1;
    if (LIFECYCLE_KINDS.has(ev?.kind)) {
      this.lifecycleSeq += 1;
    }
    if (HIDDEN_AGENTS.has(ev?.specialist)) {
      return;
    }
    const syncSpec = ev?.specialist || ev?.payload?.specialist || '';
    this.noteTerminal(
      ev.kind === 'state_sync' ? syncSpec : ev.specialist,
      ev,
    );
    this.trackSession(ev);
    if (ev.kind === 'state_sync') {
      this.applySync(ev.payload || {}, ev);
    } else if (ev.specialist) {
      const known = this.agents.has(ev.specialist);
      let status = this.statusForEvent(ev);
      const tid = ev.task_id || ev.payload?.task_id || '';
      if (ev.kind === 'need_decision') {
        this.noteWaiting(ev.specialist, tid);
      } else if (SETTLED_KINDS.has(ev.kind)) {
        this.clearWaiting(ev.specialist, tid);
      }
      if (status === 'done' && this.hasWaiting(ev.specialist)) {
        status = 'waiting';
      }
      if (
        (status === 'queued' || status === 'running') &&
        this.agents.get(ev.specialist) === 'waiting' &&
        this.hasWaiting(ev.specialist)
      ) {
        status = 'waiting';
      }
      const keepWaiting = this.agents.get(ev.specialist) === 'waiting'
        && (ev.kind === 'step' || ev.kind === 'text_delta');
      if (
        !keepWaiting
        && (ev.kind !== 'text_delta' || !known)
        && ((status !== 'running' && status !== 'queued' && status !== 'waiting')
          || this.allowsLiveStatus(ev.specialist, ev))
      ) {
        this.agents.set(ev.specialist, status);
        if (status === 'running') {
          const prev = this.presence.get(ev.specialist) || {};
          this.presence.set(ev.specialist, { ...prev, busyElsewhere: false });
        }
      }
    }
    this.render();
  }

  applySwitchSync(payload) {
    if (
      payload.state !== 'switched' ||
      !payload.specialist ||
      HIDDEN_AGENTS.has(payload.specialist)
    ) {
      return;
    }
    const known = this.agents.get(payload.specialist);
    this.agents.set(payload.specialist, known || 'idle');
    if (payload.source !== 'web') {
      return;
    }
    if (this.switchSeq > 0 && payload.specialist !== this.focus) {
      return;
    }
    if (this.focus === payload.specialist) {
      return;
    }
    this.focus = transitionAgentFocus(this, {
      type: 'switch',
      specialist: payload.specialist,
    }).focus;
    this.hooks.onFocus(this.focus);
  }

  applyDispatchTasks(tasks, seq = 0) {
    if (!Array.isArray(tasks)) {
      return;
    }
    for (const t of tasks) {
      const spec = String(t?.specialist || '');
      if (t?.task_id && (t.status === 'need_decision' || t.report_status === 'need_decision')) {
        this.noteWaiting(spec, t.task_id);
      } else if (t?.task_id && TERMINAL_RUN_STATUSES.has(t.status)) {
        this.clearWaiting(spec, t.task_id);
        this.settledTaskBySpec?.set(spec, t.task_id);
        threadStore.latchRun(this.threadKey, t.task_id, {
          status: t.status,
          seq,
          settledAt: t.completed_at || t.updated_at || '',
          startedAt: t.started_at || '',
          specialist: spec,
        });
      }
    }
    for (const spec of this.presence.keys()) {
      this.presence.set(spec, {
        busyElsewhere: false,
        runningPreview: '',
        queuePosition: 0,
        aheadCount: 0,
        localQueuedCount: 0,
      });
    }
    const bySpec = new Map();
    for (const t of tasks) {
      const spec = String(t?.specialist || '');
      if (!spec || HIDDEN_AGENTS.has(spec)) {
        continue;
      }
      const cur = bySpec.get(spec) || {
        busyElsewhere: false,
        runningPreview: '',
        queuePosition: 0,
        aheadCount: 0,
        localQueuedCount: 0,
      };
      if (t.status === 'running') {
        if (
          this.allowsLiveStatus(spec, {
            kind: 'state_sync',
            task_id: t.task_id || '',
            specialist: spec,
            seq,
            created_at: t.updated_at || '',
            payload: { state: 'running', started_at: t.started_at || '' },
          })
        ) {
          this.agents.set(spec, 'running');
          cur.busyElsewhere = false;
        }
        this.sessions.set(spec, t.session_id || this.sessions.get(spec) || '');
      } else {
        if (t.busy_elsewhere) {
          cur.busyElsewhere = true;
          cur.runningPreview = String(t.running_preview || '');
        }
        if (t.status === 'queued') {
          cur.localQueuedCount += 1;
          if (!cur.queuePosition) {
            cur.queuePosition = Number(t.queue_position) || 0;
            cur.aheadCount = Number(t.ahead_count) || 0;
          }
          if (this.agents.get(spec) !== 'running' && this.agents.get(spec) !== 'waiting') {
            this.agents.set(spec, 'queued');
          }
        } else if (t.status === 'need_decision' || t.report_status === 'need_decision') {
          this.agents.set(spec, 'waiting');
        }
      }
      bySpec.set(spec, cur);
    }
    for (const [spec, presence] of bySpec) {
      this.presence.set(spec, presence);
    }
    for (const spec of this.waitingTasks.keys()) {
      if (this.hasWaiting(spec) && this.agents.has(spec)) {
        this.agents.set(spec, 'waiting');
      }
    }
    for (const [spec, status] of this.agents) {
      if (spec === 'main' || bySpec.has(spec)) {
        continue;
      }
      if (status === 'queued') {
        this.agents.set(spec, 'done');
      }
    }
  }

  applyAgentsSnapshot(list, seq = 0) {
    const statusBySpec = new Map();
    for (const a of list) {
      const spec = String(a?.specialist || '');
      if (!spec || HIDDEN_AGENTS.has(spec)) {
        continue;
      }
      if (a.task_id && (a.status === 'need_decision' || a.status === 'waiting')) {
        this.noteWaiting(spec, a.task_id);
      }
      if (a.task_id && TERMINAL_RUN_STATUSES.has(a.status)) {
        this.clearWaiting(spec, a.task_id);
        this.settledTaskBySpec?.set(spec, a.task_id);
        threadStore.latchRun(this.threadKey, a.task_id, {
          status: a.status,
          seq,
          settledAt: a.completed_at || a.updated_at || '',
          startedAt: a.started_at || '',
          specialist: spec,
        });
      }
      let status = a.status || this.agents.get(spec) || 'idle';
      if (
        (status === 'running' || status === 'queued')
        && !this.allowsLiveStatus(spec, {
          kind: 'state_sync',
          task_id: a.task_id || '',
          specialist: spec,
          seq,
          created_at: a.updated_at || '',
          payload: { state: status, started_at: a.started_at || '' },
        })
      ) {
        status = this.agents.get(spec) || 'done';
      }
      statusBySpec.set(spec, pickAgentTabStatus(statusBySpec.get(spec) || 'idle', status));
      this.presence.set(spec, presenceOf(a));
      if (a.session_id) {
        this.sessions.set(spec, a.session_id);
      }
    }
    for (const [spec, st] of statusBySpec) {
      this.agents.set(spec, st);
    }
    for (const spec of this.waitingTasks.keys()) {
      if (this.hasWaiting(spec) && this.agents.has(spec)) {
        this.agents.set(spec, 'waiting');
      }
    }
  }

  refreshAgents(list, seq = 0) {
    const items = Array.isArray(list) ? list : [];
    const snapshotSpecs = new Set([this.focus]);
    for (const a of items) {
      const spec = String(a?.specialist || '');
      if (spec && !HIDDEN_AGENTS.has(spec)) {
        snapshotSpecs.add(spec);
      }
    }
    for (const spec of this.agents.keys()) {
      if (!snapshotSpecs.has(spec)) {
        this.agents.delete(spec);
        this.sessions.delete(spec);
        this.presence.delete(spec);
      }
    }
    this.applyAgentsSnapshot(items, seq);
    if (!this.agents.has(this.focus)) {
      this.agents.set(this.focus, 'idle');
    }
    this.render();
  }

  applySync(payload, ev = {}) {
    this.applySwitchSync(payload);
    if (payload.op === 'dispatch_board') {
      if (Array.isArray(payload.agents)) {
        this.applyAgentsSnapshot(payload.agents, ev.seq || 0);
      } else if (Array.isArray(payload.dispatch_tasks)) {
        this.applyDispatchTasks(payload.dispatch_tasks, ev.seq || 0);
      }
      this.render();
      return;
    }
    const spec = ev.specialist || payload.specialist || '';
    const syncTid = ev.task_id || payload.task_id || '';
    if (spec && !HIDDEN_AGENTS.has(spec)) {
      if (payload.state === 'running' || isResumePayload(payload)) {
        this.clearWaiting(spec, syncTid || payload.approval_id || '');
        if (this.allowsLiveStatus(spec, ev)) {
          if (!(this.agents.get(spec) === 'waiting' && this.hasWaiting(spec))) {
            this.agents.set(spec, 'running');
          }
          const prev = this.presence.get(spec) || {};
          this.presence.set(spec, { ...prev, busyElsewhere: false });
        }
      } else if (payload.state === 'decided') {
        this.clearWaiting(spec, syncTid || payload.approval_id || '');
      } else if (
        payload.state === 'queued' &&
        this.agents.get(spec) !== 'running' &&
        this.agents.get(spec) !== 'waiting' &&
        this.allowsLiveStatus(spec, ev)
      ) {
        this.agents.set(spec, 'queued');
      }
    }
    if (CLOSED_STATES.has(payload.state)) {
      const closedStatus = payload.state === 'blocked'
        ? 'blocked'
        : payload.state === 'interrupted'
          ? 'interrupted'
          : 'done';
      const settle = (k) => {
        if (payload.state === 'stopped') {
          this.clearWaiting(k);
        } else if (syncTid) {
          this.clearWaiting(k, syncTid);
        }
        const cur = this.agents.get(k);
        if (cur === 'waiting' && this.hasWaiting(k)) {
          return;
        }
        if (cur === 'running' || cur === 'queued' || cur === 'waiting') {
          this.agents.set(k, closedStatus);
        }
        const prev = this.presence.get(k);
        if (prev) {
          this.presence.set(k, {
            ...prev,
            queuePosition: 0,
            aheadCount: 0,
            localQueuedCount: 0,
          });
        }
      };
      if (spec && this.agents.has(spec)) {
        settle(spec);
      } else if (!ev.task_id) {
        if (payload.state === 'stopped') {
          for (const k of this.agents.keys()) {
            settle(k);
          }
        } else if (this.agents.has(this.focus)) {
          settle(this.focus);
        }
      }
    }
  }

  async switchTo(spec) {
    const target = !spec || HIDDEN_AGENTS.has(spec) ? 'main' : spec;
    if (!this.threadKey || (target === this.focus && this.agents.has(target))) {
      return;
    }
    const epoch = this.resetEpoch;
    const tk = this.threadKey;
    this.switchSeq += 1;
    this.focus = transitionAgentFocus(this, {
      type: 'switch',
      specialist: target,
    }).focus;
    this.agents.set(target, this.agents.get(target) || 'idle');
    this.render();
    this.hooks.onFocus(this.focus);
    try {
      await postControl(tk, { action: 'switch', target });
    } finally {
      if (this.resetEpoch === epoch) {
        this.switchSeq = Math.max(0, this.switchSeq - 1);
      }
    }
  }

  render() {
    const show = this.agents.size > 0;
    const specs = show ? [...this.agents.keys()] : [];
    const entries = specs
      .map((k) => {
        const raw = this.agents.get(k);
        const p = this.presence.get(k);
        const pv = p
          ? `${p.busyElsewhere ? 1 : 0}:${p.queuePosition}:${p.aheadCount}:${p.localQueuedCount}:${String(p.runningPreview || '').slice(0, 24)}`
          : '';
        return `${k}:${raw}:${visualStatus(raw, p)}:${pv}`;
      })
      .join(',');
    const sig = show ? this.focus + '|' + entries : '';
    if (sig === this.renderedSig) {
      return;
    }
    this.renderedSig = sig;
    this.el.classList.toggle('hidden', !show);
    if (!show) {
      this.buttons.clear();
      this.moreBtn = null;
      this.closePicker();
      this.el.replaceChildren();
      return;
    }
    const desired = [];
    specs.forEach((spec, idx) => {
      const rawStatus = this.agents.get(spec);
      const presence = this.presence.get(spec);
      const status = visualStatus(rawStatus, presence);
      const active = spec === this.focus;
      let btn = this.buttons.get(spec);
      if (!btn) {
        btn = this.doc.createElement('button');
        btn.type = 'button';
        btn.setAttribute('role', 'tab');
        btn.dataset.agent = spec;
        btn.onclick = () => {
          void this.switchTo(spec);
        };
        btn.onkeydown = (e) => {
          if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') {
            return;
          }
          e.preventDefault();
          const order = [...this.agents.keys()];
          const cur = order.indexOf(spec);
          const step = e.key === 'ArrowRight' ? 1 : -1;
          const next = order[(cur + step + order.length) % order.length];
          void this.switchTo(next);
          this.buttons.get(next)?.focus?.({ preventScroll: true });
        };
        this.buttons.set(spec, btn);
      }
      const desc = describeAgentTab({
        specialist: spec,
        status,
        localQueuedCount: presence?.localQueuedCount || 0,
        queuePosition: presence?.queuePosition || 0,
        aheadCount: presence?.aheadCount || 0,
        runningPreview: presence?.runningPreview || '',
      });
      const cls = 'agent-tab' + (active ? ' active' : '');
      if (btn.className !== cls) {
        btn.className = cls;
      }
      if (btn.dataset.status !== desc.cls) {
        btn.dataset.status = desc.cls;
      }
      const sel = active ? 'true' : 'false';
      if (btn.getAttribute('aria-selected') !== sel) {
        btn.setAttribute('aria-selected', sel);
      }
      const tabIdx = active ? 0 : -1;
      if (btn.tabIndex !== tabIdx) {
        btn.tabIndex = tabIdx;
      }
      if (btn.title !== desc.fullLabel) {
        btn.title = desc.fullLabel;
      }
      if (btn.getAttribute('aria-label') !== desc.fullLabel) {
        btn.setAttribute('aria-label', desc.fullLabel);
      }
      if (btn.textContent !== desc.shortLabel) {
        btn.textContent = desc.shortLabel;
      }
      desired.push(btn);
      if (this.el.children[idx] !== btn) {
        this.el.insertBefore(btn, this.el.children[idx] || null);
      }
    });
    for (const [spec, btn] of this.buttons) {
      if (!this.agents.has(spec)) {
        this.buttons.delete(spec);
        if (btn.parentNode === this.el) {
          this.el.removeChild(btn);
        }
      }
    }
    if (!this.moreBtn) {
      const more = this.doc.createElement('button');
      more.type = 'button';
      more.className = 'agent-bar-more';
      more.textContent = '＋';
      more.title = '选择或切换到其他分身';
      more.setAttribute('aria-label', '全部分身');
      more.setAttribute('aria-haspopup', 'menu');
      more.setAttribute('aria-expanded', 'false');
      more.onclick = () => this.togglePicker();
      this.moreBtn = more;
    }
    if (this.el.children[specs.length] !== this.moreBtn) {
      this.el.appendChild(this.moreBtn);
    }
  }
}
