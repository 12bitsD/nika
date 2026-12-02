import { CodePreviewController } from './code_preview.js';
import { bindInternalAnchors } from './controls.js';
import { buildBootBanner } from './sidebar.js';
import { SmartScrollController } from './smart_scroll.js';
import {
  APPROVAL_CLEAR_STATES,
  SYS_TURN,
  TERMINAL_SYNC_STATES,
} from './store.js';
import { TurnView } from './turn_view.js';

function syncNoteText(p) {
  const detail = p.text ? ` — ${p.text}` : '';
  return `sys: ${p.state} · ${p.source || 'system'}${detail}`;
}

function isResumedDecision(p) {
  const ok = Boolean(p.decision) && p.decision !== 'reject';
  return p.state === 'decided' && ok;
}

export class FeedView {
  constructor(doc, feedEl, hooks) {
    this.doc = doc;
    this.feedEl = feedEl;
    this.hooks = hooks;
    this.turns = new Map();
    this.lastTaskId = '';
    this.inner = null;
    this.bootBanner = null;
    this.mdRaf = 0;
    this.dirtyTurns = new Set();
    this.activeTasks = new Set();
    this.approvalId = '';
    this.approvalSeq = 0;
    this.replaying = false;
    this.scroller = new SmartScrollController(doc, feedEl);
    this.codePreview = new CodePreviewController(doc, feedEl);
    bindInternalAnchors(feedEl, doc);
    this.handlers = {
      step: (ev) => this.onStep(ev),
      text_delta: (ev) => this.onDelta(ev),
      final: (ev) => this.onFinal(ev),
      need_decision: (ev) => this.onDecision(ev),
      error: (ev) => this.onError(ev),
      attachment: (ev) => this.onAttachment(ev),
      state_sync: (ev) => this.onStateSync(ev),
    };
  }

  hideBoot() {
    this.bootBanner?.remove();
    this.bootBanner = null;
  }

  reset() {
    this.turns = new Map();
    this.lastTaskId = '';
    this.clearApproval();
    this.dirtyTurns.clear();
    this.cancelTurnFrame();
    this.activeTasks.clear();
    this.scroller.reset();
    this.feedEl.innerHTML = '';
    this.inner = this.doc.createElement('div');
    this.inner.className = 'feed-inner';
    this.bootBanner = buildBootBanner(this.doc, this.hooks.bootStarters());
    this.inner.appendChild(this.bootBanner);
    this.feedEl.appendChild(this.inner);
  }

  ensureTurn(taskId, specialist) {
    const key = taskId || SYS_TURN;
    if (this.turns.has(key)) {
      const existing = this.turns.get(key);
      existing.setSpecialist(specialist);
      return existing;
    }
    this.hideBoot();
    const view = new TurnView(this.doc, key, specialist);
    this.turns.set(key, view);
    if (key !== SYS_TURN && this.activeTasks.size === 0) {
      this.lastTaskId = key;
    }
    return view;
  }

  placeTurn(view, seq) {
    if (Number.isFinite(Number(seq))) {
      view.firstSeq = Math.min(view.firstSeq, Number(seq));
    }
    if (view.placed) {
      return;
    }
    const next = [...this.turns.values()].find(
      (other) => other.placed && other.firstSeq > view.firstSeq,
    );
    this.inner.insertBefore(view.root, next ? next.root : null);
    view.placed = true;
  }

  applyHistory(turns, events) {
    const live = this.hooks;
    const nil = () => {};
    this.replaying = true;
    this.hooks = { ...live, onSettled: nil, onUserPrompt: nil, onRunning: nil };
    try {
      this.loadTurns(turns);
      for (const ev of events || []) {
        this.applyEvent(ev);
      }
    } finally {
      this.hooks = live;
      this.replaying = false;
      this.finishHistory();
    }
  }

  finishHistory() {
    for (const view of this.turns.values()) {
      if (!view.placed) {
        this.placeTurn(view, Number.POSITIVE_INFINITY);
      }
    }
    this.syncRunning();
    this.scroller.follow();
  }

  loadTurns(turns) {
    const activeStatuses = new Set(['queued', 'running', 'need_decision']);
    for (const turn of turns || []) {
      const view = this.ensureTurn(turn.task_id, turn.specialist);
      view.createdAt = turn.created_at || '';
      if (turn.prompt && !view.promptRendered) {
        view.addUserLine(turn.prompt);
        view.promptRendered = true;
      }
      if (activeStatuses.has(turn.status)) {
        this.markActive(turn.task_id, turn.specialist);
      }
    }
  }

  appendSystem(text) {
    this.hideBoot();
    const el = this.doc.createElement('div');
    el.className = 'sys-line';
    el.textContent = text;
    this.inner.appendChild(el);
    if (!this.replaying) {
      this.scroller.follow();
    }
  }

  appendUserMessage(text, taskId, opts) {
    const isSteer = Boolean(opts?.isSteer);
    const specialist = opts?.specialist || 'main';
    const id = taskId || 'pending:' + String(Date.now());
    const view = this.ensureTurn(id, specialist);
    if (!isSteer && id !== SYS_TURN) {
      this.lastTaskId = id;
      view.promptRendered = true;
      this.markActive(id, specialist);
    }
    view.addUserLine(text, { isSteer });
    this.placeTurn(view, Number.POSITIVE_INFINITY);
    this.hooks.onUserPrompt(text);
    this.scroller.scrollToBottom();
  }

