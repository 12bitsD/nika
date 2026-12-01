import { CodePreviewController } from './code_preview.js';
import { SmartScrollController } from './smart_scroll.js';
import { SYS_TURN } from './store.js';
import { TurnView } from './turn_view.js';

const TERMINAL_SYNC_STATES = new Set([
  'stopped',
  'decided',
  'interrupted',
  'archived',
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
    this.approvalId = '';
    this.scroller = new SmartScrollController(doc, feedEl);
    this.codePreview = new CodePreviewController(doc, feedEl);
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
    this.sysLines = [];
    this.lastTaskId = '';
    this.clearApproval();
    if (this.mdRaf) {
      cancelAnimationFrame(this.mdRaf);
      this.mdRaf = 0;
    }
    this.dirtyTurns.clear();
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

  ensureTurn(taskId, specialist, sessionId) {
    const key = taskId || SYS_TURN;
    if (this.turns.has(key)) {
      const existing = this.turns.get(key);
      existing.setSpecialist(specialist);
      if (sessionId && existing.sessionId !== sessionId) {
        existing.sessionId = sessionId;
        existing.root.classList.toggle('hidden', !this.isTurnVisible(existing));
      }
      return existing;
    }
    this.hideBoot();
    const view = new TurnView(this.doc, key, specialist);
    view.sessionId = sessionId || '';
    view.root.dataset.sessionId = view.sessionId;
    view.root.classList.toggle('hidden', !this.isTurnVisible(view));
    this.turns.set(key, view);
    this.inner.appendChild(view.root);
    if (key !== SYS_TURN) {
      this.lastTaskId = key;
    }
    return view;
  }

  isSessionVisible(sessionId) {
    const active = this.hooks.activeSession ? this.hooks.activeSession() : '';
    if (!active || !sessionId) {
      return true;
    }
    return sessionId === active;
  }

  isTurnVisible(view) {
    return this.isSessionVisible(view.sessionId);
  }

  applyFilter() {
    let pending = null;
    for (const view of this.turns.values()) {
      const visible = this.isTurnVisible(view);
      view.root.classList.toggle('hidden', !visible);
      if (visible && view.approval) {
        pending = view.approval;
      }
    }
    for (const el of this.sysLines) {
      const visible = this.isSessionVisible(el.dataset.sessionId);
      el.classList.toggle('hidden', !visible);
    }
    const nextId = pending ? pending.id : '';
    const changed = nextId !== this.approvalId || Boolean(pending);
    this.approvalId = nextId;
    if (changed) {
      this.hooks.onApproval(pending);
    }
  }

  loadTurns(turns) {
    for (const turn of turns || []) {
      const view = this.ensureTurn(
        turn.task_id,
        turn.specialist,
        turn.session_id,
      );
      view.root.dataset.createdAt = turn.created_at || '';
      if (turn.prompt) {
        view.addUserLine(turn.prompt);
      }
    }
    this.applyFilter();
  }

  appendSystem(text, sessionId) {
    this.hideBoot();
    const el = this.doc.createElement('div');
    el.className = 'sys-line';
    el.dataset.sessionId = sessionId || '';
    el.classList.toggle('hidden', !this.isSessionVisible(el.dataset.sessionId));
    el.textContent = text;
    this.sysLines.push(el);
    this.inner.appendChild(el);
    this.scrollToEnd();
  }

  appendUserMessage(text, taskId, opts) {
    const isSteer = Boolean(opts?.isSteer);
    const specialist = opts?.specialist || 'main';
    const sessionId = opts?.sessionId || '';
    const id = taskId || 'pending:' + String(Date.now());
    const view = this.ensureTurn(id, specialist, sessionId);
    view.addUserLine(text, { isSteer });
    this.hooks.onUserPrompt(text);
    this.scrollToEnd();
  }

  clearApproval() {
    for (const view of this.turns.values()) {
      view.approval = null;
    }
    this.approvalId = '';
    this.hooks.onApproval(null);
  }

  applyEvent(ev) {
    const handler = this.handlers[ev.kind];
    if (handler) {
      handler(ev);
    }
    this.scroller.follow();
  }

  onStep(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    view.recordStep(ev.payload || {});
    if (this.isTurnVisible(view)) {
      this.hooks.onRunning(true, (ev.specialist || 'main') + ' · running');
    }
  }

  flushDirtyTurns() {
    const pending = [...this.dirtyTurns];
    this.dirtyTurns.clear();
    for (const view of pending) {
      view.renderBody(view.rawText, { streaming: true });
    }
    if (pending.length) {
      this.scroller.follow();
    }
  }

  onDelta(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    view.rawText += ev.payload?.delta || '';
    if (this.isTurnVisible(view)) {
      this.hooks.onRunning(true, (ev.specialist || 'main') + ' · running');
    }
    this.dirtyTurns.add(view);
    if (this.mdRaf) {
      return;
    }
    this.mdRaf = requestAnimationFrame(() => {
      this.mdRaf = 0;
      this.flushDirtyTurns();
    });
  }

  onFinal(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    this.dirtyTurns.delete(view);
    if (this.mdRaf && this.dirtyTurns.size === 0) {
      cancelAnimationFrame(this.mdRaf);
      this.mdRaf = 0;
    }
    view.rawText = ev.payload?.text || '';
    view.renderBody(view.rawText);
    view.settleSteps('done');
    view.approval = null;
    if (this.isTurnVisible(view)) {
      if (this.approvalId) {
        this.applyFilter();
      }
      this.hooks.onRunning(false, '');
    }
    this.hooks.onSettled();
  }

  onAgentReport(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    const text = ev.payload?.text || '';
    if (text) {
      view.rawText = text;
      view.renderBody(text);
    }
    view.settleSteps('done');
  }

  onDecision(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    const id = p.approval_id || ev.task_id || 'default';
    view.approval = { id, text: p.text || '需要拍板' };
    if (p.text) {
      view.renderBody(p.text);
    }
    if (this.isTurnVisible(view)) {
      this.approvalId = id;
      this.hooks.onRunning(false, 'waiting approval');
      this.hooks.onApproval(view.approval);
    }
  }

  onError(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id, ev.specialist, ev.session_id);
    const box = this.doc.createElement('div');
    box.className = 'err-box';
    box.textContent = '✗ ' + (p.error || p.text || 'unknown error');
    view.slot.appendChild(box);
    view.settleSteps('failed');
    view.approval = null;
    if (this.isTurnVisible(view)) {
      if (this.approvalId) {
        this.applyFilter();
      }
      this.hooks.onRunning(false, '');
    }
  }

  onAttachment(ev) {
    const p = ev.payload || {};
    if (p.url) {
      this.ensureTurn(ev.task_id, ev.specialist, ev.session_id).attach(p);
    }
  }

  applyTurnSync(view, state) {
    if (APPROVAL_CLEAR_STATES.has(state)) {
      view.approval = null;
    }
    if (!this.isTurnVisible(view)) {
      return;
    }
    if (TERMINAL_SYNC_STATES.has(state)) {
      view.settleSteps(state);
      this.hooks.onRunning(false, '');
    }
    if (APPROVAL_CLEAR_STATES.has(state) && this.approvalId) {
      this.applyFilter();
    }
  }

  onStateSync(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(
      ev.task_id || this.lastTaskId,
      ev.specialist,
      ev.session_id,
    );
    if (p.state === 'steered' && p.text) {
      if (view.addUserLine(p.text, { isSteer: true })) {
        this.hooks.onUserPrompt(p.text);
      }
    } else {
      this.appendSystem(syncNoteText(p), ev.session_id);
    }
    this.applyTurnSync(view, p.state);
    if (p.state === 'archived') {
      this.hooks.onSettled();
    }
  }
}
