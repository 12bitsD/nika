import { CodePreviewController } from './code_preview.js';
import { bindInternalAnchors } from './controls.js';
import { SmartScrollController } from './smart_scroll.js';
import { SYS_TURN } from './store.js';
import { TurnView } from './turn_view.js';

const TERMINAL_SYNC_STATES = new Set([
  'stopped',
  'decided',
  'interrupted',
  'archived',
  'settled',
]);
const APPROVAL_CLEAR_STATES = new Set(['decided', 'stopped']);

function syncNoteText(payload) {
  const source = payload.source || 'system';
  const detail = payload.text ? ' — ' + payload.text : '';
  return 'sys: ' + payload.state + ' · ' + source + detail;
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
    this.scroller = new SmartScrollController(doc, feedEl);
    this.codePreview = new CodePreviewController(doc, feedEl);
    bindInternalAnchors(feedEl, doc);
    this.handlers = {
      step: (ev) => this.onStep(ev),
      text_delta: (ev) => this.onDelta(ev),
      final: (ev) => this.onFinal(ev),
      agent_report: (ev) => this.onAgentReport(ev),
      need_decision: (ev) => this.onDecision(ev),
      error: (ev) => this.onError(ev),
      attachment: (ev) => this.onAttachment(ev),
      state_sync: (ev) => this.onStateSync(ev),
    };
  }

  hasTurns() {
    return this.turns.size > 0;
  }

  scrollToEnd() {
    this.scroller.scrollToBottom();
  }

  hideBoot() {
    if (this.bootBanner) {
      this.bootBanner.remove();
      this.bootBanner = null;
    }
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
    this.bootBanner = this.buildBootBanner();
    this.inner.appendChild(this.bootBanner);
    this.feedEl.appendChild(this.inner);
  }

  buildBootBanner() {
    const banner = this.doc.createElement('div');
    banner.className = 'boot-banner';
    banner.innerHTML =
      '<div class="boot-title">$ nika — personal superagent</div>' +
      '<div>1 main + 4 peers · WAL / ready</div>' +
      '<div class="muted">从下面挑一个任务开始，或直接输入' +
      '（<kbd>/</kbd> 命令 · <kbd>⌘K</kbd> 面板）</div>';
    const quick = this.doc.createElement('div');
    quick.className = 'boot-starters';
    for (const btn of this.hooks.bootStarters()) {
      quick.appendChild(btn);
    }
    banner.appendChild(quick);
    return banner;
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
    const num = Number(seq);
    if (Number.isFinite(num)) {
      view.firstSeq = Math.min(view.firstSeq, num);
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

  finishHistory() {
    for (const view of this.turns.values()) {
      if (!view.placed) {
        this.placeTurn(view, Number.POSITIVE_INFINITY);
      }
    }
  }

  loadTurns(turns) {
    const activeStatuses = new Set(['queued', 'running', 'need_decision']);
    for (const turn of turns || []) {
      const view = this.ensureTurn(turn.task_id, turn.specialist);
      view.createdAt = turn.created_at || '';
      if (turn.prompt) {
        view.addUserLine(turn.prompt);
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
    this.scrollToEnd();
  }

  appendUserMessage(text, taskId, opts) {
    const isSteer = Boolean(opts?.isSteer);
    const specialist = opts?.specialist || 'main';
    const id = taskId || 'pending:' + String(Date.now());
    const view = this.ensureTurn(id, specialist);
    if (!isSteer && id !== SYS_TURN) {
      this.lastTaskId = id;
      this.markActive(id, specialist);
    }
    view.addUserLine(text, { isSteer });
    this.placeTurn(view, Number.POSITIVE_INFINITY);
    this.hooks.onUserPrompt(text);
    this.scrollToEnd();
  }

  clearApproval() {
    this.approvalId = '';
    this.hooks.onApproval(null);
  }

  applyEvent(ev) {
    const handler = this.handlers[ev.kind];
    if (handler) {
      handler(ev);
    }
    const id = ev.task_id || (ev.kind === 'state_sync' ? this.lastTaskId : '');
    const view = this.turns.get(id || SYS_TURN);
    if (view) {
      this.placeTurn(view, ev.seq);
    }
    this.scroller.follow();
  }

  syncRunning(specialist) {
    if (this.activeTasks.size > 0) {
      const spec = specialist || 'main';
      this.hooks.onRunning(true, spec + ' · running');
    } else if (this.approvalId) {
      this.hooks.onRunning(false, 'waiting approval');
    } else {
      this.hooks.onRunning(false, '');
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

  onStep(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    view.recordStep(ev.payload || {});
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
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    view.appendDelta(ev.payload?.delta);
    this.markActive(ev.task_id, ev.specialist);
    this.dirtyTurns.add(view);
    if (this.mdRaf) {
      return;
    }
    this.mdRaf = requestAnimationFrame(() => {
      this.mdRaf = 0;
      this.flushDirtyTurns();
    });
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
    }
    view.settleSteps(label);
  }

  onFinal(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    this.settleTurn(view, ev.payload?.text || '', 'done');
    this.clearApproval();
    this.markInactive(ev.task_id);
    this.hooks.onSettled();
  }

  onAgentReport(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    this.settleTurn(view, ev.payload?.text || '', 'done');
    this.markInactive(ev.task_id);
  }

  onDecision(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    this.approvalId = p.approval_id || ev.task_id || 'default';
    this.settleTurn(view, p.text || '', 'waiting');
    this.markInactive(ev.task_id);
    const approval = { id: this.approvalId, text: p.text || '需要拍板' };
    this.hooks.onApproval(approval);
  }

  onError(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    const box = this.doc.createElement('div');
    box.className = 'err-box';
    box.textContent = '✗ ' + (p.error || p.text || 'unknown error');
    view.slot.appendChild(box);
    this.cancelTurnFrame(view);
    view.finalizeStreaming();
    view.settleSteps('failed');
    this.markInactive(ev.task_id);
    this.hooks.onSettled();
  }

  onAttachment(ev) {
    const p = ev.payload || {};
    if (p.url) {
      this.ensureTurn(ev.task_id, ev.specialist).attach(p);
    }
  }

  onStateSync(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id || this.lastTaskId, ev.specialist);
    if (p.state === 'steered' && p.text) {
      if (view.addUserLine(p.text, { isSteer: true })) {
        this.hooks.onUserPrompt(p.text);
      }
    } else {
      this.appendSystem(syncNoteText(p));
    }
    if (TERMINAL_SYNC_STATES.has(p.state)) {
      this.cancelTurnFrame(view);
      view.finalizeStreaming();
      view.settleSteps(p.state);
      this.markInactive(ev.task_id || this.lastTaskId);
      this.hooks.onSettled();
    }
    if (APPROVAL_CLEAR_STATES.has(p.state)) {
      this.clearApproval();
      this.syncRunning();
    }
  }
}