  clearApproval() {
    this.approvalId = '';
    this.hooks.onApproval(null);
  }

  applyEvent(ev) {
    const id = ev.task_id || (ev.kind === 'state_sync' ? this.lastTaskId : '');
    const key = id || SYS_TURN;
    const existing = this.turns.get(key);
    if (existing) {
      this.placeTurn(existing, ev.seq);
    }
    this.handlers[ev.kind]?.(ev);
    const view = this.turns.get(key);
    if (view) {
      this.placeTurn(view, ev.seq);
    }
    if (!this.replaying) {
      this.scroller.follow();
    }
  }

  syncRunning(specialist) {
    if (!this.activeTasks.size) {
      this.hooks.onRunning(false, '');
      return;
    }
    const specs = [...this.activeTasks].map((id) => this.turns.get(id)?.spec);
    const spec = specialist || specs.find(Boolean) || 'main';
    this.hooks.onRunning(true, spec + ' · running');
  }

  markActive(taskId, specialist) {
    if (taskId) {
      this.activeTasks.add(taskId);
    }
    this.syncRunning(specialist);
  }

  markInactive(taskId) {
    if (taskId) {
      this.activeTasks.delete(taskId);
    }
    this.syncRunning();
  }

  ensureEventTurn(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    view.setCreatedAt(ev.created_at);
    return view;
  }

  onStep(ev) {
    const view = this.ensureEventTurn(ev);
    if (view.recordStep(ev.payload || {})) {
      this.markActive(ev.task_id, ev.specialist);
    }
  }

  flushDirtyTurns() {
    const pending = [...this.dirtyTurns];
    this.dirtyTurns.clear();
    for (const view of pending) {
      view.flushStreaming();
    }
    if (pending.length) {
      this.scroller.follow();
    }
  }

  onDelta(ev) {
    const view = this.ensureEventTurn(ev);
    if (view.ingestDelta(ev.payload?.delta) !== 'stream') {
      return;
    }
    this.markActive(ev.task_id, ev.specialist);
    this.dirtyTurns.add(view);
    if (!this.mdRaf) {
      this.mdRaf = requestAnimationFrame(() => {
        this.mdRaf = 0;
        this.flushDirtyTurns();
      });
    }
  }

  cancelTurnFrame(view) {
    this.dirtyTurns.delete(view);
    if (this.mdRaf && this.dirtyTurns.size === 0) {
      cancelAnimationFrame(this.mdRaf);
      this.mdRaf = 0;
    }
  }

  settleTurn(view, opts) {
    if (!view) {
      return;
    }
    this.cancelTurnFrame(view);
    view.settle(opts);
  }

  onFinal(ev) {
    const view = this.ensureEventTurn(ev);
    this.settleTurn(view, {
      text: ev.payload?.text || '', terminal: true, finalized: true,
    });
    this.clearApproval();
    this.markInactive(ev.task_id);
    this.hooks.onSettled();
  }

  onDecision(ev) {
    const p = ev.payload || {};
    this.approvalSeq += 1;
    this.approvalId = p.approval_id || ev.task_id || 'default';
    this.settleTurn(this.ensureEventTurn(ev), {
      text: p.text || '', label: 'waiting',
    });
    this.markInactive(ev.task_id);
    this.hooks.onApproval({ id: this.approvalId, text: p.text || '需要拍板' });
  }

  onError(ev) {
    const p = ev.payload || {};
    const view = this.ensureEventTurn(ev);
    this.settleTurn(view, { label: 'failed', terminal: true });
    view.appendError(p.error || p.text || 'unknown error');
    this.markInactive(ev.task_id);
    this.hooks.onSettled();
  }

  onAttachment(ev) {
    if (ev.payload?.url) {
      this.ensureEventTurn(ev).attach(ev.payload);
    }
  }

  onSteerEcho(id, specialist, text) {
    const view = this.ensureTurn(id, specialist);
    if (view.addUserLine(text, { isSteer: true, isEcho: true })) {
      this.hooks.onUserPrompt(text);
    }
  }

  onStateSync(ev) {
    const p = ev.payload || {};
    const id = ev.task_id || this.lastTaskId;
    if (p.state === 'steered' && p.text) {
      this.onSteerEcho(id, ev.specialist, p.text);
      return;
    }
    this.appendSystem(syncNoteText(p));
    if (p.state === 'archived') {
      this.hooks.onSettled();
      return;
    }
    if (isResumedDecision(p)) {
      this.markActive(id, ev.specialist);
    } else if (TERMINAL_SYNC_STATES.has(p.state)) {
      this.settleTurn(this.turns.get(id), { label: p.state, terminal: true });
      this.markInactive(id);
      this.hooks.onSettled();
    }
    if (APPROVAL_CLEAR_STATES.has(p.state)) {
      this.clearApproval();
      this.syncRunning();
    }
  }
}
