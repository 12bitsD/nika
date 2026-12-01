import { CodePreviewController } from './code_preview.js';
import { bindInternalAnchors } from './controls.js';
import { buildBootBanner } from './sidebar.js';
import { SmartScrollController } from './smart_scroll.js';
import { SYS_TURN } from './store.js';
import { TurnView } from './turn_view.js';

const TERMINAL_SYNC_STATES = new Set([
  'stopped', 'decided', 'interrupted', 'archived', 'settled',
]);

const APPROVAL_CLEAR_STATES = new Set(['decided', 'stopped']);

function syncNoteText(payload) {
  const source = payload.source || 'system';
  const detail = payload.text ? ' — ' + payload.text : '';
  return 'sys: ' + payload.state + ' · ' + source + detail;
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

  hasTurns() {
    return this.turns.size > 0;
  }

  hideBoot() {
    this.bootBanner?.remove();
    this.bootBanner = null;
  }

  reset() {
    this.turns = new Map();
    this.lastTaskId = '';
    this.clearApproval();
    if (this.mdRaf) {
      cancelAnimationFrame(this.mdRaf);
      this.mdRaf = 0;
    }
    this.dirtyTurns.clear();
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
    const noop = () => {};
    this.replaying = true;
    this.hooks = {
      ...live, onSettled: noop, onUserPrompt: noop, onRunning: noop,
    };
    try {
      this.loadTurns(turns);
      for (const ev of events || []) {
        this.applyEvent(ev);
      }
    } finally {
      this.hooks = live;
      this.replaying = false;
    }
    this.finishHistory();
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
    this.handlers[ev.kind]?.(ev);
    const id = ev.task_id || (ev.kind === 'state_sync' ? this.lastTaskId : '');
    const view = this.turns.get(id || SYS_TURN);
    if (view) {
      this.placeTurn(view, ev.seq);
    }
    if (!this.replaying) {
      this.scroller.follow();
    }
  }

  syncRunning(specialist) {
    if (this.activeTasks.size > 0) {
      this.hooks.onRunning(true, (specialist || 'main') + ' · running');
    } else {
      this.hooks.onRunning(false, this.approvalId ? 'waiting approval' : '');
    }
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
    this.ensureEventTurn(ev).recordStep(ev.payload || {});
    this.markActive(ev.task_id, ev.specialist);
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
    view.appendDelta(ev.payload?.delta);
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

  settleTurn(view, text, label) {
    this.cancelTurnFrame(view);
    if (text) {
      view.setBodyText(text);
    } else {
      view.finalizeStreaming();
    }
    view.settleSteps(label);
  }

  onFinal(ev) {
    this.settleTurn(this.ensureEventTurn(ev), ev.payload?.text || '', 'done');
    this.clearApproval();
    this.markInactive(ev.task_id);
    this.hooks.onSettled();
  }

  onDecision(ev) {
    const p = ev.payload || {};
    this.approvalId = p.approval_id || ev.task_id || 'default';
    this.settleTurn(this.ensureEventTurn(ev), p.text || '', 'waiting');
    this.markInactive(ev.task_id);
    this.hooks.onApproval({ id: this.approvalId, text: p.text || '需要拍板' });
  }

  onError(ev) {
    const p = ev.payload || {};
    const view = this.ensureEventTurn(ev);
    const box = this.doc.createElement('div');
    box.className = 'err-box';
    box.textContent = '✗ ' + (p.error || p.text || 'unknown error');
    this.settleTurn(view, '', 'failed');
    view.slot.appendChild(box);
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
    } else {
      this.appendSystem(syncNoteText(p));
    }
    if (isResumedDecision(p)) {
      this.markActive(id, ev.specialist);
    } else if (TERMINAL_SYNC_STATES.has(p.state)) {
      const view = this.turns.get(id);
      if (view) {
        this.settleTurn(view, '', p.state);
      }
      this.markInactive(id);
      this.hooks.onSettled();
    }
    if (APPROVAL_CLEAR_STATES.has(p.state)) {
      this.clearApproval();
      this.syncRunning();
    }
  }
}
