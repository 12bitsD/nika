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
    this.inner.appendChild(view.root);
    if (key !== SYS_TURN) {
      this.lastTaskId = key;
    }
    return view;
  }

  loadTurns(turns) {
    for (const turn of turns || []) {
      const view = this.ensureTurn(turn.task_id, turn.specialist);
      view.root.dataset.createdAt = turn.created_at || '';
      if (turn.prompt) {
        view.addUserLine(turn.prompt);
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
    view.addUserLine(text, { isSteer });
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
    this.scroller.follow();
  }

  onStep(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    view.recordStep(ev.payload || {});
    this.hooks.onRunning(true, (ev.specialist || 'main') + ' · running');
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
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    view.rawText += ev.payload?.delta || '';
    this.hooks.onRunning(true, (ev.specialist || 'main') + ' · running');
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
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    this.dirtyTurns.delete(view);
    if (this.mdRaf && this.dirtyTurns.size === 0) {
      cancelAnimationFrame(this.mdRaf);
      this.mdRaf = 0;
    }
    view.rawText = ev.payload?.text || '';
    view.renderBody(view.rawText);
    view.settleSteps('done');
    this.clearApproval();
    this.hooks.onRunning(false, '');
    this.hooks.onSettled();
  }

  onAgentReport(ev) {
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    const text = ev.payload?.text || '';
    if (text) {
      view.rawText = text;
      view.renderBody(text);
    }
    view.settleSteps('done');
  }

  onDecision(ev) {
    const p = ev.payload || {};
    const view = this.ensureTurn(ev.task_id, ev.specialist);
    this.approvalId = p.approval_id || ev.task_id || 'default';
    if (p.text) {
      view.renderBody(p.text);
    }
    this.hooks.onRunning(false, 'waiting approval');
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
    view.settleSteps('failed');
    this.hooks.onRunning(false, '');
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
      view.settleSteps(p.state);
      this.hooks.onRunning(false, '');
    }
    if (APPROVAL_CLEAR_STATES.has(p.state)) {
      this.clearApproval();
    }
    if (p.state === 'archived') {
      this.hooks.onSettled();
    }
  }
}
