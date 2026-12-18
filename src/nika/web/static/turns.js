import { CodePreviewController } from './code_preview.js';
import { announceStatus, bindInternalAnchors } from './controls.js';
import {
  createDecisionState,
  describeDecisionQueue,
  stepDecision,
} from './decision_state.js';
import { buildBootBanner } from './sidebar.js';
import { summarizeStepActivity } from './dispatch_card.js';
import { DispatchBoard } from './dispatch_board.js';
import {
  FEED_LANE,
  classifyFeedProvenance,
} from './feed_provenance.js';
import { createChatImageLazyLoader } from './ref_render.js';
import { SmartScrollController } from './smart_scroll.js';
import {
  READING,
  resolveRestoredScroll,
  saveViewScroll,
} from './scroll_state.js';
import {
  APPROVAL_CLEAR_STATES,
  SYS_TURN,
  TERMINAL_SYNC_STATES,
} from './store.js';
import {
  canAdoptResumeParent,
  shouldApplyTaskSync,
  shouldRepositionTurn,
} from './session_state.js';
import { StreamingFrameScheduler } from './stream_frames.js';
import {
  OPEN_TASK_STATUS_SET,
  TERMINAL_TASK_STATUS_SET,
} from './task_status.js';
import {
  resolveSteerSource,
  resolveTurnSource,
  TurnView,
  USER_INPUT_SOURCE,
} from './turn_view.js';
import {
  isResumePayload,
  terminalEventStatus,
  threadStore,
} from './thread_store.js';

const ACTIVE_STATUSES = OPEN_TASK_STATUS_SET;
let pendingMsgSeq = 0;
const DECISION_PROMPT_RE = /^\[Decision from [\s\S]*\]$/;

// Events that remain meaningful (additive user input, attachments, provenance,
// approvals, or terminal idempotency) even after a turn view has settled.
function isTerminalReplayEventAllowed(ev) {
  const kind = ev?.kind || '';
  if (
    kind === 'final'
    || kind === 'error'
    || kind === 'need_decision'
    || kind === 'attachment'
    || kind === 'provenance'
    || terminalEventStatus(ev)
  ) {
    return true;
  }
  if (kind === 'state_sync') {
    const state = ev?.payload?.state || '';
    return state === 'steered' || state === 'switched';
  }
  return false;
}
// Sync pseudo-state 'stopped' stays local, outside TaskStatus sets.
const TERMINAL = new Set([...TERMINAL_TASK_STATUS_SET, 'stopped']);
const PHASE_RANK = Object.freeze({
  queued: 1,
  running: 2,
  ttft: 3,
  tool: 4,
  streaming: 5,
  approval: 6,
  terminal: 7,
});
const WAITING_PHASES = new Set(['queued', 'ttft', 'tool']);
const FEED_TICK_PHASES = new Set(['queued', 'ttft', 'tool']);
const STOPWATCH_MS = 500;
const MAX_LOCATE_HISTORY_PAGES = 20;

function syncNoteText(p) {
  if (p.state === 'queued' && p.mode === 'async') {
    const pos = Number(p.queue_position) || 1;
    return `⏳ 分身正忙（全局排位 #${pos}），已转后台异步排队，完成后自动唤醒`;
  }
  if (p.state === 'queued' && Number(p.queue_position) > 1) {
    return `⏳ 排队 #${Number(p.queue_position)}：等分身忙完手头的事`;
  }
  const labels = {
    queued: '⏳ 已排队：等当前任务收尾后接着处理',
    resumed: '♻️ 已从中断处恢复执行',
    stopped: '⏹ 已停止执行',
    interrupted: '⚠️ 进程重启导致执行中断',
    archived: '📦 话题已归档',
    decided: p.decision === 'reject' ? '🚫 已拒绝，停止执行' : '✅ 已拍板确认，继续执行',
  };
  if (p.state === 'notice') {
    return p.text || '提示';
  }
  if (labels[p.state]) {
    return labels[p.state];
  }
  return `${p.state} · ${p.source || 'system'}`;
}

function isResumedDecision(p) {
  const ok = Boolean(p.decision) && p.decision !== 'reject';
  return p.state === 'decided' && ok;
}

function setHidden(el, hidden) {
  if (el.classList.contains('hidden') !== hidden) {
    el.classList.toggle('hidden', hidden);
  }
}

function progIsNotTerminal(prog) {
  return prog?.phase !== 'terminal' && prog?.phase !== 'approval';
}

const EAGER_HISTORY_TURNS = 6;
const DEFERRED_TURN_HEIGHT_PX = 180;

export class FeedView {
  constructor(doc, feedEl, hooks) {
    this.doc = doc;
    this.feedEl = feedEl;
    this.hooks = hooks;
    this.turns = new Map();
    // Client request ids of steers this page posted, so a racing SSE echo can
    // be told apart from another client's steer of the same text.
    this.pendingLocalSends = new Set();
    this.ownSteerReqs = new Set();
    this.steerShadows = new Map();
    this.sysLines = [];
    this._sysSeqs?.clear();
    this.lastTaskId = '';
    this.inner = null;
    this.bootBanner = null;
    this.emptyHint = null;
    this.loadMoreBtn = null;
    this.activeTasks = new Set();
    this.waitingTasks = new Set();
    this.taskProgress = new Map();
    this.activeSig = '';
    this.stopwatchTimer = null;
    this.connStatus = 'live';
    this.hiddenAt = 0;
    this.clock =
      typeof performance !== 'undefined' && typeof performance.now === 'function'
        ? () => performance.now()
        : () => Date.now();
    this.awaitingResume = new Map();
    this.pendingResumeIds = new Map();
    this.retiredQueueTasks = new Set();
    this.approvalId = '';
    this.approvalSeq = 0;
    this.decisionState = createDecisionState();
    this.decisionNotes = {};
    this.replaying = false;
    this.historicalOnly = false;
    this.backfillOpen = false;
    this.filterDirty = false;
    this.activeSig = '';
    this.activeSpec = '';
    this.scrollCache = new Map();
    this.viewKey = '';
    this.domReady = false;
    this._loadToken = 0;
    this._loadTimer = null;
    this.loadingEl = null;
    this.scroller = new SmartScrollController(doc, feedEl);
    feedEl.addEventListener?.(
      'load',
      (ev) => {
        const img = ev.target;
        if (img?.tagName === 'IMG' && !img.dataset?.scrollHandled) {
          this.handleImageLoad(img, 0);
        }
      },
      true,
    );
    this._frameSelection = null;
    this.frames = new StreamingFrameScheduler(
      (views) => {
        const selection = this._frameSelection;
        for (const view of views) {
          view.flushStreaming({ selection, measured: true });
        }
        this._frameSelection = null;
        if (this.filterDirty) {
          this.applyFilter();
        }
        this.syncRunning();
      },
      {
        onMeasure: (views) => {
          this._frameSelection = this.captureFrameSelection();
          let feedRect = null;
          let feedRead = false;
          const getFeedRect = () => {
            if (!feedRead) {
              feedRead = true;
              feedRect = this.feedEl.getBoundingClientRect?.() || null;
            }
            return feedRect;
          };
          this.scroller.prepareFrame();
          for (const view of views) {
            view.measureStreaming?.(getFeedRect);
          }
        },
        onFollow: ({ follow }) => {
          this._frameSelection = null;
          this.scroller.finishFrame({ follow });
        },
      },
    );
    this.codePreview = new CodePreviewController(doc, feedEl, hooks.codeActions);
    this.imageLazy = createChatImageLazyLoader();
    bindInternalAnchors(feedEl, doc, () => {
      this.scroller.unpin?.();
    });
    this.handlers = {
      task_started: (ev) => this.onTaskStarted(ev),
      step: (ev) => this.onStep(ev),
      text_delta: (ev) => this.onDelta(ev),
      final: (ev) => this.onFinal(ev),
      agent_report: (ev) => this.onAgentReport(ev),
      need_decision: (ev) => this.onDecision(ev),
      error: (ev) => this.onError(ev),
      attachment: (ev) => this.onAttachment(ev),
      state_sync: (ev) => this.onStateSync(ev),
    };
    feedEl.addEventListener?.('contentvisibilityautostatechange', (ev) => {
      if (ev.skipped) {
        return;
      }
      const view = this.turns.get(ev.target?.dataset?.taskId || '');
      if (
        view &&
        !view.streaming &&
        view.needsLongLayout?.() &&
        !view.longMeasured
      ) {
        view.syncLongReply(view.composeText(), false);
      }
    });
    this.doc.addEventListener?.('visibilitychange', () => {
      this.handleVisibilityChange();
    });
  }

  setConnectionState(status) {
    const raw = String(status || '').trim().toLowerCase();
    const next = raw === 'live' || raw === '已连接' ? 'live' : 'offline';
    if (next === this.connStatus) {
      return;
    }
    this.connStatus = next;
    const live = next === 'live';
    this.resetWaitingClocks();
    for (const view of new Set(this.turns.values())) {
      view.setConnectionLive(live);
    }
    if (!live) {
      this.stopStopwatch();
    }
    if (!this.replaying) {
      this.syncRunning({ force: true });
    }
  }

  resetWaitingClocks() {
    const now = this.clock();
    const stepNow = globalThis.performance?.now?.() ?? Date.now();
    for (const prog of this.taskProgress.values()) {
      if (prog && WAITING_PHASES.has(prog.phase)) {
        prog.waitSince = now;
      }
    }
    for (const view of new Set(this.turns.values())) {
      if (view.terminal) {
        continue;
      }
      if (view.steps.phaseSince) {
        view.steps.phaseSince = stepNow;
      }
      const sn = view.steps.waitingStep();
      const info = sn ? view.steps.byNum.get(sn) : null;
      if (info) {
        info.waitingSince = stepNow;
      }
    }
  }

  handleVisibilityChange() {
    const hidden = this.doc.visibilityState === 'hidden';
    if (hidden) {
      this.hiddenAt = Date.now();
      this.stopStopwatch();
      for (const view of this.turns.values()) {
        view.stopWaiting();
      }
      return;
    }
    const awayMs = this.hiddenAt ? Math.max(0, Date.now() - this.hiddenAt) : 0;
    this.hiddenAt = 0;
    // Never resume from a pre-sleep timestamp: background hours are not TTFT.
    this.resetWaitingClocks();
    if (this.connStatus === 'live') {
      for (const view of this.turns.values()) {
        if (!view.terminal && view.steps.waitingStep()) {
          view.startWaiting();
        }
      }
      if (!this.replaying) {
        this.syncRunning({ force: true });
      }
    }
    this.hooks.onVisibilityWake?.(awayMs);
  }

  captureFrameSelection() {
    const sel = this.doc.getSelection?.();
    return {
      activeElement: this.doc.activeElement || null,
      collapsed: !sel || sel.isCollapsed || !(sel.rangeCount > 0),
      anchorNode: sel?.anchorNode || null,
      focusNode: sel?.focusNode || null,
    };
  }

  syncContentVisibility() {
    if (!this.inner) {
      return;
    }
    const cv = this.turns.size >= 20 ? '1' : '0';
    if (this.inner.dataset.cv !== cv) {
      this.inner.dataset.cv = cv;
    }
  }

  eventThreadKey(ev = null) {
    return (
      ev?.thread_key
      || (this.hooks.currentThread ? this.hooks.currentThread() : '')
    );
  }

  reopenTurnForRun(taskId) {
    const view = this.turns.get(taskId);
    view?.reopenForRun();
    threadStore.clearRunLatch(this.eventThreadKey(), taskId);
    const prog = this.taskProgress.get(taskId);
    if (prog && (prog.phase === 'terminal' || prog.phase === 'approval')) {
      prog.phase = 'queued';
      prog.phaseRank = PHASE_RANK.queued;
      prog.waitSince = this.clock();
    }
    this.waitingTasks.delete(taskId);
  }

  setViewKey(key) {
    if (!key || key === this.viewKey) {
      return;
    }
    if (this.viewKey && this.domReady) {
      saveViewScroll(this.scrollCache, this.viewKey, {
        top: this.feedEl.scrollTop,
        mode: this.scroller.mode,
      });
    }
    this.viewKey = key;
  }

  beginCacheCatchUp() {
    if (this.scroller.pinned) {
      this.pendingCacheCatchUp = true;
      this.catchUpTargetSeq = 0;
      if (typeof this.scroller.beginCatchUpHold === 'function') {
        this.scroller.beginCatchUpHold();
      } else {
        this.scroller.pinned = false;
      }
    }
  }

  cancelCacheCatchUp() {
    const wasHolding = Boolean(this.pendingCacheCatchUp);
    this.pendingCacheCatchUp = false;
    this.catchUpTargetSeq = 0;
    if (wasHolding) {
      // Release the catch-up hold without wiping user gesture/settle state:
      // 'restore' keeps lastGesture and makes the new-message pill visible
      // (whereas 'unpin' resets lastGesture to NONE). An active drag must stay
      // DRAGGING so drag-end semantics still apply.
      const state = this.scroller?.state;
      const mode = state?.mode || 'READING';
      if (mode === 'DRAGGING') {
        if (state && !state.pillVisible) {
          this.scroller.state = { ...state, pillVisible: true };
          this.scroller.syncPill?.();
        }
      } else {
        this.scroller.applyAction?.({ type: 'restore', mode });
      }
    }
  }

  finishCacheCatchUp() {
    if (!this.pendingCacheCatchUp) {
      return;
    }
    const gesture = this.scroller.state?.lastGesture || 'NONE';
    const dragging = this.scroller.state?.mode === 'DRAGGING';
    this.cancelCacheCatchUp();
    if (gesture !== 'NONE' || dragging) {
      return;
    }
    if (this.hooks.hasUnreadHistory?.()) {
      this.restoreViewScroll();
      return;
    }
    if (this.scroller.distanceFromBottom?.() > 24) {
      this.scroller.scrollToBottom();
    } else {
      this.scroller.applyAction?.({ type: 'pin' });
      this.scroller.hidePill?.();
    }
  }

  restoreViewScroll() {
    const hasSaved = this.scrollCache.has(this.viewKey);
    const saved = resolveRestoredScroll(this.scrollCache.get(this.viewKey));
    if (saved.mode === READING) {
      this.scroller.restore(saved.top);
    } else if (
      (!hasSaved || this.hooks.hasUnreadHistory?.())
      && this.hooks.onRestoreUnreadScroll?.()
    ) {
      return;
    } else {
      this.scroller.scrollToBottom({ settle: true });
    }
  }

  setHistoryLoading(active) {
    const token = ++this._loadToken;
    const win = this.doc.defaultView || globalThis;
    const clearTimer = win.clearTimeout || globalThis.clearTimeout;
    if (this._loadTimer !== null) {
      clearTimer(this._loadTimer);
      this._loadTimer = null;
    }
    const clearIndicator = () => {
      this.loadingEl?.remove();
      this.loadingEl = null;
      this.feedEl.classList?.remove('is-history-loading');
      this.feedEl.removeAttribute?.('aria-busy');
    };
    if (!active) {
      clearIndicator();
      return;
    }
    // Background reloads with turns on screen or an already-active initial
    // load (e.g. retry backoff) keep their current state without re-flashing.
    if (this.turns.size > 0 || this.loadingEl) {
      return;
    }
    const setTimer = win.setTimeout || globalThis.setTimeout;
    this._loadTimer = setTimer(() => {
      this._loadTimer = null;
      if (token !== this._loadToken || this.turns.size > 0 || !this.inner) {
        return;
      }
      clearIndicator();
      this.feedEl.classList?.add('is-history-loading');
      this.feedEl.setAttribute?.('aria-busy', 'true');
      announceStatus(this.doc, '正在加载会话…');
      const el = this.doc.createElement('div');
      el.className = 'feed-loading';
      el.setAttribute?.('aria-hidden', 'true');
      const dots = this.doc.createElement('span');
      dots.className = 'feed-loading-dots';
      for (let i = 0; i < 3; i += 1) {
        dots.appendChild(this.doc.createElement('i'));
      }
      const label = this.doc.createElement('span');
      label.textContent = '正在加载会话…';
      el.append(dots, label);
      this.inner.appendChild(el);
      this.loadingEl = el;
    }, 180);
    this._loadTimer?.unref?.();
  }

  handleImageLoad(img, prevH = 0) {
    if (!this.domReady) {
      return;
    }
    if (this.scroller.pinned) {
      this.scroller.scrollToBottom();
      return;
    }
    if (typeof img.getBoundingClientRect !== 'function' || !img.isConnected) {
      return;
    }
    const win = this.doc.defaultView;
    if (
      typeof win?.getComputedStyle === 'function' &&
      win.getComputedStyle(this.feedEl)?.overflowAnchor === 'auto'
    ) {
      // Native scroll anchoring already compensates above-viewport growth.
      return;
    }
    const feedRect = this.feedEl.getBoundingClientRect?.();
    if (!feedRect) {
      return;
    }
    const rect = img.getBoundingClientRect();
    if (rect.bottom <= feedRect.top + 2) {
      const dh = rect.height - (Number(prevH) || 0);
      this.scroller.compensateDelta(dh);
    }
  }

  hideBoot() {
    this.bootBanner?.remove();
    this.bootBanner = null;
  }

  reset() {
    this.pendingCacheCatchUp = false;
    this.domReady = false;
    this.setHistoryLoading(false);
    this.historyMeta = {};
    this._teardownHydration();
    const disposed = new Set(this.turns.values());
    for (const view of disposed) {
      view.dispose();
    }
    this.imageLazy?.disconnect?.();
    this.imageLazy = createChatImageLazyLoader();
    this.turns = new Map();
    this.sysLines = [];
    this.lastTaskId = '';
    this.approvalId = '';
    this._approvalSig = '';
    this.decisionState = createDecisionState();
    this.decisionNotes = {};
    this.hooks.onApproval(null);
    this.stopStopwatch();
    this.frames.clear();
    this._frameSelection = null;
    this.activeTasks.clear();
    this.waitingTasks.clear();
    this.taskProgress.clear();
    this.activeSig = '';
    this.awaitingResume.clear();
    this.pendingResumeIds.clear();
    this.retiredQueueTasks.clear();
    this._liveTail = [];
    this._liveTailFloor = 0;
    this.filterDirty = false;
    this.activeSig = '';
    this.activeSpec = '';
    this._regenGateSig = '';
    this.scroller.reset();
    this.emptyHint = null;
    this.loadMoreBtn = null;
    this.connNoticeEl = null;
    this._locateSeq = (this._locateSeq || 0) + 1;
    clearTimeout(this._locateHintTimer);
    this._locateHint?.remove();
    this._locateHint = null;
    this.feedEl.innerHTML = '';
    this.inner = this.doc.createElement('div');
    this.inner.className = 'feed-inner';
    this.board?.dispose();
    const dock = this.doc.getElementById?.('dispatchBoardDock') || null;
    this.board = new DispatchBoard(this.doc, {
      dock,
      onSwitch: (spec) => this.hooks.onSwitchSpecialist?.(spec),
      onLocate: (id) => this.locateTurn(id),
      onStopTask: (id) => this.hooks.onStopTask?.(id),
      fetchBoard: () => this.fetchDispatchBoard(),
      onBoardTasks: (list) => this.applyDispatchBoardTasks(list, true),
    });
    this.bootBanner = buildBootBanner(this.doc);
    this.inner.appendChild(this.bootBanner);
    dock?.appendChild(this.board.root);
    this.feedEl.appendChild(this.inner);
    this.scroller.observeContent?.();
  }

  consumeResumeLatch(view) {
    if (!view) {
      return;
    }
    view.decidedAt = 0;
    for (const [sid, candidate] of this.awaitingResume) {
      if (candidate === view) {
        this.awaitingResume.delete(sid);
      }
    }
  }

  consumeTaskResumeActivity(taskId) {
    if (!taskId) {
      return;
    }
    const view = this.turns.get(taskId);
    if (view?.decidedAt) {
      this.consumeResumeLatch(view);
    }
  }

  async fetchDispatchBoard() {
    const tk = this.hooks.currentThread ? this.hooks.currentThread() : '';
    if (!tk || typeof this.hooks.api !== 'function') return null;
    const board = this.board;
    const r = await this.hooks.api(
      '/api/threads/' + encodeURIComponent(tk) + '/dispatch-board',
    );
    if (!r?.ok) return null;
    if (board !== this.board || (this.hooks.currentThread && this.hooks.currentThread() !== tk)) {
      return null;
    }
    return r.json();
  }

  highlightTurn(view) {
    this.scroller.unpin?.();
    view.root.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
    view.dispatchCard.root.classList.remove('is-located');
    void view.dispatchCard.root.offsetWidth;
    view.dispatchCard.root.classList.add('is-located');
    clearTimeout(this._locateTimer);
    this._locateTimer = setTimeout(() => {
      view.dispatchCard?.root.classList.remove('is-located');
    }, 1400);
    this._locateTimer?.unref?.();
  }

  showLocateHint(text) {
    announceStatus(this.doc, text);
    const host = this.board?.root?.parentNode || this.feedEl;
    if (!this._locateHint) {
      this._locateHint = this.doc.createElement('div');
      this._locateHint.className = 'dispatch-locate-hint';
      this._locateHint.setAttribute('role', 'status');
      host.appendChild(this._locateHint);
    }
    this._locateHint.textContent = text;
    this._locateHint.classList.remove('hidden');
    clearTimeout(this._locateHintTimer);
    this._locateHintTimer = setTimeout(() => {
      this._locateHint?.classList.add('hidden');
    }, 3200);
    this._locateHintTimer?.unref?.();
  }

  locateTurn(taskId) {
    const seq = (this._locateSeq = (this._locateSeq || 0) + 1);
    const view = this.turns.get(taskId);
    if (view?.dispatchCard) {
      this.highlightTurn(view);
      return;
    }
    return this.locateHistoricalTurn(taskId, seq);
  }

  async loadEarlierForLocate(taskId, seq) {
    const loadEarlier = this.hooks.loadEarlier;
    if (!loadEarlier) {
      return;
    }
    for (let i = 0; i < MAX_LOCATE_HISTORY_PAGES; i += 1) {
      const oldest = this.oldestTurnId();
      const found = this.turns.get(taskId)?.dispatchCard;
      if (found || !oldest || !this.loadMoreBtn) {
        return;
      }
      announceStatus(this.doc, '正在加载更早的历史记录…');
      try {
        await loadEarlier(oldest);
      } catch {
        return;
      }
      if (seq !== this._locateSeq || this.oldestTurnId() === oldest) {
        return;
      }
    }
  }

  async locateHistoricalTurn(taskId, seq) {
    await this.loadEarlierForLocate(taskId, seq);
    if (seq !== this._locateSeq) {
      return;
    }
    const view = this.turns.get(taskId);
    if (view?.dispatchCard) {
      this.highlightTurn(view);
      return;
    }
    this.showLocateHint(
      '该任务卡片在更早的历史记录中，向上滚动加载后查看',
    );
  }

  applyDispatchBoardTasks(list, boardApplied = false) {
    if (!boardApplied) this.board?.applyTasks(list);
    for (const item of list) {
      const view = this.turns.get(item.task_id);
      if (!view?.dispatchCard) continue;
      if (item.status === 'running' && view.dispatchCard.state.status === 'queued') {
        view.updateDispatch({
          status: 'running',
          startedAt: item.started_at || undefined,
        });
      }
      view.dispatchCard.setQueueInfo({
        queuePosition: item.queue_position || 0,
        aheadCount: item.ahead_count || 0,
        busyElsewhere: Boolean(item.busy_elsewhere),
        runningPreview: item.running_preview || '',
      });
    }
  }

  findResumeParent(key, sessionId, meta = null, specialist = '') {
    const mapped = this.pendingResumeIds.get(key);
    const mappedView = mapped && this.turns.has(mapped)
      ? this.turns.get(mapped)
      : null;
    const candidate = mappedView || (
      sessionId && this.awaitingResume.has(sessionId)
        ? this.awaitingResume.get(sessionId)
        : null
    );
    if (!canAdoptResumeParent({
      awaiting: candidate,
      payloadKind: meta?.kind || '',
      parentTaskId: meta?.parent_task_id || '',
      originEventId: meta?.origin_event_id || '',
      explicitMapped: Boolean(mappedView),
      specialist,
    })) {
      return null;
    }
    return candidate;
  }

  linkResumedTurn(key, parent, specialist, sessionId) {
    const oldKey = parent.key;
    parent.resetDeltaPrefixesForTask?.(key);
    this.turns.set(key, parent);
    if (this.activeTasks.delete(oldKey)) {
      this.activeTasks.add(key);
    }
    this.waitingTasks.delete(oldKey);
    this.pendingResumeIds.delete(key);
    this.consumeResumeLatch(parent);
    this.filterDirty = true;
    parent.setSpecialist(specialist);
    parent.syncDispatchProjection?.(this.hooks.activeAgent ? this.hooks.activeAgent() : '');
    if (sessionId && parent.sessionId !== sessionId) {
      parent.sessionId = sessionId;
      parent.root.dataset.sessionId = sessionId;
    }
    setHidden(parent.root, !this.isTurnVisible(parent));
    return parent;
  }

  syncTurnSession(view, sessionId) {
    if (!sessionId || view.sessionId === sessionId) {
      return;
    }
    view.sessionId = sessionId;
    view.root.dataset.sessionId = sessionId;
    this.filterDirty = true;
    setHidden(view.root, !this.isTurnVisible(view));
  }

  tryResumeParent(key, specialist, sessionId, meta = null) {
    if (key === SYS_TURN) {
      return null;
    }
    const parent = this.findResumeParent(key, sessionId, meta, specialist);
    if (!parent || parent.key === key) {
      return null;
    }
    return this.linkResumedTurn(key, parent, specialist, sessionId);
  }

  ensureTurn(taskId, specialist, sessionId, meta = null) {
    const key = taskId || SYS_TURN;
    if (this.turns.has(key)) {
      const existing = this.turns.get(key);
      const prevSpec = existing.spec;
      existing.setSpecialist(specialist);
      if (specialist && existing.spec !== prevSpec) {
        this.filterDirty = true;
        setHidden(existing.root, !this.isTurnVisible(existing));
      }
      this.syncTurnSession(existing, sessionId);
      return existing;
    }
    const resumed = this.tryResumeParent(key, specialist, sessionId, meta);
    if (resumed) {
      return resumed;
    }
    this.hideBoot();
    const view = new TurnView(this.doc, key, specialist);
    view.connLive = this.connStatus === 'live';
    view.steps.syncPending = !view.connLive;
    view.feedEl = this.feedEl;
    view.onPreserveAnchor = (fn) => this.scroller.preserveAnchor(fn);
    view.steps.onPreserveAnchor = view.onPreserveAnchor;
    view.onMediaLoad = (img, prevH) => this.handleImageLoad(img, prevH);
    view.onFork = (taskId) => this.hooks.onFork?.(taskId);
    view.onRegenerate = (taskId, model) =>
      this.hooks.onRegenerate?.(taskId, model);
    view.onFetchPrompt = (taskId) => this.hooks.onFetchTaskPrompt?.(taskId);
    view.onFetchModels = (spec) => this.hooks.onFetchModels?.(spec);
    view.onOpenAttachment = (att) =>
      this.hooks.codeActions?.onOpenAttachment?.(att);
    view.onObserveImage = (img) => this.imageLazy.observe(img);
    view.onSelectThread = (tk) => this.hooks.onSelectThread?.(tk);
    view.chatImageOpts = () => ({
      threadKey: this.hooks.currentThread ? this.hooks.currentThread() : '',
      observeImage: view.onObserveImage,
      lazyLoader: this.imageLazy,
      onOpenAttachment: view.onOpenAttachment,
      onPreviewPath: (p, opt) => this.hooks.onPreviewPath?.(p, opt),
      onMediaLoad: view.onMediaLoad,
    });
    view.onWaitingTick = (elapsed) => {
      if (!this.replaying && this.isTurnVisible(view)) {
        this.hooks.onWaitingFirstToken?.(view.spec || 'main', elapsed);
        this.syncRunning();
      }
    };
    if (this.replaying) {
      view.steps.deferDom = true;
    }
    view.sessionId = sessionId || '';
    view.root.dataset.sessionId = view.sessionId;
    const activeAgent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    view.syncDispatchProjection?.(activeAgent);
    setHidden(view.root, !this.isTurnVisible(view));
    this.turns.set(key, view);
    this.filterDirty = true;
    if (key !== SYS_TURN && this.activeTasks.size === 0) {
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

  sessionOwner(sessionId) {
    if (!sessionId) {
      return '';
    }
    for (const view of this.turns.values()) {
      if (view.sessionId === sessionId && view.spec) {
        return view.spec;
      }
    }
    return '';
  }

  isTurnVisible(view) {
    const agent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    if (agent) {
      if ((view.spec || 'main') === agent) {
        return true;
      }
      const sender = view.dispatchCard?.state?.sender || 'main';
      return Boolean(view.dispatchCard) && sender === agent;
    }
    return this.isSessionVisible(view.sessionId);
  }

  isSysLineVisible(el) {
    const agent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    if (!agent) {
      return this.isSessionVisible(el.dataset.sessionId);
    }
    const owner =
      el.dataset.specialist || this.sessionOwner(el.dataset.sessionId);
    return !owner || owner === agent;
  }

  syncEmptyState(visibleCount) {
    if (visibleCount > 0) {
      this.hideBoot();
      this.emptyHint?.remove();
      this.emptyHint = null;
      return;
    }
    if (!this.inner) {
      return;
    }
    if (this.turns.size === 0) {
      this.emptyHint?.remove();
      this.emptyHint = null;
      if (this.bootBanner && !this.bootBanner.parentNode) {
        const first = this.inner.children[0] || null;
        this.inner.insertBefore(this.bootBanner, first);
      }
      return;
    }
    this.hideBoot();
    if (!this.emptyHint) {
      this.emptyHint = this.doc.createElement('div');
      this.emptyHint.className = 'agent-empty muted';
      this.inner.appendChild(this.emptyHint);
    }
    const agent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    const who = agent || '当前分身';
    const text = who + ' 还没有对话记录，直接在下方输入即可开始';
    if (this.emptyHint.textContent !== text) {
      this.emptyHint.textContent = text;
    }
  }

  syncApprovalQueue({ force = false } = {}) {
    const cur = describeDecisionQueue(this.decisionState).current;
    const nextId = cur ? cur.id : '';
    const sig = cur ? `${cur.id}:${this.decisionState.items.length}` : '';
    const changed = sig !== this._approvalSig;
    this.approvalId = nextId;
    this._approvalSig = sig;
    if (changed || force) {
      this.hooks.onApproval(
        cur
          ? { ...cur, queue: this.decisionState, notes: this.decisionNotes }
          : null,
      );
      this.syncRegenGate();
    }
  }

  pendingApprovalIds() {
    return this.decisionState.items.map((it) => it.taskId);
  }

  cycleApproval(delta) {
    this.decisionState = stepDecision(this.decisionState, {
      type: 'cycle',
      delta,
    });
    this.syncApprovalQueue({ force: true });
  }

  applyFilter() {
    this.filterDirty = false;
    const notices = this.inner?.querySelectorAll?.('.conn-notice') || [];
    for (const el of notices) {
      const owner = el.dataset?.viewKey || '';
      if (el.classList) {
        setHidden(el, Boolean(owner && owner !== this.viewKey));
      }
    }
    let visibleCount = 0;
    const activeAgent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    for (const view of new Set(this.turns.values())) {
      view.syncDispatchProjection?.(activeAgent);
      const visible = this.isTurnVisible(view);
      setHidden(view.root, !visible);
      if (visible) {
        visibleCount += 1;
      }
    }
    for (const el of this.sysLines) {
      const visible = this.isSysLineVisible(el);
      setHidden(el, !visible);
      if (visible) {
        visibleCount += 1;
      }
    }
    this.syncEmptyState(visibleCount);
    this.decisionState = stepDecision(this.decisionState, {
      type: 'switch_tab',
      specialist: activeAgent || 'main',
    });
    this.syncApprovalQueue();
    this.board?.setAgent(activeAgent);
    if (!this.replaying) {
      if (!this._finishingHistory) {
        this.hooks.onPromptIndex?.();
        this._setupDeferredHydration();
      }
      this.hooks.onFilterChanged?.();
    }
  }

  taskIdForApproval(approvalId) {
    const queued = this.decisionState.items.find((it) => it.id === approvalId);
    if (queued) {
      return queued.taskId;
    }
    for (const [key, view] of this.turns) {
      if (view.approval && view.approval.id === approvalId) {
        return key;
      }
    }
    return '';
  }

  adoptResumedTask(oldTaskId, newTaskId) {
    if (!oldTaskId || !newTaskId || oldTaskId === newTaskId) {
      return;
    }
    const existingNew = this.turns.get(newTaskId);
    if (existingNew) {
      const oldView = this.turns.get(oldTaskId);
      if (
        oldView &&
        existingNew !== oldView &&
        oldView.decidedAt &&
        Date.now() - oldView.decidedAt <= 15000 &&
        oldView.spec === existingNew.spec &&
        !existingNew.promptRendered &&
        !existingNew.steps.byNum.size
      ) {
        // Early output frames for the resumed task arrived before /control
        // returned its task_id: fold the provisional output into the decided turn.
        const extra = existingNew.composeText();
        if (extra) {
          oldView._rawText = oldView._rawText
            ? oldView._rawText + '\n\n' + extra
            : extra;
          oldView.terminal = oldView.terminal || existingNew.terminal;
          oldView.renderBody({ streaming: !existingNew.terminal });
        }
        for (const [tid, v] of this.turns) {
          if (v === existingNew) {
            this.turns.delete(tid);
          }
        }
        oldView.resetDeltaPrefixesForTask?.(newTaskId);
        for (const [k, v] of existingNew.appliedDeltaByStep || []) {
          if (k.startsWith(`${newTaskId}:`)) {
            oldView.appliedDeltaByStep?.set(k, v);
          }
        }
        for (const [k, v] of existingNew.appliedDeltaSeqByStep || []) {
          if (k.startsWith(`${newTaskId}:`)) {
            oldView.appliedDeltaSeqByStep?.set(k, v);
          }
        }
        oldView.appliedDeltaSeq = Math.max(
          oldView.appliedDeltaSeq || 0, existingNew.appliedDeltaSeq || 0,
        );
        oldView.lastSeq = Math.max(oldView.lastSeq || 0, existingNew.lastSeq || 0);
        oldView.historyAppliedSeq = Math.max(
          oldView.historyAppliedSeq || 0, existingNew.historyAppliedSeq || 0,
        );
        existingNew.dispose();
        existingNew.root.remove();
        this.turns.set(newTaskId, oldView);
        if (this.activeTasks.delete(oldTaskId) && !existingNew.terminal) {
          this.activeTasks.add(newTaskId);
        }
        const priorProg = this.taskProgress.get(oldTaskId);
        if (priorProg && !this.taskProgress.has(newTaskId)) {
          this.taskProgress.set(newTaskId, priorProg);
          this.taskProgress.delete(oldTaskId);
        }
        if (existingNew.terminal) {
          this.markInactive(newTaskId);
        }
        this.consumeResumeLatch(oldView);
      }
      return;
    }
    this.pendingResumeIds.set(newTaskId, oldTaskId);
  }

  placeTurn(view, seq) {
    const prevSeq = view.firstSeq;
    if (Number.isFinite(Number(seq)) && Number(seq) > 0) {
      view.firstSeq = Math.min(view.firstSeq, Number(seq));
      view.lastSeq = Math.max(view.lastSeq || 0, Number(seq));
    }
    if (view.placed && !shouldRepositionTurn(prevSeq, view.firstSeq)) {
      return;
    }
    if (this.replaying && !view.placed && this.inner) {
      const kids = this.inner.children;
      const last = kids && kids.length ? kids[kids.length - 1] : null;
      const lastView = last && last !== this.loadMoreBtn ? this.turns.get(last.dataset?.taskId || '') : null;
      if (!last || last === this.loadMoreBtn || !lastView || !lastView.placed || lastView.firstSeq <= view.firstSeq) {
        if (view.root.parentNode !== this.inner || last !== view.root) {
          this.inner.appendChild(view.root);
        }
        view.placed = true;
        return;
      }
    }
    const comesAfter = (other) =>
      other !== view && other.placed && other.firstSeq > view.firstSeq;
    const next = [...this.turns.values()].find(comesAfter);
    const refNode = next ? next.root : null;
    const currentNext = view.root.nextElementSibling || null;
    if (view.root.parentNode !== this.inner || currentNext !== refNode) {
      this.inner.insertBefore(view.root, refNode);
    }
    view.placed = true;
  }

  oldestTurnId() {
    let oldest = null;
    for (const view of new Set(this.turns.values())) {
      if (view.key === SYS_TURN) {
        continue;
      }
      if (!oldest || view.firstSeq < oldest.firstSeq) {
        oldest = view;
      }
    }
    return oldest ? oldest.key : '';
  }

  syncLoadMore(hasMore, onLoadEarlier) {
    if (!hasMore || !onLoadEarlier) {
      this.loadMoreBtn?.remove();
      this.loadMoreBtn = null;
      return;
    }
    if (!this.loadMoreBtn) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className = 'load-earlier-btn ghost-btn sm';
      btn.textContent = '↑ 加载更早的会话记录';
      btn.onclick = () => {
        const oldest = this.oldestTurnId();
        if (!oldest || btn.disabled) {
          return;
        }
        btn.disabled = true;
        btn.textContent = '正在加载更早记录…';
        Promise.resolve(onLoadEarlier(oldest)).finally(() => {
          btn.disabled = false;
          btn.textContent = '↑ 加载更早的会话记录';
        });
      };
      this.loadMoreBtn = btn;
    }
    if (!this.loadMoreBtn.parentNode && this.inner) {
      const first = this.inner.children[0] || null;
      this.inner.insertBefore(this.loadMoreBtn, first);
    }
  }

  applyHistory(turns, events, meta = {}) {
    // If the feed already extends before this tail snapshot's created_at window
    // (user paginated via loadEarlier), keep the existing pagination frontier
    // instead of re-showing "load earlier" from the tail window's has_more_turns.
    const keepPagination = !meta.prepend && this.hasEarlierThanSnapshot(turns);
    const prevMeta = this.historyMeta || {};
    const effectiveMeta = {
      ...(keepPagination
        ? { ...meta, hasMoreTurns: Boolean(prevMeta.hasMoreTurns) }
        : meta),
      // Earlier pages belong to the same thread epoch: keep the last known
      // thread_epoch when a page passes no meta of its own.
      ...(meta.threadEpoch === undefined && prevMeta.threadEpoch
        ? { threadEpoch: prevMeta.threadEpoch }
        : {}),
    };
    this.historyMeta = effectiveMeta;
    const live = this.hooks;
    const nil = () => {};
    const historicalOnly = Boolean(meta.historicalOnly);
    const prevHistorical = this.historicalOnly;
    const prevBackfillOpen = this.backfillOpen;
    const prevPreKeys = this._preHistoryKeys;
    const prevApprovalSig = this._approvalSig;
    // In-place background refresh while reading: capture the viewport anchor
    // before mutating/pruning DOM so the reader's scroll position stays put.
    const preserveAnchor = Boolean(meta.preserveScroll) && !meta.prepend
      && !this.scroller.pinned
      ? this.scroller.captureAnchor?.()
      : null;
    // Per-view watermark captured before replay starts (local to this replay;
    // zero persistent instance fields).
    const preSeqs = new Map();
    const preHistorical = new Set();
    for (const v of new Set(this.turns.values())) {
      preSeqs.set(v, Number(v.lastSeq) || 0);
      if (v.isHistorical) preHistorical.add(v);
    }
    this._preHistoryKeys = new Set(this.turns.keys());
    this.replaying = true;
    this.historicalOnly = historicalOnly;
    this.backfillOpen = historicalOnly && Boolean(meta.backfillOpen);
    for (const view of new Set(this.turns.values())) {
      view.steps.deferDom = true;
    }
    this.hooks = historicalOnly
      ? {
          ...live,
          onSettled: nil,
          onUserPrompt: nil,
          onRunning: nil,
          onApproval: nil,
          onTurnSettled: nil,
          onFilterChanged: nil,
        }
      : { ...live, onSettled: nil, onUserPrompt: nil, onRunning: nil };
    const canDefer =
      (!historicalOnly || Boolean(meta.preserveScroll)) &&
      Array.isArray(turns) &&
      turns.length > EAGER_HISTORY_TURNS &&
      typeof globalThis.IntersectionObserver === 'function';
    const deferIds = canDefer
      ? new Set(turns.slice(0, turns.length - EAGER_HISTORY_TURNS).map((t) => t?.task_id).filter(Boolean))
      : null;
    try {
      this.loadTurns(turns);
      const heightByTaskId = meta?.heightByTaskId || {};
      if (deferIds) {
        for (const id of deferIds) {
          const view = this.turns.get(id);
          if (view && !view.terminal) {
            view.deferRender = true;
            const knownH = Number(heightByTaskId[id] || this._heightCache?.get(id) || 0);
            const estH = knownH > 40 ? Math.round(knownH) : DEFERRED_TURN_HEIGHT_PX;
            view._estimatedHeight = estH;
            if (view.root?.style) {
              view.root.style.containIntrinsicSize = 'auto ' + String(estH) + 'px';
            }
          }
        }
      }
      // Replay snapshot events strictly in seq order so monotonic watermarks
      // advance through intermediate transitions (e.g. decided -> need_decision).
      const sortedEvents = [...(events || [])].sort(
        (a, b) => (Number(a?.seq) || 0) - (Number(b?.seq) || 0),
      );
      for (const ev of sortedEvents) {
        this.applyEvent(ev, preSeqs, preHistorical);
      }
      if (historicalOnly) {
        // Group folded/resumed task rows by their shared TurnView so a done
        // parent never settles a view whose resumed child is still running.
        const byView = new Map();
        for (const turn of turns || []) {
          const view = this.turns.get(turn?.task_id);
          if (!view) continue;
          if (!byView.has(view)) byView.set(view, []);
          byView.get(view).push(turn);
        }
        for (const [view, viewTurns] of byView) {
          this.reconcileSnapshotView(view, viewTurns);
        }
        if (this.backfillOpen && !meta.prepend) {
          this.pruneGhostTurns(turns || [], meta);
        }
      }
    } finally {
      this.hooks = live;
      // historicalOnly suppresses onApproval during replay; if the queue
      // signature changed, force exactly one live notification in finishHistory.
      if (historicalOnly && this._approvalSig !== prevApprovalSig) {
        this._approvalSig = null;
      }
      this.replaying = false;
      this.historicalOnly = prevHistorical;
      this.backfillOpen = prevBackfillOpen;
      this._preHistoryKeys = prevPreKeys;
      this.syncLoadMore(effectiveMeta.hasMoreTurns, effectiveMeta.onLoadEarlier);
      this.finishHistory(
        meta.preserveScroll, meta.dispatchTasks, historicalOnly, meta.prepend,
      );
      if (preserveAnchor) {
        this.scroller.restoreAnchor?.(preserveAnchor, { settle: false });
      }
    }
  }

  isStaleSnapshotTurn(turn) {
    return threadStore.isStaleRunEvent(this.eventThreadKey(), {
      task_id: turn.task_id,
      seq: Number(turn.last_seq) || 0,
      created_at: turn.updated_at || turn.created_at,
      payload: { started_at: turn.started_at },
    });
  }

  clearViewApproval(view, taskId) {
    if (view) {
      view.approval = null;
    }
    this.decisionState = stepDecision(this.decisionState, {
      type: 'clear_task',
      taskId,
    });
  }

  hasLocalDecision(view, key) {
    if (!view) {
      return false;
    }
    if (view.sessionId && this.awaitingResume.get(view.sessionId) === view) {
      return true;
    }
    if (view.decidedAt && key === view.key) {
      return true;
    }
    for (const oldId of this.pendingResumeIds.values()) {
      if (oldId === key) {
        return true;
      }
    }
    return false;
  }

  reconcileSnapshotView(view, viewTurns) {
    let maxSnapSeq = Number(view.lastSeq) || 0;
    for (const t of viewTurns) {
      const ls = Number(t?.last_seq) || 0;
      if (ls > maxSnapSeq) maxSnapSeq = ls;
    }
    const openTurn = viewTurns.find((t) => ACTIVE_STATUSES.has(t?.status));
    if (view.isHistorical) {
      if (!view.terminal && !openTurn && viewTurns.every((t) => TERMINAL.has(t?.status))) {
        const last = viewTurns[viewTurns.length - 1];
        this.settleTurn(
          view,
          { label: last.status, terminal: true },
          last.completed_at || last.updated_at || '',
        );
        for (const t of viewTurns) {
          this.advancePhase(t.task_id, 'terminal', { specialist: t.specialist });
          this.activeTasks.delete(t.task_id);
          this.waitingTasks.delete(t.task_id);
        }
        this.activeSig = '';
      }
      view.markSettled();
    } else {
      this.reconcileOpenSnapshotTurn(
        view,
        openTurn || viewTurns[viewTurns.length - 1],
        viewTurns,
      );
    }
    if (maxSnapSeq > (view.lastSeq || 0)) {
      view.lastSeq = maxSnapSeq;
    }
  }

  snapshotWindowStart(turns, tailTurnIds = null) {
    // /history pins ancient active turns ahead of the contiguous tail window,
    // and withEarlier may prepend earlier paginated pages. Anchor the window
    // on the fresh tail subset when known, using settled rows (or the last
    // row when all are active) so older/tail-slid pages are never pruned.
    let rows = turns || [];
    if (tailTurnIds) {
      const tailSet = tailTurnIds instanceof Set ? tailTurnIds : new Set(tailTurnIds);
      const onlyTail = rows.filter((t) => t?.task_id && tailSet.has(t.task_id));
      if (onlyTail.length) {
        rows = onlyTail;
      }
    } else if (rows.length) {
      // Without an explicit tail list, drop pinned ancient active rows placed
      // ahead of the settled tail window so they cannot anchor its start.
      const sorted = [...rows].sort((a, b) => {
        const ca = String(a?.created_at || '');
        const cb = String(b?.created_at || '');
        return ca !== cb ? (ca < cb ? -1 : 1) : (Number(a?.first_seq) || 0) - (Number(b?.first_seq) || 0);
      });
      const settledRows = sorted.filter((t) => TERMINAL.has(t?.status) || t?.status === 'blocked');
      if (settledRows.length) {
        const floor = settledRows[0];
        const floorKey = `${String(floor?.created_at || '')}|${String(Number(floor?.first_seq) || 0).padStart(12, '0')}`;
        rows = sorted.filter((t) => {
          const active = !TERMINAL.has(t?.status) && t?.status !== 'blocked';
          if (!active) return true;
          const key = `${String(t?.created_at || '')}|${String(Number(t?.first_seq) || 0).padStart(12, '0')}`;
          return key >= floorKey;
        });
      }
    }
    const settled = rows.filter((t) => TERMINAL.has(t?.status) || t?.status === 'blocked');
    if (!settled.length && rows.length) {
      const last = [...rows].sort((a, b) => {
        const ca = String(a?.created_at || '');
        const cb = String(b?.created_at || '');
        return ca !== cb ? (ca < cb ? -1 : 1) : (Number(a?.first_seq) || 0) - (Number(b?.first_seq) || 0);
      }).at(-1);
      const fs = Number(last?.first_seq);
      return {
        createdAt: String(last?.created_at || ''),
        firstSeq: Number.isFinite(fs) && fs > 0 ? fs : Number.POSITIVE_INFINITY,
      };
    }
    let createdAt = '';
    let firstSeq = Number.POSITIVE_INFINITY;
    for (const turn of settled) {
      const ca = String(turn?.created_at || '');
      if (ca && (!createdAt || ca < createdAt)) {
        createdAt = ca;
      }
      const fs = Number(turn?.first_seq);
      if (Number.isFinite(fs) && fs > 0 && fs < firstSeq) {
        firstSeq = fs;
      }
    }
    return { createdAt, firstSeq };
  }

  isBeforeSnapshotWindow(view, snapCreated, snapFirstSeq) {
    if (view.createdAt && snapCreated) {
      if (view.createdAt < snapCreated) {
        return true;
      }
      // created_at has second precision: break same-second ties by first_seq.
      return Boolean(
        view.createdAt === snapCreated
        && Number.isFinite(view.firstSeq)
        && Number.isFinite(snapFirstSeq)
        && view.firstSeq < snapFirstSeq
      );
    }
    if (!view.createdAt && Number.isFinite(view.firstSeq)) {
      return view.firstSeq < snapFirstSeq;
    }
    return false;
  }

  hasEarlierThanSnapshot(turns) {
    if (!this.turns.size || !turns?.length) {
      return false;
    }
    const { createdAt, firstSeq } = this.snapshotWindowStart(turns);
    for (const view of new Set(this.turns.values())) {
      if (view.key === SYS_TURN) {
        continue;
      }
      if (this.isBeforeSnapshotWindow(view, createdAt, firstSeq)) {
        return true;
      }
    }
    return false;
  }

  reconcileOpenSnapshotTurn(view, turn, viewTurns = [turn]) {
    // Full-window refresh aligns open pre-existing turns (by view identity, so
    // folded T1->T2 resume turns converge too). Terminal alignment completes a
    // view only when all mapped rows are terminal; non-terminal rows never
    // regress a turn that already settled, locally decided, or saw newer SSE.
    if (
      !this.backfillOpen
      || !viewTurns.some((t) => this._preHistoryKeys?.has(t.task_id))
      || view.terminal
    ) {
      return;
    }
    const snapSeq = Math.max(
      0,
      ...viewTurns.map((t) => Number(t.last_seq) || 0),
    );
    if (snapSeq && view.lastSeq > snapSeq) {
      // The live view is ahead of this snapshot row: never regress lifecycle
      // state, but the prompt text is immutable and still has to hydrate.
      const withPrompt = viewTurns.find((t) => String(t.prompt || ''));
      if (withPrompt && !view.dispatchCard
        && !this.hasRenderedTaskPrompt(view, withPrompt.task_id)) {
        this.hydrateTurnPrompt(view, withPrompt);
      }
      return;
    }
    if (
      !TERMINAL.has(turn.status)
      && (
        viewTurns.some((t) => this.hasLocalDecision(view, t.task_id))
        || (
          turn.status === 'need_decision'
          && viewTurns.some((t) => this.activeTasks.has(t.task_id))
        )
        || (ACTIVE_STATUSES.has(turn.status) && this.isStaleSnapshotTurn(turn))
      )
    ) {
      return;
    }
    this.hydrateTurnPrompt(view, turn, { refreshDispatch: true });
    if (TERMINAL.has(turn.status)) {
      for (const t of viewTurns) {
        this.clearViewApproval(view, t.task_id);
      }
      view.isBlocked = turn.status === 'blocked';
      const settledCard = Boolean(
        view.dispatchCard
        && TERMINAL.has(view.dispatchCard.state?.status)
        && !this.activeTasks.has(turn.task_id)
      );
      if (!settledCard) {
        const stamp = turn.completed_at || turn.updated_at || '';
        if (view.dispatchCard) {
          const text = !view.composeText() ? String(turn.summary_preview || '') : '';
          this.settleTurn(view, { text, label: turn.status }, stamp);
          view.isTopLevel = false;
        } else {
          this.settleTurn(view, { label: turn.status, terminal: true }, stamp);
          view.markSettled();
        }
      }
      for (const t of viewTurns) {
        this.advancePhase(t.task_id, 'terminal', { specialist: t.specialist });
        this.activeTasks.delete(t.task_id);
        this.waitingTasks.delete(t.task_id);
      }
      this.activeSig = '';
    } else if (turn.status === 'need_decision') {
      this.activeTasks.delete(turn.task_id);
      this.waitingTasks.add(turn.task_id);
      this.advancePhase(turn.task_id, 'approval', { specialist: turn.specialist });
      this.activeSig = '';
    } else if (ACTIVE_STATUSES.has(turn.status) && view.approval) {
      this.clearViewApproval(view, turn.task_id);
    }
  }

  pruneGhostTurns(turns, meta) {
    // Never prune from an empty snapshot (fail-open when new turns raced in)
    // or from a retired-epoch snapshot (it is an older prefix).
    if (
      !turns.length
      || (meta.epoch && threadStore.epoch && meta.epoch !== threadStore.epoch)
    ) {
      return;
    }
    const snapIds = new Set();
    for (const turn of turns) {
      if (turn?.task_id) {
        snapIds.add(turn.task_id);
      }
    }
    // /history tails turns by created_at ASC: only turns inside that created_at
    // window and not newer than the snapshot cursor are covered by the snapshot.
    const { createdAt: snapCreated, firstSeq: snapFirst } =
      this.snapshotWindowStart(turns, meta?.tailTurnIds || null);
    const keptViews = new Set();
    for (const [k, v] of this.turns) {
      if (snapIds.has(k)) {
        keptViews.add(v);
      }
    }
    const snapLatest = Number(meta.latestSeq) || 0;
    const ghosts = new Set();
    for (const key of this._preHistoryKeys || []) {
      const view = this.turns.get(key);
      if (!view || key === SYS_TURN || keptViews.has(view) || ghosts.has(view)) {
        continue;
      }
      // Keep optimistic unsent turns and turns without a proven createdAt.
      if (
        !view.createdAt
        || view.key.startsWith('pending:')
        || !Number.isFinite(view.firstSeq)
        || view.firstSeq === Number.POSITIVE_INFINITY
      ) {
        continue;
      }
      // Always keep turns that received live SSE after this snapshot's cursor,
      // and turns older than the created_at tail window (even across epoch flips).
      if (
        (snapLatest > 0 && view.lastSeq > snapLatest)
        || this.isBeforeSnapshotWindow(view, snapCreated, snapFirst)
      ) {
        continue;
      }
      ghosts.add(view);
    }
    for (const view of ghosts) {
      this.removeGhostTurn(view);
    }
  }

  removeGhostTurn(view) {
    const keys = [];
    for (const [k, v] of this.turns) {
      if (v === view) {
        keys.push(k);
      }
    }
    for (const k of keys) {
      this.turns.delete(k);
      this.activeTasks.delete(k);
      this.waitingTasks.delete(k);
      this.taskProgress.delete(k);
      this.pendingResumeIds.delete(k);
      this.clearViewApproval(null, k);
      if (this.lastTaskId === k) {
        this.lastTaskId = '';
      }
    }
    for (const [sid, v] of this.awaitingResume) {
      if (v === view) {
        this.awaitingResume.delete(sid);
      }
    }
    this.frames.cancel(view);
    view.approval = null;
    view.dispose();
    view.root.remove();
    if (view.dispatchCard) {
      const item = this.board?.items?.get?.(view.key);
      if (item) {
        item.status = 'done';
        this.board.render?.();
      }
    }
    this.filterDirty = true;
    this.activeSig = '';
  }

  finishHistory(
    preserveScroll = false, dispatchTasks = null, historicalOnly = false,
    prepend = false,
  ) {
    const placed = new Set(this.turns.values());
    const cards = [];
    const eagerViews = [];
    for (const view of placed) {
      view.steps.flush();
      if (!view.placed) {
        this.placeTurn(view, Number.POSITIVE_INFINITY);
      }
      if (!view.deferRender) {
        eagerViews.push(view);
      }
      if (view.dispatchCard && !historicalOnly) {
        cards.push(view.dispatchCard);
      }
    }
    this._batchMeasureLongReplies(eagerViews);
    if (!historicalOnly) {
      this.board?.seedFromCards(cards);
      if (Array.isArray(dispatchTasks)) {
        this.applyDispatchBoardTasks(dispatchTasks);
      } else if (this.board?.items.size) {
        this.board.scheduleBoardFetch();
      }
    }
    this.frames.flushNow({ follow: false });
    this.activeSig = '';
    // Defer the prompt-index notification to the end of finishHistory (after
    // restoreViewScroll) so a full replay rebuilds the rail DOM exactly once.
    this._finishingHistory = true;
    try {
      this.applyFilter();
    } finally {
      this._finishingHistory = false;
    }
    try {
      this.syncRunning();
      this.hooks.onHistoryRendered?.({
        prepend: Boolean(prepend),
        preserveScroll: Boolean(preserveScroll),
      });
      if (!preserveScroll) {
        this.domReady = true;
        this.restoreViewScroll();
        if (this.scroller.pinned) {
          this.hooks.onHistoryPinned?.();
        }
      }
    } finally {
      this.hooks.onPromptIndex?.();
    }
    this._setupDeferredHydration();
  }

  _batchMeasureLongReplies(views) {
    if (!views.length || typeof this.feedEl?.getBoundingClientRect !== 'function') {
      return;
    }
    const feedRect = this.feedEl.getBoundingClientRect();
    if (!feedRect) {
      return;
    }
    // Single feed rect read, then all turn rect reads, then all class writes.
    const candidates = [];
    for (const view of views) {
      if (view.needsLongLayout?.() && view.root?.isConnected && typeof view.root.getBoundingClientRect === 'function') {
        candidates.push(view);
      }
    }
    for (const view of candidates) {
      const r = view.root.getBoundingClientRect();
      view._frameIntersecting = !view.root.classList.contains('hidden')
        && r.bottom > feedRect.top && r.top < feedRect.bottom;
      view._skipSyncMeasure = true;
    }
    try {
      for (const view of candidates) {
        view.syncLongReply(view.composeText(), false, { measured: true });
      }
    } finally {
      for (const view of candidates) {
        view._skipSyncMeasure = false;
        view._frameIntersecting = null;
      }
    }
  }

  _teardownHydration() {
    if (this._turnObserver) {
      this._turnObserver.disconnect();
      this._turnObserver = null;
    }
    const win = this.doc?.defaultView || globalThis;
    if (this._hydrateIdleId != null) {
      (win.cancelIdleCallback || win.clearTimeout)?.(this._hydrateIdleId);
      this._hydrateIdleId = null;
    }
    this._hydrateQueue = [];
  }

  flushDeferredRenders() {
    this._teardownHydration();
    for (const view of new Set(this.turns.values())) {
      if (view.deferRender) {
        view.flushDeferredBody();
      }
    }
  }

  _hydrateTurn(view) {
    if (!view || !view.deferRender) {
      return;
    }
    const run = () => {
      view.flushDeferredBody();
      if (view.root?.style) {
        view.root.style.containIntrinsicSize = '';
      }
    };
    if (this.domReady && this.scroller?.preserveAnchor) {
      this.scroller.preserveAnchor(run);
    } else {
      run();
    }
  }

  _setupDeferredHydration() {
    const pending = [...new Set(this.turns.values())].filter((v) => v.deferRender);
    if (!pending.length || typeof globalThis.IntersectionObserver !== 'function') {
      return;
    }
    this._teardownHydration();
    this._turnObserver = new globalThis.IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          // While pinned to the live bottom, never hydrate turns above the
          // viewport behind the user's back (avoids Long Tasks on old turns).
          const rect = entry.boundingClientRect;
          if (
            this.scroller?.pinned &&
            rect &&
            Number.isFinite(rect.bottom) &&
            rect.bottom < 0
          ) {
            continue;
          }
          const el = entry.target;
          this._turnObserver?.unobserve(el);
          const view = this.turns.get(el?.dataset?.taskId || '');
          if (view) this._hydrateTurn(view);
        }
      },
      { root: this.feedEl, rootMargin: '600px 0px 600px 0px' },
    );
    for (const view of pending) {
      if (view.root) this._turnObserver.observe(view.root);
    }
  }

  captureSnapshotMeta() {
    const heightByTaskId = {};
    for (const view of new Set(this.turns.values())) {
      if (!view?.placed || view.deferRender) continue;
      const h = Number(view.root?.offsetHeight)
        || (typeof view.root?.getBoundingClientRect === 'function'
          ? Number(view.root.getBoundingClientRect()?.height) || 0
          : 0);
      if (h > 40) heightByTaskId[view.key] = Math.round(h);
    }
    const mode = this.scroller?.pinned ? 'PINNED' : 'READING';
    let taskId = '';
    let offsetWithinTurn = 0;
    if (mode === 'READING' && typeof this.feedEl?.getBoundingClientRect === 'function') {
      const feedTop = this.feedEl.getBoundingClientRect().top;
      for (const view of new Set(this.turns.values())) {
        if (!view?.placed || view.root?.classList?.contains('hidden')) continue;
        if (typeof view.root?.getBoundingClientRect !== 'function') continue;
        const r = view.root.getBoundingClientRect();
        if (r.bottom > feedTop + 8) {
          taskId = view.key;
          // Signed on purpose: when the reader sits slightly above the turn
          // (r.top > feedTop) the negative offset carries the scrollTop so
          // restoreSnapshotScroll reproduces it exactly instead of snapping
          // the turn to the viewport top.
          offsetWithinTurn = feedTop - r.top;
          break;
        }
      }
    }
    return {
      heightByTaskId,
      scrollAnchor: { taskId, offsetWithinTurn, mode },
    };
  }

  restoreSnapshotScroll(data, savedTop = 0) {
    const anchor = data?.scrollAnchor;
    if (anchor?.mode === 'READING' && anchor.taskId) {
      const view = this.turns.get(anchor.taskId);
      if (view?.placed) {
        if (view.deferRender) {
          view.flushDeferredBody();
          if (view.root?.style) view.root.style.containIntrinsicSize = '';
        }
        const rootTop = typeof view.root?.getBoundingClientRect === 'function'
          && typeof this.feedEl?.getBoundingClientRect === 'function'
          ? view.root.getBoundingClientRect().top - this.feedEl.getBoundingClientRect().top + this.feedEl.scrollTop
          : Number(view.root?.offsetTop) || 0;
        this.scroller?.restore?.(Math.max(0, rootTop + (Number(anchor.offsetWithinTurn) || 0)));
        return;
      }
    }
    this.restoreViewScroll();
  }

  _appliedDeltaPrefix(tid, baseSeq, uptoSeq, step, attempt = 0) {
    // The live tail is bounded: once events at or below baseSeq were dropped
    // the applied prefix is unknown (null) instead of a truncated suffix —
    // callers must not silently drop the merged frame in that case.
    if (baseSeq > 0 && baseSeq < (this._liveTailFloor || 0)) {
      return null;
    }
    // A retry restarts the step at attempt+1: mixing attempts into one prefix
    // makes it unmatchable against the new attempt's merged frame. Only
    // explicit attempt labels are compared (legacy frames carry none).
    const frameAttempt = Number(attempt) || 0;
    let out = '';
    for (const ev of this._liveTail || []) {
      if (ev.task_id !== tid || ev.kind !== 'text_delta') continue;
      const seq = Number(ev.seq);
      if (seq <= baseSeq || seq > uptoSeq) continue;
      if (step && Number(ev.payload?.step) && Number(ev.payload.step) !== step) {
        continue;
      }
      const evAttempt = Number(ev.payload?.attempt) || 0;
      if (frameAttempt && evAttempt && evAttempt !== frameAttempt) continue;
      out += String(ev.payload?.delta || '');
    }
    return out;
  }

  _appliedStepText(tid, step, attempt) {
    const view = this.turns.get(tid);
    if (!view) return '';
    const dKey = typeof view.deltaAttemptKey === 'function'
      ? view.deltaAttemptKey(step, attempt, tid)
      : `${tid}:${Number(attempt) || 1}:${step}`;
    return String(view.appliedDeltaByStep?.get(dKey) || '');
  }

  applySyncDelta(data, { baseSeq = 0, appliedFloor = 0, sseFloorAtStart = 0, snapshotEvents = null } = {}) {
    const replace = data?.replace_events && typeof data.replace_events === 'object'
      ? data.replace_events
      : {};
    const replacedIds = new Set(Object.keys(replace));
    const latestSeq = Number(data?.latest_seq) || 0;
    const liveSeq = new Map();
    for (const [tid, v] of this.turns) {
      liveSeq.set(tid, Number(v?.lastSeq) || 0);
    }
    for (const tid of data?.deleted_task_ids || []) {
      const view = this.turns.get(String(tid));
      if (view) {
        this.turns.delete(String(tid));
        view.root?.remove?.();
        view.dispose?.();
      }
      this.taskProgress.delete(String(tid));
      this.activeTasks.delete(String(tid));
      this.waitingTasks.delete(String(tid));
      this.retiredQueueTasks.add(String(tid));
    }
    for (const turn of data?.turns || []) {
      if (!turn?.task_id) continue;
      const view = this.loadHistoryTurn(turn);
      if (!view) {
        const stale = this.turns.get(turn.task_id);
        if (stale) {
          this.turns.delete(turn.task_id);
          stale.root?.remove?.();
          stale.dispose?.();
        }
        this.retiredQueueTasks.add(turn.task_id);
        continue;
      }
      if (!view.placed) {
        this.placeTurn(view, Number.POSITIVE_INFINITY);
      }
      const tid = turn.task_id;
      if (ACTIVE_STATUSES.has(turn.status) && (liveSeq.get(tid) || 0) <= latestSeq) {
        this.activeTasks.add(tid);
        const curPhase = this.taskProgress.get(tid)?.phase;
        if (!WAITING_PHASES.has(curPhase) && curPhase !== 'streaming') {
          this.advancePhase(tid, turn.status === 'queued' ? 'queued' : 'running', {
            specialist: turn.specialist,
            queuePosition: Number(turn.queue_position) || 0,
          });
        }
      }
    }

    const liveHooks = this.hooks;
    const nil = () => {};
    const prevReplaying = this.replaying;
    const prevSilentSync = this._silentSyncReplay;
    this.replaying = true;
    this._silentSyncReplay = true;
    this.hooks = {
      ...liveHooks,
      onSettled: nil,
      onTurnSettled: nil,
      onUserPrompt: nil,
      onRunning: nil,
    };
    try {
      // Group replaced task_ids by their resolved TurnView. Decision-resume
      // chains ([Decision from ...]) alias T1 and T2 to one shared TurnView;
      // resetting per task_id would wipe the prior turn's body and steps.
      const viewGroups = new Map();
      for (const tid of replacedIds) {
        const view = this.turns.get(tid);
        if (!view) continue;
        let group = viewGroups.get(view);
        if (!group) {
          group = new Set();
          viewGroups.set(view, group);
        }
        group.add(tid);
      }
      for (const [view, groupTids] of viewGroups) {
        const aliasSet = new Set(groupTids);
        let primaryTid = [...groupTids][0];
        let vLive = liveSeq.get(primaryTid) || 0;
        for (const [tid, v] of this.turns) {
          if (v === view) {
            aliasSet.add(tid);
            if ((liveSeq.get(tid) || 0) > vLive) {
              vLive = liveSeq.get(tid) || 0;
              primaryTid = tid;
            }
          }
        }
        const hasNewerLive = vLive > latestSeq;
        let tail = [];
        let savedProg = null;
        let savedActive = false;
        if (hasNewerLive) {
          tail = (this._liveTail || []).filter(
            (ev) => aliasSet.has(ev.task_id) && Number(ev.seq) > latestSeq,
          );
          if (!tail.length) {
            // Never discard live DOM we cannot replay; snapshot prefix still updates.
            continue;
          }
          savedProg = this.taskProgress.get(primaryTid)
            ? { ...this.taskProgress.get(primaryTid) }
            : null;
          savedActive = [...aliasSet].some((tid) => this.activeTasks.has(tid));
        }
        let replayList;
        if (aliasSet.size === 1) {
          replayList = replace[primaryTid] || replace[[...groupTids][0]] || [];
        } else {
          const bySeq = new Map();
          if (Array.isArray(snapshotEvents)) {
            for (const ev of snapshotEvents) {
              if (!ev || !aliasSet.has(String(ev.task_id || ''))) continue;
              const s = Number(ev.seq) || 0;
              if (s > 0 && s <= latestSeq) bySeq.set(s, ev);
            }
          }
          for (const tid of aliasSet) {
            for (const ev of replace[tid] || []) {
              const s = Number(ev?.seq) || 0;
              if (s > 0 && s <= latestSeq) bySeq.set(s, ev);
            }
          }
          replayList = [...bySeq.values()].sort((a, b) => Number(a.seq) - Number(b.seq));
        }
        // replace_events listing a task with no events means "nothing to
        // re-render": resetting here would wipe the body the user is reading
        // and replay nothing back into it.
        if (!replayList.length) continue;
        view.resetForReplay?.();
        for (const ev of replayList) {
          this.applyEvent(ev);
        }
        view.lastSeq = Math.max(Number(view.lastSeq) || 0, latestSeq);
        if (hasNewerLive) {
          const tailContinuesRun = tail.some(
            (ev) =>
              ev.kind === 'text_delta' ||
              ev.kind === 'step' ||
              (ev.kind === 'state_sync' && (ev.payload?.state === 'running' || ev.payload?.state === 'queued')),
          );
          if (tailContinuesRun) {
            view.reopenForRun?.();
            this.reopenTurnForRun(primaryTid);
          }
          for (const ev of tail) {
            this.applyEvent(ev);
          }
          if (!view.terminal) {
            if (savedActive) this.activeTasks.add(primaryTid);
            if (savedProg && (savedProg.phase === 'streaming' || WAITING_PHASES.has(savedProg.phase))) {
              this.taskProgress.set(primaryTid, savedProg);
            }
          }
        }
      }
    } finally {
      this.replaying = prevReplaying;
      this._silentSyncReplay = prevSilentSync;
      this.hooks = liveHooks;
    }

    const floor = Math.max(Number(appliedFloor) || 0, Number(sseFloorAtStart) || 0);
    for (const ev of data?.events || []) {
      if (!ev || replacedIds.has(ev.task_id)) continue;
      const seq = Number(ev.seq) || 0;
      if (seq <= baseSeq) continue;
      if (seq <= floor) continue;
      const vLive = liveSeq.get(ev.task_id) || 0;
      if (vLive >= seq && vLive > 0) continue;
      if (ev.kind === 'text_delta' && vLive > baseSeq && vLive < seq) {
        const step = Number(ev.payload?.step) || 0;
        const attempt = ev.payload?.attempt;
        const chunk = String(ev.payload?.delta || '');
        const prefix = this._appliedDeltaPrefix(
          ev.task_id, baseSeq, vLive, step, attempt,
        );
        if (prefix && chunk.startsWith(prefix)) {
          const rest = chunk.slice(prefix.length);
          if (!rest) continue;
          this.applyEvent({ ...ev, payload: { ...ev.payload, delta: rest } });
          continue;
        }
        // Unknown (trimmed tail) or mismatched reconstruction — e.g. the live
        // tail spans a retry attempt. Align the frame against this view's own
        // per-(task, attempt, step) applied text instead of dropping it, so
        // no delta character is ever lost.
        const applied = this._appliedStepText(ev.task_id, step, attempt);
        let k = Math.min(applied.length, chunk.length);
        for (; k >= 1; k -= 1) {
          if (applied.endsWith(chunk.slice(0, k))) break;
        }
        const rest = chunk.slice(k);
        if (!rest) continue;
        this.applyEvent({ ...ev, payload: { ...ev.payload, delta: rest } });
        continue;
      }
      this.applyEvent(ev);
    }
    this.applyFilter();
    this.syncRunning();
    this.hooks.onPromptIndex?.();
  }

  reconcileHistory(data, meta = {}) {
    if (!data || typeof data !== 'object') {
      return 0;
    }
    const tk = this.eventThreadKey();
    const live = this.hooks;
    const nil = () => {};
    const prevReplaying = this.replaying;
    const prevHistorical = this.historicalOnly;
    const prevBackfillOpen = this.backfillOpen;
    const prevPreKeys = this._preHistoryKeys;
    const turns = Array.isArray(data.turns) ? data.turns : [];
    const events = Array.isArray(data.events) ? data.events : [];
    // Highest seq this reconcile actually consumed. Task-less events (thread
    // level state_sync → system lines) are skipped below, so the caller must
    // not advance the session cursor past them or the next SSE reconnect would
    // never replay the missing line.
    let appliedMaxSeq = 0;
    let unappliedSeq = 0;
    const markApplied = (seq) => {
      if (seq > 0 && !unappliedSeq) {
        appliedMaxSeq = Math.max(appliedMaxSeq, seq);
      }
    };
    const keepPagination = this.hasEarlierThanSnapshot(turns);
    const preSeqs = new Map();
    for (const v of new Set(this.turns.values())) {
      preSeqs.set(v, Number(v.lastSeq) || 0);
    }
    const pinned = this.scroller.pinned;
    const snap = pinned ? null : this.scroller.captureAnchor?.();
    this._preHistoryKeys = new Set(this.turns.keys());
    this.replaying = true;
    this.historicalOnly = true;
    this.backfillOpen = true;
    for (const view of new Set(this.turns.values())) {
      view.steps.deferDom = true;
    }
    this.hooks = {
      ...live,
      onSettled: nil,
      onUserPrompt: nil,
      onRunning: nil,
      onApproval: nil,
      onTurnSettled: nil,
      onFilterChanged: nil,
    };
    const liveBoard = this.board;
    this.board = null;
    try {
      for (const turn of turns) {
        if (!turn?.task_id) {
          continue;
        }
        if (
          turn.queue_state === 'queue_deleted'
          || turn.queue_state === 'queue_steered'
        ) {
          this.loadHistoryTurn(turn);
          continue;
        }
        if (this.turns.has(turn.task_id)) {
          const existing = this.turns.get(turn.task_id);
          if (existing && String(turn.prompt || '')) {
            const snapSeq = Number(turn.last_seq) || 0;
            const staleRow = snapSeq > 0 && (Number(existing.lastSeq) || 0) > snapSeq;
            const guarded = existing.terminal
              || this.hasLocalDecision(existing, turn.task_id)
              || staleRow;
            if (
              !this.promptOwnedByCard(existing, turn)
              && !this.hasRenderedTaskPrompt(existing, turn.task_id)
              && (!guarded || staleRow)
            ) {
              // Hydrate a missing prompt on an existing shell view without
              // touching its lifecycle/watermark; terminal/decided rows keep
              // their authoritative state. A lagging row (staleRow) carries
              // the same immutable prompt, so it still hydrates.
              this.hydrateTurnPrompt(
                existing,
                turn,
                { refreshDispatch: !guarded },
              );
            }
          }
          continue;
        }
        const view = this.loadHistoryTurn(turn);
        if (
          !view
          || view.terminal
          || this.hasLocalDecision(view, turn.task_id)
          || this.isStaleSnapshotTurn(turn)
        ) {
          if (view?.isHistorical) view.markSettled();
          continue;
        }
        if (view?.isHistorical) {
          view.markSettled();
        } else if (turn.status === 'need_decision') {
          this.advancePhase(turn.task_id, 'approval', {
            specialist: turn.specialist,
          });
          this.waitingTasks.add(turn.task_id);
        } else if (ACTIVE_STATUSES.has(turn.status)) {
          this.advancePhase(
            turn.task_id,
            turn.status === 'queued' ? 'queued' : 'running',
            {
              specialist: turn.specialist,
              queuePosition: Number(turn.queue_position) || 0,
            },
          );
          this.markActive(turn.task_id, turn.specialist);
        }
      }
      for (const turn of turns) {
        const view = turn?.task_id ? this.turns.get(turn.task_id) : null;
        if (!view?.terminal || !ACTIVE_STATUSES.has(turn.status)) {
          continue;
        }
        const wire = {
          task_id: turn.task_id,
          specialist: turn.specialist || view.spec,
          seq: Number(turn.last_seq) || 0,
          created_at: turn.updated_at || turn.started_at || '',
          payload: { state: turn.status, started_at: turn.started_at || '' },
        };
        if (
          threadStore.shouldReopenTerminal(tk, wire, {
            terminal: true,
            isBlocked: Boolean(view.isBlocked),
            settledAt: view.settledAt,
            runStartedAt: view.runStartedAt || '',
          })
        ) {
          this.reopenTurnForRun(turn.task_id);
          this.markActive(turn.task_id, turn.specialist);
        }
      }
      for (const rawEv of events) {
        let ev = rawEv;
        const id = ev?.task_id || '';
        const seq = Number(ev?.seq) || 0;
        if (!id) {
          if (seq > 0 && !unappliedSeq) {
            unappliedSeq = seq;
          }
          continue;
        }
        markApplied(seq);
        if (ev.kind === 'state_sync' && ev.payload?.state === 'switched') {
          continue;
        }
        const view = this.turns.get(id);
        const isTerm = Boolean(terminalEventStatus(ev));
        const preSeq = view ? (preSeqs.get(view) ?? 0) : 0;
        if (view && preSeqs.has(view) && seq > 0 && seq <= preSeq) {
          continue;
        }
        if (
          ev.kind === 'need_decision'
          && view
          && !view.terminal
          && (
            view.approval?.id === (ev.payload?.approval_id || id || 'default')
            || this.hasLocalDecision(view, id)
          )
        ) {
          continue;
        }
        if (view?.terminal && !isTerminalReplayEventAllowed(ev)) {
          continue;
        }
        // onDelta aligns compacted snapshot deltas against the rendered text
        // (active step, active segment, and sealed segments) via alignReplayDelta
        // whenever this.replaying is true, and records the full step prefix.
        this.historicalOnly = false;
        try {
          this.handlers[ev.kind]?.(ev);
        } finally {
          this.historicalOnly = true;
        }
        if (view) {
          this.placeTurn(view, ev.seq);
          if (seq > 0) {
            view.historyAppliedSeq = Math.max(view.historyAppliedSeq || 0, seq);
          }
        }
      }
      for (const turn of turns) {
        if (!turn?.task_id) {
          continue;
        }
        const view = this.turns.get(turn.task_id);
        if (!view) {
          continue;
        }
        const serverTerminal =
          TERMINAL.has(turn.status) || turn.status === 'blocked';
        const turnSeq = Number(turn.last_seq) || 0;
        const staleRow = Boolean(turnSeq && view.lastSeq > turnSeq);
        const sharedWithActive = turns.some(
          (other) => other?.task_id
            && other.task_id !== turn.task_id
            && this.turns.get(other.task_id) === view
            && (ACTIVE_STATUSES.has(other.status) || other.status === 'need_decision'),
        );
        if (
          turn.status === 'need_decision'
          && !view.terminal
          && !staleRow
          && !sharedWithActive
          && !this.activeTasks.has(turn.task_id)
          && !this.hasLocalDecision(view, turn.task_id)
        ) {
          this.advancePhase(turn.task_id, 'approval', {
            specialist: turn.specialist,
          });
          this.waitingTasks.add(turn.task_id);
        }
        if (serverTerminal && !view.terminal && !staleRow && !sharedWithActive) {
          if (turn.status === 'blocked') {
            view.isBlocked = true;
          }
          this.settleTurn(
            view,
            { label: turn.status, terminal: true },
            turn.completed_at || turn.updated_at || '',
          );
          this.advancePhase(turn.task_id, 'terminal', {
            specialist: turn.specialist,
          });
          this.markInactive(turn.task_id);
        }
        if (serverTerminal) {
          const tSeq = Number(turn.last_seq) || 0;
          const prevLatch = threadStore.runLatch(tk, turn.task_id);
          if (!prevLatch?.seq || !tSeq || tSeq >= prevLatch.seq) {
            threadStore.latchRun(tk, turn.task_id, {
              status: turn.status,
              seq: tSeq,
              settledAt: turn.completed_at || turn.updated_at || '',
              startedAt: turn.started_at || '',
              specialist: turn.specialist || '',
            });
          }
        }
        if (this.isStructuredDispatch(turn)) {
          const cardTerminal =
            view.dispatchCard && TERMINAL.has(view.dispatchCard.state.status);
          if (!cardTerminal || serverTerminal) {
            view.updateDispatch(
              {
                taskId: turn.task_id,
                sender: turn.sender_specialist || 'main',
                status: turn.status,
                reportStatus: turn.report_status,
                summary:
                  turn.summary_preview ||
                  view.dispatchCard?.state?.summary ||
                  '',
                queuePosition: Number(turn.queue_position) || 0,
                startedAt: turn.started_at,
                completedAt: turn.completed_at,
                createdAt: turn.created_at,
                updatedAt: turn.updated_at || turn.completed_at,
                promptTruncated: turn.prompt_truncated,
                dispatch: turn.dispatch,
              },
              this.dispatchHooks(),
            );
          }
        }
      }
    } finally {
      this.board = liveBoard;
      this.hooks = live;
      this.replaying = prevReplaying;
      this.historicalOnly = prevHistorical;
      this.backfillOpen = prevBackfillOpen;
      this._preHistoryKeys = prevPreKeys;
      for (const view of new Set(this.turns.values())) {
        view.steps.flush();
        if (!view.placed) {
          this.placeTurn(view, Number.POSITIVE_INFINITY);
        }
        if (view.dispatchCard) {
          this.board?.upsertFromCard(view.dispatchCard);
        }
      }
      const hasMore = keepPagination
        ? Boolean(this.historyMeta?.hasMoreTurns)
        : Boolean(data.has_more_turns ?? this.historyMeta?.hasMoreTurns);
      this.historyMeta = { ...this.historyMeta, hasMoreTurns: hasMore };
      this.syncLoadMore(
        hasMore,
        meta.onLoadEarlier || this.historyMeta?.onLoadEarlier,
      );
      if (Array.isArray(data.dispatch_tasks)) {
        this.applyDispatchBoardTasks(data.dispatch_tasks);
      } else {
        this.board?.scheduleBoardFetch();
      }
      this.frames.flushNow({ follow: false });
      this.activeSig = '';
      this.applyFilter();
      // Replay muted onApproval while applyFilter refreshed _approvalSig;
      // force-push the reconciled queue so missed/revoked approvals update UI.
      this.syncApprovalQueue({ force: true });
      this.syncRunning({ force: true });
      if (pinned) {
        this.scroller.scrollToBottom({ settle: true });
      } else if (snap) {
        this.scroller.restoreAnchor(snap, { settle: false });
      }
      this.hooks.onHistoryRendered?.({
        prepend: false,
        preserveScroll: true,
      });
      this.hooks.onPromptIndex?.();
    }
    return unappliedSeq && (!appliedMaxSeq || unappliedSeq <= appliedMaxSeq)
      ? unappliedSeq - 1
      : appliedMaxSeq;
  }

  findPriorSessionTurn(sessionId, excludeTaskId = '') {
    // Pick the most recent turn in this session by seq watermark (Map insertion
    // order is scrambled whenever loadEarlier prepends older pages).
    let best = null;
    for (const view of new Set(this.turns.values())) {
      if (
        !sessionId
        || view.sessionId !== sessionId
        || view.key === SYS_TURN
        || view.key === excludeTaskId
      ) {
        continue;
      }
      const vSeq = Number(view.lastSeq) || 0;
      const bSeq = Number(best?.lastSeq) || 0;
      if (
        !best
        || vSeq > bSeq
        || (vSeq === bSeq && (view.firstSeq || 0) > (best.firstSeq || 0))
      ) {
        best = view;
      }
    }
    return best;
  }

  dispatchHooks() {
    return {
      api: this.hooks.api,
      threadKey: () =>
        this.hooks.currentThread ? this.hooks.currentThread() : '',
      onSwitch: (spec) => this.hooks.onSwitchSpecialist?.(spec),
      onFileChip: (file, taskId) => this.hooks.onFileChip?.(file, taskId),
      onStopTask: (taskId) => this.hooks.onStopTask?.(taskId),
      onPreserveAnchor: (fn) => this.scroller.preserveAnchor(fn),
    };
  }

  isStructuredDispatch(meta) {
    return (
      meta?.kind === 'dispatch' &&
      meta.sender !== 'peer_reply' &&
      Boolean(meta.dispatch)
    );
  }

  hydrateTurnPrompt(view, meta = {}, { refreshDispatch = false } = {}) {
    if (!view || !meta) {
      return;
    }
    const prompt = String(meta.prompt || '');
    if (prompt) {
      view.promptText = prompt;
    }
    if (this.isStructuredDispatch(meta)) {
      if (!view.dispatchCard || refreshDispatch) {
        const created = !view.dispatchCard;
        view.updateDispatch(
          {
            taskId: meta.task_id || view.key,
            sender: meta.sender_specialist || 'main',
            status: meta.status,
            reportStatus: meta.report_status,
            summary: meta.summary_preview,
            queuePosition: Number(meta.queue_position) || 0,
            startedAt: meta.started_at || '',
            completedAt: meta.completed_at,
            createdAt: meta.created_at || '',
            updatedAt: meta.updated_at || '',
            promptTruncated: Boolean(meta.prompt_truncated),
            dispatch: meta.dispatch,
          },
          this.dispatchHooks(),
        );
        if (created) {
          view.syncDispatchProjection?.(
            this.hooks.activeAgent ? this.hooks.activeAgent() : '',
          );
          this.filterDirty = true;
        }
        this.board?.upsertFromCard(view.dispatchCard);
      }
    } else if (prompt) {
      // Idempotent per source task_id (not promptRendered/_provMemoKey, which
      // onDecision resets so a resumed decision task can add its own line).
      const taskId = String(meta.task_id || view.key || '');
      if (!this.hasRenderedTaskPrompt(view, taskId)) {
        this.renderPromptInput(view, { ...meta, task_id: taskId });
        this.filterDirty = true;
      }
    }
    this.hydrateTurnAttachments(view, meta.attachments);
  }

  hasRenderedTaskPrompt(view, taskId) {
    const key = String(taskId || view.key || '');
    if (!key) {
      return false;
    }
    if (
      view.userInputs.some(
        (input) =>
          !input.isSteer
          && (input.taskId === key || (!input.taskId && key === view.key)),
      )
    ) {
      return true;
    }
    const peerLines = view.root.querySelectorAll?.('.peer-input-line') || [];
    // Real browsers return a NodeList (no .some method).
    return Array.from(peerLines).some(
      (el) => el.dataset?.taskId === key || (!el.dataset?.taskId && key === view.key),
    );
  }

  promptOwnedByCard(view, turn) {
    // A DispatchCard renders the goal of the task it was created for. A folded
    // decision sub-task shares that TurnView but has its own prompt line, so a
    // card on the view must not count as "this turn's prompt is on screen".
    if (!view?.dispatchCard || !this.isStructuredDispatch(turn)) {
      return false;
    }
    const cardTaskId = String(view.dispatchCard.state?.taskId || '');
    return Boolean(cardTaskId) && cardTaskId === String(turn?.task_id || '');
  }

  hasMissingSnapshotPrompt(turn) {
    // Same yardstick as prompt hydration: dispatch rows render their prompt on
    // their own DispatchCard and peer rows on `.peer-input-line`, so neither
    // counts as a missing user input (otherwise a multi-agent thread would
    // force a full backfill on every background refresh).
    const v = this.turns.get(turn?.task_id || '');
    if (!v) {
      return true;
    }
    if (!turn.prompt || this.hasRenderedTaskPrompt(v, turn.task_id)) {
      return false;
    }
    return !this.promptOwnedByCard(v, turn);
  }

  snapshotEventsUnapplied(events) {
    // The metadata-only fast path applies no events: it may only be taken when
    // every snapshot event's effect is already on screen.
    for (const ev of events || []) {
      const view = this.turns.get(String(ev?.task_id || ''));
      if (!view) {
        return true;
      }
      const kind = String(ev?.kind || '');
      if (
        kind === 'need_decision'
        && !view.terminal
        && !view.approval
        && !this.hasLocalDecision(view, view.key)
      ) {
        return true;
      }
      if ((kind === 'final' || kind === 'error') && !view.terminal) {
        return true;
      }
      if (kind === 'state_sync') {
        const st = String(ev?.payload?.state || '');
        if (TERMINAL_SYNC_STATES.has(st) && !view.terminal) {
          return true;
        }
        if (st === 'blocked' && !view.isBlocked && !view.terminal) {
          return true;
        }
      }
    }
    return false;
  }

  hasHydratedPrompt(view) {
    return Boolean(
      view.userInputs.some((input) => !input.isSteer)
      || view.root.querySelector?.('.peer-input-line'),
    );
  }

  hydrateTurnAttachments(view, attachments) {
    if (!view || !Array.isArray(attachments)) {
      return 0;
    }
    let added = 0;
    for (const att of attachments) {
      if (att?.url && view.attach(att)) {
        added += 1;
      }
    }
    return added;
  }

  loadHistoryTurn(turn) {
    if (turn.queue_state === 'queue_deleted' || turn.queue_state === 'queue_steered') {
      if (turn.task_id) {
        this.retiredQueueTasks.add(turn.task_id);
      }
      const cancelled = this.turns.get(turn.task_id);
      if (cancelled) {
        this.removeGhostTurn(cancelled);
      }
      return null;
    }
    const existing = this.turns.get(turn.task_id);
    const prompt = String(turn.prompt || '');
    const wasShell = Boolean(
      existing
      && !this.hasHydratedPrompt(existing)
      && !existing.dispatchCard,
    );
    if (
      this.historicalOnly
      && existing
      && !existing.isHistorical
      && this._preHistoryKeys?.has(turn.task_id)
    ) {
      if (Number(turn.first_seq) > 0) {
        existing.firstSeq = Math.min(existing.firstSeq, Number(turn.first_seq));
      }
      // Do NOT pre-advance existing.lastSeq to turn.last_seq here: snapshot
      // events are replayed next and must advance the watermark step by step.
      this.ensureTurn(turn.task_id, turn.specialist, turn.session_id, turn);
      existing.setSourceMeta(turn);
      this.hydrateTurnPrompt(existing, turn);
      this.hydrateTurnAttachments(existing, turn.attachments);
      // Only a provisional shell (never hydrated with a prompt or dispatch
      // card) adopts the snapshot's lifecycle; an already-hydrated live turn
      // must not be regressed by an overlapping historical page.
      if (!wasShell) {
        return existing;
      }
      existing.isHistorical = !(
        this.backfillOpen
        && ACTIVE_STATUSES.has(turn.status)
        && !this.isStaleSnapshotTurn(turn)
      );
      existing.isTopLevel = turn.kind === 'ingress' && !turn.parent_task_id;
      existing.promptTruncated = Boolean(turn.prompt_truncated);
      if (turn.started_at && !existing.runStartedAt) {
        existing.runStartedAt = turn.started_at;
      }
      if (!existing.terminal) {
        if (turn.status === 'blocked') {
          existing.isBlocked = true;
        }
        if (TERMINAL.has(turn.status)) {
          existing.settledAt =
            turn.completed_at || turn.updated_at || existing.settledAt || '';
        }
        const snapSeq = Number(turn.last_seq) || 0;
        if (
          turn.status === 'need_decision'
          && !this.hasLocalDecision(existing, turn.task_id)
          && !this.activeTasks.has(turn.task_id)
          && !(this.historicalOnly && snapSeq > 0 && (existing.lastSeq || 0) > snapSeq)
        ) {
          this.advancePhase(turn.task_id, 'approval', {
            specialist: turn.specialist,
          });
          this.waitingTasks.add(turn.task_id);
        }
      }
      if (
        existing.isTopLevel
        && turn.status
        && !ACTIVE_STATUSES.has(turn.status)
      ) {
        existing.markSettled();
      }
      return existing;
    }
    if (DECISION_PROMPT_RE.test(prompt)) {
      const parentId = String(turn.parent_task_id || turn.origin_task_id || '');
      const parentView = parentId ? this.turns.get(parentId) : null;
      // Explicit parent_task_id outside the loaded window means the approval
      // parent is simply not rendered here; never fold into an unrelated
      // concurrent turn from the same session.
      const prior = parentId
        ? (parentView && parentView.key !== turn.task_id ? parentView : null)
        : this.findPriorSessionTurn(turn.session_id, turn.task_id);
      if (prior) {
        // Consume resume/decide latches and map active/waiting keys just like
        // linkResumedTurn, so the folded child's new approval is not swallowed
        // by the parent's local-decision latch.
        this.linkResumedTurn(
          turn.task_id,
          prior,
          turn.specialist || prior.spec,
          turn.session_id,
        );
        // loadTurns iterates parent rows before their resumed child, so the
        // parent may already have been classified historical/terminal from its
        // own done row; adopt the active child's lifecycle for the folded view.
        if (this.historicalOnly) {
          prior.isHistorical = !(
            this.backfillOpen
            && ACTIVE_STATUSES.has(turn.status)
            && !this.isStaleSnapshotTurn(turn)
          );
        }
        if (!TERMINAL.has(turn.status) && prior.terminal) {
          prior.terminal = false;
          prior.finalized = false;
        }
        prior.promptRendered = false;
        prior.promptTaskKeys?.clear?.();
        prior._provMemoKey = '';
        prior.setSourceMeta(turn);
        if (!prior.createdAt) {
          prior.createdAt = turn.created_at || '';
        }
        // Hydrate the decision input line even when /history omits task_started
        // (e.g. compact window); taskId-based dedup prevents later duplicates.
        this.hydrateTurnPrompt(prior, turn);
        return prior;
      }
    }
    const view = this.ensureTurn(
      turn.task_id,
      turn.specialist,
      turn.session_id,
      turn,
    );
    view.setSourceMeta(turn);
    if (prompt) {
      view.promptText = prompt;
    }
    view.createdAt = turn.created_at || '';
    if (Number(turn.first_seq) > 0) {
      view.firstSeq = Math.min(view.firstSeq, Number(turn.first_seq));
    }
    if (Number(turn.last_seq) > 0) {
      view.lastSeq = Math.max(view.lastSeq || 0, Number(turn.last_seq));
    }
    if (this.historicalOnly) {
      view.isHistorical = !(
        this.backfillOpen
        && ACTIVE_STATUSES.has(turn.status)
        && !this.isStaleSnapshotTurn(turn)
      );
      if (!view.isHistorical) {
        view.isBlocked = false;
        view.runStartedAt = turn.started_at || view.runStartedAt || '';
      }
    } else {
      view.isBlocked = turn.status === 'blocked';
      if (TERMINAL.has(turn.status)) {
        view.settledAt = turn.completed_at || turn.updated_at || view.settledAt || '';
      }
      view.runStartedAt = turn.started_at || view.runStartedAt || '';
      threadStore.latchRun(this.eventThreadKey(), turn.task_id, {
        status: turn.status,
        seq: Number(turn.last_seq) || 0,
        settledAt: turn.completed_at || turn.updated_at || '',
        startedAt: turn.started_at || '',
        specialist: turn.specialist || '',
      });
    }
    view.isTopLevel = turn.kind === 'ingress' && !turn.parent_task_id;
    view.promptTruncated = Boolean(turn.prompt_truncated);
    this.hydrateTurnPrompt(view, turn);
    this.hydrateTurnAttachments(view, turn.attachments);
    if (view.isTopLevel && turn.status && !ACTIVE_STATUSES.has(turn.status)) {
      view.markSettled();
    }
    return view;
  }

  renderPromptInput(view, meta) {
    const prompt = meta.prompt;
    if (!prompt) {
      return;
    }
    const taskId = meta.task_id || view.key || '';
    const source = resolveTurnSource(meta);
    const memoKey = [prompt, source.sender, source.kind, meta.origin_call_id || ''].join('\u0000');
    if (view._provMemoKey === memoKey) {
      return;
    }
    const prov = classifyFeedProvenance({
      text: prompt,
      kind: meta.kind || source.kind,
      role: meta.role || source.role,
      sender: source.sender || meta.sender,
      senderSpecialist: source.senderSpecialist || meta.sender_specialist,
      originCallId: meta.origin_call_id,
      isAgent:
        view.isAgent ||
        source.sender === 'agent' ||
        source.sender === 'consult' ||
        source.sender === 'handoff',
      specialist: view.spec,
    });
    if (prov.lane === FEED_LANE.RECEIPT) {
      view.promptText = prov.summary;
      if (view.addPeerReceipt(prov, { source, taskId })) {
        view._provMemoKey = memoKey;
      }
      return;
    }
    const displayText = prov.cleanText || String(prompt);
    view.promptText = displayText;
    if (prov.lane === FEED_LANE.PEER) {
      const origin = this.originForKind(meta.kind, meta) || `来自 ${prov.senderSpecialist || 'main'}`;
      if (view.addPeerLine(displayText, { origin, source, taskId })) {
        view._provMemoKey = memoKey;
      }
      return;
    }
    if (view.addUserLine(displayText, {
      origin: this.originForKind(meta.kind, meta),
      source,
      taskId,
    })) {
      view._provMemoKey = memoKey;
    }
  }

  originForKind(_kind, meta = {}) {
    const { kind, sender, senderSpecialist } = resolveTurnSource(meta);
    const by = senderSpecialist || 'main';
    if (sender === 'consult') {
      return `来自 ${by} · 盲审`;
    }
    if (sender === 'handoff') {
      return `转交自 ${by}`;
    }
    if (sender === 'peer_reply') {
      return `来自 ${by} · 异步回包`;
    }
    if (kind === 'dispatch' || sender === 'agent') {
      return `来自 ${by}`;
    }
    if (sender === 'wish') {
      return `来自 ${by} · 许愿`;
    }
    return '';
  }

  onTaskStarted(ev) {
    if (this.retiredQueueTasks.has(ev.task_id)) {
      return;
    }
    const p = ev.payload || {};
    const view = this.ensureEventTurn(ev);
    view.setSourceMeta(p);
    if (p.prompt) {
      view.promptText = String(p.prompt);
    }
    if (this.historicalOnly) {
      this.hydrateTurnPrompt(view, { ...p, task_id: ev.task_id });
      return;
    }
    const reopenRun = (
      !this.replaying
      && p.status === 'running'
      && (view.terminal || view.isBlocked)
      && threadStore.shouldReopenTerminal(this.eventThreadKey(ev), ev, {
        terminal: Boolean(view.terminal),
        isBlocked: Boolean(view.isBlocked),
        settledAt: view.settledAt,
        runStartedAt: view.runStartedAt,
      })
    );
    if (reopenRun) {
      this.reopenTurnForRun(ev.task_id);
    }
    if (p.status === 'running' && (!view.terminal || reopenRun)) {
      if (p.started_at) {
        view.runStartedAt = p.started_at;
      }
      this.markActive(ev.task_id, ev.specialist);
    }
    if (p.kind) {
      view.isTopLevel = p.kind === 'ingress' && !p.parent_task_id;
    }
    view.promptTruncated = Boolean(p.prompt_truncated);
    view.setCreatedAt(p.created_at || ev.created_at);
    this.hydrateTurnPrompt(
      view,
      {
        ...p,
        task_id: ev.task_id,
        created_at: p.created_at || ev.created_at,
        updated_at: ev.created_at,
      },
      { refreshDispatch: true },
    );
    if (p.status === 'queued' || p.status === 'running') {
      this.advancePhase(ev.task_id, p.status, {
        specialist: ev.specialist,
        queuePosition: Number(p.queue_position) || 0,
      });
    }
  }

  loadTurns(turns) {
    for (const turn of turns || []) {
      const view = this.loadHistoryTurn(turn);
      if (this.historicalOnly && view?.isHistorical) {
        view.markSettled();
        continue;
      }
      // Never re-activate/re-open a turn from a stale snapshot row when live
      // SSE already moved past turn.last_seq (e.g. into approval or terminal).
      const snapSeq = Number(turn.last_seq) || 0;
      if (
        !view
        || view.terminal
        || (this.historicalOnly && snapSeq > 0 && (view.lastSeq || 0) > snapSeq)
        || (
          turn.status === 'need_decision'
          && (this.hasLocalDecision(view, turn.task_id) || this.activeTasks.has(turn.task_id))
        )
        || (this.historicalOnly && this.isStaleSnapshotTurn(turn))
      ) {
        continue;
      }
      if (turn.status === 'need_decision') {
        this.advancePhase(turn.task_id, 'approval', {
          specialist: turn.specialist,
        });
        this.waitingTasks.add(turn.task_id);
      } else if (ACTIVE_STATUSES.has(turn.status)) {
        const phase = turn.status === 'queued' ? 'queued' : 'running';
        this.advancePhase(turn.task_id, phase, {
          specialist: turn.specialist,
          queuePosition: Number(turn.queue_position) || 0,
        });
        this.markActive(turn.task_id, turn.specialist);
      }
    }
    // In-place daemon retry / resume of the same task_id: an active snapshot row
    // strictly newer than the terminal latch reopens the view even if started_at
    // was kept unchanged by the runner.
    for (const turn of turns || []) {
      const view = turn?.task_id ? this.turns.get(turn.task_id) : null;
      if (!view?.terminal || !ACTIVE_STATUSES.has(turn.status)) {
        continue;
      }
      const tk = this.eventThreadKey();
      const snapSeq = Number(turn.last_seq) || 0;
      const latchSeq =
        Number(threadStore.runLatch(tk, turn.task_id)?.seq)
        || (Number(view.lastSeq) || 0);
      const settledMs = Date.parse(view.settledAt || '');
      const updatedMs = Date.parse(turn.updated_at || turn.created_at || '');
      if (
        Number.isFinite(settledMs)
        && Number.isFinite(updatedMs)
        && updatedMs < settledMs
      ) {
        continue;
      }
      const wire = {
        task_id: turn.task_id,
        specialist: turn.specialist || view.spec,
        seq: snapSeq,
        created_at: turn.updated_at || turn.started_at || '',
        payload: { state: turn.status, status: turn.status, started_at: turn.started_at || '' },
      };
      if (
        (snapSeq > 0 && snapSeq > latchSeq)
        || threadStore.shouldReopenTerminal(tk, wire, {
          terminal: true,
          isBlocked: Boolean(view.isBlocked),
          settledAt: view.settledAt,
          runStartedAt: view.runStartedAt || '',
        })
      ) {
        this.reopenTurnForRun(turn.task_id);
        this.markActive(turn.task_id, turn.specialist);
      }
    }
    if (!this.replaying) {
      this.applyFilter();
    }
  }

  setConnectionNotice(text) {
    if (!text) {
      this.connNoticeEl?.remove();
      this.connNoticeEl = null;
      return;
    }
    const offTab = Boolean(
      this.viewKey && this.connNoticeEl?.dataset.viewKey
      && this.connNoticeEl.dataset.viewKey !== this.viewKey,
    );
    if (this.connNoticeEl && this.connNoticeEl.parentNode && !offTab) {
      this.connNoticeEl.textContent = text;
      return;
    }
    if (!this.inner) {
      return;
    }
    const el = this.doc.createElement('div');
    el.className = 'sys-line conn-notice';
    el.dataset.viewKey = this.viewKey || '';
    el.textContent = text;
    this.inner.appendChild(el);
    this.connNoticeEl = el;
  }

  appendSystem(text, sessionId, specialist = '', seq = 0) {
    const evSeq = Number(seq) || 0;
    if (evSeq > 0) {
      // Event-backed system lines (state_sync) can arrive once via /history
      // revalidation and again via SSE replay (including thread-level events
      // with task_id === ''). Dedupe by event seq; seq=0 keeps ad-hoc UI notes.
      this._sysSeqs ??= new Set();
      if (this._sysSeqs.has(evSeq)) {
        return;
      }
      this._sysSeqs.add(evSeq);
      if (this._sysSeqs.size > 4096) {
        const it = this._sysSeqs.values();
        for (let i = 0; i < 2048; i += 1) {
          this._sysSeqs.delete(it.next().value);
        }
      }
    }
    const el = this.doc.createElement('div');
    el._seq = evSeq;
    el.className = 'sys-line';
    el.dataset.sessionId = sessionId || '';
    el.dataset.specialist =
      specialist || this.sessionOwner(sessionId) || '';
    const visible = this.isSysLineVisible(el);
    setHidden(el, !visible);
    el.textContent = text;
    this.sysLines.push(el);
    this.inner.appendChild(el);
    this.filterDirty = true;
    if (!this.replaying) {
      this.frames.schedule(null, { ui: true });
    }
  }

  appendUserMessage(text, taskId, opts) {
    this.cancelCacheCatchUp();
    const isSteer = Boolean(opts?.isSteer);
    const id = taskId || 'pending:' + String(++pendingMsgSeq);
    // A steer lands in a turn that already exists: keep that turn's specialist
    // (never re-badge a running coder turn as main, which would hide it and the
    // steer line on every tab focused elsewhere).
    const spec = opts?.specialist || (
      isSteer
        ? (this.turns.get(id)?.spec || this.hooks.activeAgent?.() || 'main')
        : 'main'
    );
    const view = this.ensureTurn(id, spec, opts?.sessionId);
    const resumesDecision = !isSteer || Boolean(view.approval);
    if (resumesDecision && id !== SYS_TURN && !view.terminal) {
      this.lastTaskId = id;
      this.clearApproval(id);
      this.waitingTasks.delete(id);
      this.markActive(id, view.spec);
    }
    if (Array.isArray(opts?.attachments) && opts.attachments.length) {
      this.hydrateTurnAttachments(view, opts.attachments);
    }
    if (!view.addUserLine(text, { isSteer, source: USER_INPUT_SOURCE })) {
      return;
    }
    // Tag the rendered line with the task it was sent into (a folded child
    // shares its parent's view, so prompt bookkeeping keys off this id).
    const appended = view.userInputs[view.userInputs.length - 1];
    if (appended && !appended.taskId) {
      appended.taskId = id;
    }
    this.placeTurn(view, Number.POSITIVE_INFINITY);
    this.hooks.onUserPrompt(text);
    this.scroller.scrollToBottom();
    this.hooks.onPromptIndex?.();
    this.hooks.onUserSent?.();
  }

  clearApproval(taskId = '') {
    const owner = taskId || this.taskIdForApproval(this.approvalId);
    if (owner) {
      const view = this.turns.get(owner);
      if (view) {
        view.approval = null;
      }
      this.decisionState = stepDecision(this.decisionState, {
        type: 'clear_task',
        taskId: owner,
      });
    }
    this.applyFilter();
  }

  applyEvent(ev, preSeqs = null, preHistorical = null) {
    if (!this.replaying && Number(ev?.seq) > 0) {
      if (!this._liveTail) this._liveTail = [];
      this._liveTail.push(ev);
      if (this._liveTail.length > 800) {
        const dropped = this._liveTail.splice(0, this._liveTail.length - 800);
        // Anything at or below the last dropped seq can no longer be
        // reconstructed from the bounded tail window.
        const droppedSeq = Number(dropped[dropped.length - 1]?.seq) || 0;
        this._liveTailFloor = Math.max(this._liveTailFloor || 0, droppedSeq);
      }
    }
    const ctx = ev.payload?.context;
    if (ctx && !this.replaying && this.hooks.onContext) {
      const isSync = ev.kind === 'state_sync';
      const sid = isSync ? ctx.session_id || ev.session_id : ev.session_id;
      this.hooks.onContext(sid, ctx, { notify: !isSync });
    }
    const id = ev.task_id || '';
    if (id && this.retiredQueueTasks.has(id) && !this.turns.has(id)) {
      return;
    }
    const key = id || SYS_TURN;
    const existing = this.turns.get(key);
    const tk = this.eventThreadKey(ev);
    if (!this.replaying) {
      const syncState = ev.payload?.state || '';
      const runEvent = ev.kind === 'task_started'
        || ev.kind === 'step'
        || ev.kind === 'text_delta'
        || (ev.kind === 'state_sync' && (syncState === 'running' || syncState === 'queued'));
      if (runEvent && threadStore.isStaleRunEvent(tk, ev)) {
        return;
      }
      // Live SSE may lag behind loadEarlier pagination (which advances the
      // view watermark without bumping session.lastSeq); never re-apply an
      // event at or behind this view's already-rendered cursor.
      const liveSeq = Number(ev.seq) || 0;
      if (
        liveSeq > 0
        && existing
        && ev.kind !== 'task_started'
        && (
          liveSeq < (existing.lastSeq || 0)
          || liveSeq <= (existing.historyAppliedSeq || 0)
          || (
            ev.kind === 'text_delta'
            && !ev.payload?.first_seq
            && liveSeq <= (existing.appliedDeltaSeq || 0)
          )
        )
      ) {
        return;
      }
      if (isResumePayload(ev.payload) && id) {
        const latch = threadStore.runLatch(tk, id);
        const seq = Number(ev.seq) || 0;
        if (!latch?.seq || !seq || seq >= latch.seq) {
          threadStore.clearRunLatch(tk, id);
        }
      }
      const term = terminalEventStatus(ev);
      if (term) {
        threadStore.latchRun(tk, id, {
          status: term,
          seq: ev.seq,
          settledAt: ev.created_at || '',
          startedAt: ev.payload?.started_at || existing?.runStartedAt || '',
          specialist: ev.specialist || ev.payload?.specialist || '',
        });
      }
    }
    // Unified replay invariant (replaces per-kind allowlists): a view that
    // existed before replay started only applies events strictly newer than its
    // pre-replay watermark (so missed deltas/steps/steers/lifecycle events all
    // backfill, and already-applied events never duplicate). task_started is
    // always allowed for idempotent shell prompt hydration.
    if (this.replaying && preSeqs && existing && preSeqs.has(existing)) {
      const evSeq = Number(ev.seq) || 0;
      const preSeq = preSeqs.get(existing) || 0;
      // Approval suppressed by an earlier historical-mode replay (the view was
      // historical when this replay started) must still materialize once the
      // view is open and undecided. Views that were already live never had
      // their approval suppressed, so a missing approval there means it was
      // already decided/steered past.
      const unshownApproval =
        ev.kind === 'need_decision'
        && Boolean(preHistorical?.has(existing))
        && !existing.terminal
        && !existing.isHistorical
        && !existing.approval
        && !this.activeTasks.has(key)
        && existing.lastSeq !== Number.POSITIVE_INFINITY
        && !this.hasLocalDecision(existing, key);
      if (
        evSeq > 0
        && evSeq <= preSeq
        && ev.kind !== 'task_started'
        && !unshownApproval
      ) {
        this.placeTurn(existing, ev.seq);
        return;
      }
      if (existing.terminal) {
        const syncState = ev.payload?.state || '';
        const latchSeq =
          Number(threadStore.runLatch(tk, id)?.seq)
          || preSeq
          || (Number(existing.lastSeq) || 0);
        const settledMs = Date.parse(existing.settledAt || '');
        const evMs = Date.parse(ev.created_at || '');
        const explicitRestart =
          evSeq > latchSeq
          && !(
            Number.isFinite(settledMs)
            && Number.isFinite(evMs)
            && evMs < settledMs
          )
          && (
            ev.kind === 'task_started'
            || (ev.kind === 'state_sync' && syncState === 'running')
          );
        if (explicitRestart) {
          this.reopenTurnForRun(id);
        } else if (!isTerminalReplayEventAllowed(ev)) {
          this.placeTurn(existing, ev.seq);
          return;
        }
      }
      // Older prepend pages (loadEarlier) hydrate shells but never overwrite
      // an already-live view's body/lifecycle from an overlapping stale window.
      if (
        this.historicalOnly
        && !this.backfillOpen
        && !existing.isHistorical
        && ev.kind !== 'task_started'
      ) {
        this.placeTurn(existing, ev.seq);
        return;
      }
    }
    if (existing) {
      this.placeTurn(existing, ev.seq);
    }
    const evSeq = Number(ev.seq) || 0;
    if (ev.kind === 'text_delta' && !this.replaying && existing) {
      const histSeq = existing.historyAppliedSeq || 0;
      const hasFirst = ev.payload?.first_seq !== undefined;
      const firstSeq = Number(hasFirst ? ev.payload.first_seq : evSeq) || 0;
      if (histSeq > 0 && firstSeq > 0 && evSeq <= histSeq) {
        // Wholly covered by a /history snapshot (e.g. backfillOpen during
        // revalidation); SSE replay must not append these deltas twice.
        return;
      }
      const appliedSeq = Math.max(histSeq, existing.appliedDeltaSeq || 0);
      if (
        appliedSeq > 0
        && firstSeq > 0
        && firstSeq <= appliedSeq
        && (hasFirst || evSeq <= histSeq)
      ) {
        // Merged SSE replay frame (seq = last merged seq, first_seq = first
        // merged seq) straddles already-applied deltas: strip that prefix.
        const step = Number(ev.payload?.step) || 0;
        const dKey =
          typeof existing.deltaAttemptKey === 'function'
            ? existing.deltaAttemptKey(step, ev.payload?.attempt, ev.task_id)
            : `${ev.task_id}:${Number(ev.payload?.attempt) || existing.steps?.attemptByStep?.get(step) || 1}:${step}`;
        const prefix = existing.appliedDeltaByStep?.get(dKey) || '';
        const raw = String(ev.payload?.delta || '');
        if (prefix && raw && prefix.endsWith(raw) && evSeq <= (existing.lastSeq || 0)) {
          // Merged SSE frame whose text is already the tail of what is rendered.
          return;
        }
        if (firstSeq > 0 && firstSeq <= (existing.lastSeq || 0)) {
          // Partially overlapping merged SSE frame: only compare against this
          // (task, attempt, step) stream's rendered text (prefix) and this
          // step's own segment. Never guess overlap from the whole-turn
          // _rawText (repeated text across steps would be swallowed).
          const stepNo = Number(ev.payload?.step) || 0;
          const currentStepText =
            stepNo > 0 && stepNo === existing._lastStep
              ? (
                (existing._rawText || '').includes('\n\n')
                  ? existing._rawText.slice(existing._rawText.lastIndexOf('\n\n') + 2)
                  : (existing._rawText || '')
              )
              : '';
          const renderedCandidates = [prefix, currentStepText].filter(Boolean);
          let overlap = 0;
          for (const rendered of renderedCandidates) {
            const maxK = Math.min(rendered.length, raw.length);
            for (let k = maxK; k >= 1; k -= 1) {
              const head = raw.slice(0, k);
              // Either the frame continues the rendered tail ('Hello world' +
              // ' world!') or re-sends the start of the rendered text ('好的，
              // 我来看看' + '好的，我来处理').
              if (rendered.endsWith(head) || rendered.startsWith(head)) {
                overlap = Math.max(overlap, k);
                break;
              }
            }
          }
          // first_seq <= appliedSeq proves this frame continues the same
          // compacted run, so any >=1 char overlap is a real prefix match
          // (short CJK tokens like '好的' are 2 chars, not 4 bytes/letters).
          const segAppliedSeq = Number(existing.appliedDeltaSeqByStep?.get(dKey)) || 0;
          const continuation = Boolean(
            hasFirst && segAppliedSeq > 0 && firstSeq <= segAppliedSeq,
          );
          if (
            overlap > 0
            && (overlap === raw.length || overlap >= 4 || continuation)
          ) {
            const rest = raw.slice(overlap);
            existing.historyAppliedSeq = Math.max(histSeq, evSeq);
            if (!rest) {
              return;
            }
            ev = { ...ev, payload: { ...ev.payload, delta: rest } };
          }
        }
        if (prefix && raw.startsWith(prefix)) {
          const rest = raw.slice(prefix.length);
          existing.historyAppliedSeq = Math.max(histSeq, evSeq);
          if (!rest) {
            return;
          }
          ev = { ...ev, payload: { ...ev.payload, delta: rest } };
        }
      }
    }
    const liveBoard = this.board;
    if (this.historicalOnly) {
      this.board = null;
    }
    try {
      this.handlers[ev.kind]?.(ev);
    } finally {
      this.board = liveBoard;
    }
    const view = this.turns.get(key);
    if (view) {
      if (this.replaying && evSeq > 0) {
        view.historyAppliedSeq = Math.max(view.historyAppliedSeq || 0, evSeq);
      }
      this.placeTurn(view, ev.seq);
    }
    const activeAgent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    const projected = Boolean(view?.syncDispatchProjection?.(activeAgent));
    const syncState = ev.kind === 'state_sync' ? ev.payload?.state : '';
    const settleNow =
      ev.kind === 'task_started' ||
      ev.kind === 'final' ||
      ev.kind === 'error' ||
      ev.kind === 'need_decision' ||
      ev.kind === 'agent_report' ||
      TERMINAL_SYNC_STATES.has(syncState) ||
      APPROVAL_CLEAR_STATES.has(syncState) ||
      syncState === 'queue_updated' ||
      syncState === 'archived';
    if (!this.replaying && ev.kind !== 'text_delta') {
      this.frames.schedule(null, { follow: !projected, ui: true });
      if (settleNow) {
        this.applyFilter();
        this.frames.flushNow({ follow: !projected });
      }
    }
  }

  visibleTaskIds(pool) {
    const agent = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    return [...new Set(pool)].filter((id) => {
      const view = this.turns.get(id);
      if (!view) {
        return false;
      }
      if (agent) {
        if ((view.spec || 'main') === agent) {
          return true;
        }
        return !(view.dispatchCard || view.isTopLevel === false);
      }
      return this.isSessionVisible(view.sessionId);
    });
  }

  syncRegenGate() {
    let reason = '';
    if (this.replaying) {
      reason = '正在加载历史记录，请稍候';
    } else if (this.activeTasks.size > 0) {
      reason = '当前会话有任务正在运行，结束后可重新生成';
    } else if (this.waitingTasks.size > 0 || this.approvalId) {
      reason = '有待拍板的审批，处理后可重新生成';
    }
    const sig = reason + '|' + this.turns.size;
    if (sig === this._regenGateSig) {
      return;
    }
    this._regenGateSig = sig;
    for (const view of new Set(this.turns.values())) {
      view.setRegenBlocked(reason);
    }
  }

  cardRunningTasks() {
    const out = new Map();
    for (const id of this.activeTasks) {
      const prog = this.taskProgress.get(id);
      if (!prog?.phase || prog.phase === 'terminal' || prog.phase === 'approval') {
        continue;
      }
      const view = this.turns.get(id);
      out.set(id, {
        taskId: id,
        specialist: view?.spec || prog.specialist || 'main',
        parentTaskId: '',
        status: prog.phase === 'queued' ? 'queued' : 'running',
      });
    }
    for (const [id, item] of this.board?.items || []) {
      if (item?.status === 'running' || item?.status === 'queued') {
        out.set(id, {
          taskId: id,
          specialist: item.specialist || 'main',
          parentTaskId: item.parent_task_id || '',
          status: item.status,
        });
      }
    }
    return [...out.values()];
  }

  syncRunning({ force = false } = {}) {
    this.syncContentVisibility();
    this.syncRegenGate();
    if (this.replaying) {
      return;
    }
    const focused = this.hooks.activeAgent ? this.hooks.activeAgent() : '';
    const visibleRunning = this.visibleTaskIds(this.activeTasks);
    const waiting = this.visibleTaskIds(this.waitingTasks).filter(
      (id) => !this.activeTasks.has(id),
    );
    const executing = visibleRunning.filter(
      (id) => this.taskProgress.get(id)?.phase !== 'queued',
    );
    const focusedWaiting = focused && visibleRunning.find(
      (id) =>
        (this.turns.get(id)?.spec || 'main') === focused &&
        WAITING_PHASES.has(this.taskProgress.get(id)?.phase),
    );
    const running = focusedWaiting
      ? [focusedWaiting, ...executing.filter((id) => id !== focusedWaiting)]
      : executing.length
        ? executing
        : visibleRunning;
    const ids = running.length ? running : waiting;
    if (!ids.length) {
      this.stopStopwatch();
      if (!force && this.activeSig === 'idle') {
        return;
      }
      this.activeSig = 'idle';
      this.activeSpec = '';
      this.hooks.onRunning(false, '', {
        agentStatus: this.agentStatusMap(),
        targetSpecialist: focused || 'main',
        targetStatus: 'idle',
      });
      return;
    }
    const idsKey = running.length
      ? 'R:' + running.join(',')
      : 'W:' + waiting.join(',');
    const specs = ids.map((id) => this.turns.get(id)?.spec || 'main');
    const preferred =
      (focused && specs.includes(focused) ? focused : '') ||
      specs.find((s) => s && s !== 'main') ||
      specs.find(Boolean) ||
      'main';
    const sticky =
      this.activeSpec && specs.includes(this.activeSpec)
        ? this.activeSpec
        : '';
    const spec = focusedWaiting ? focused : sticky || preferred;
    const primaryId =
      ids.find((id) => this.turns.get(id)?.spec === spec) || ids[0];
    const waitingId = running.find(
      (id) =>
        (this.turns.get(id)?.spec || 'main') === spec &&
        WAITING_PHASES.has(this.taskProgress.get(id)?.phase),
    );
    const stageId = waitingId || primaryId;
    const view = this.turns.get(stageId);
    const prog = this.taskProgress.get(stageId);
    const phase = running.length ? prog?.phase || 'running' : 'approval';
    const isQueued = phase === 'queued';
    const pos = isQueued
      ? Number(prog?.queuePosition)
        || Number(view?.dispatchCard?.state?.queuePosition)
        || 0
      : 0;
    const now = this.clock();
    const elapsed =
      this.connStatus === 'live' && WAITING_PHASES.has(phase) && prog?.waitSince
        ? String(Math.floor(Math.max(0, now - prog.waitSince) / 1000))
        : '';
    let stateText = '运行中';
    if (!running.length || waiting.includes(primaryId)) {
      stateText = '等待拍板';
    } else if (this.connStatus !== 'live') {
      stateText = '连接中断，待同步…';
    } else if (phase === 'queued') {
      stateText = pos > 1
        ? `全局排队 #${pos} ${elapsed}s…`
        : `排队中 ${elapsed}s…`;
    } else if (phase === 'ttft') {
      const retry = (prog?.attempts || 0) > 1
        ? `（第 ${prog.attempts} 次重试）`
        : '';
      stateText = `等待首字${retry} ${elapsed}s…`;
    } else if (phase === 'tool') {
      stateText = `执行工具 ${prog?.tool || 'tool'} ${elapsed}s…`;
    }
    const extra =
      focused && focused !== spec && ids.length > 1
        ? ` +${ids.length - 1}`
        : '';
    const label = spec + extra + ' · ' + stateText;
    const cardRunning = this.cardRunningTasks();
    const sig = idsKey + '|' + label + '|N:' + cardRunning.length;
    this.syncStopwatch(running);
    if (!force && sig === this.activeSig) {
      return;
    }
    this.activeSpec = spec;
    this.activeSig = sig;
    const agentStatus = this.agentStatusMap();
    this.hooks.onRunning(true, label, {
      runningTasks: cardRunning,
      agentStatus,
      targetSpecialist: focused || spec,
      targetStatus:
        (focused && agentStatus[focused]) ||
        (phase === 'approval' ? 'need_decision' : phase),
    });
  }

  agentStatusMap() {
    const rankMap = new Map();
    const mark = (spec, rank, status) => {
      const s = spec || 'main';
      if ((rankMap.get(s)?.rank || 0) < rank) {
        rankMap.set(s, { rank, status });
      }
    };
    for (const [id, prog] of this.taskProgress) {
      if (!prog || prog.phase === 'terminal') continue;
      const spec = this.turns.get(id)?.spec || prog.specialist || 'main';
      if (prog.phase === 'approval') {
        mark(spec, 3, 'need_decision');
      } else if (prog.phase === 'queued') {
        mark(spec, 1, 'queued');
      } else {
        mark(spec, 2, 'running');
      }
    }
    const out = {};
    for (const [spec, v] of rankMap) {
      out[spec] = v.status;
    }
    return out;
  }

  confirmStopAll() {
    this.taskStopState = stepTaskStop(this.taskStopState, { type: 'confirm_global_stop' });
    const bar = this.doc?.getElementById?.('stopConfirmBar');
    bar?.classList?.add('hidden');
  }

  cancelStopConfirm() {
    this.taskStopState = stepTaskStop(this.taskStopState, { type: 'cancel_confirm' });
    const bar = this.doc?.getElementById?.('stopConfirmBar');
    bar?.classList?.add('hidden');
  }

  progressFor(taskId, specialist) {
    if (!taskId) {
      return null;
    }
    let entry = this.taskProgress.get(taskId);
    if (!entry) {
      const view = this.turns.get(taskId);
      entry = {
        specialist: specialist || view?.spec || 'main',
        phase: 'queued',
        phaseRank: PHASE_RANK.queued,
        queuePosition: 0,
        waitSince: this.clock(),
        attempts: 0,
        tool: '',
        mode: '',
      };
      this.taskProgress.set(taskId, entry);
    } else if (specialist) {
      entry.specialist = specialist;
    }
    return entry;
  }

  advancePhase(taskId, nextPhase, opts = {}) {
    const entry = this.progressFor(taskId, opts.specialist);
    if (!entry) {
      return null;
    }
    if (nextPhase !== 'queued') {
      entry.queuePosition = 0;
    }
    if (entry.phase === 'terminal' && nextPhase !== 'terminal') {
      return null;
    }
    if (
      entry.phase === 'approval'
      && !opts.exitApproval
      && nextPhase !== 'terminal'
    ) {
      return null;
    }
    const prevPhase = entry.phase;
    const phaseChanged = prevPhase !== nextPhase || Boolean(opts.resetClock);
    if (nextPhase === 'queued') {
      if (entry.phaseRank <= PHASE_RANK.queued) {
        if (prevPhase !== 'queued') {
          entry.waitSince = this.clock();
        }
        entry.phase = 'queued';
        entry.phaseRank = PHASE_RANK.queued;
      }
      if (opts.queuePosition) {
        entry.queuePosition = opts.queuePosition;
      }
      if (opts.mode) {
        entry.mode = opts.mode;
      }
      if (!entry.waitSince) {
        entry.waitSince = this.clock();
      }
      return entry;
    }
    if (nextPhase === 'running') {
      if (entry.phaseRank <= PHASE_RANK.running || opts.resume) {
        entry.phase = 'running';
        entry.phaseRank = PHASE_RANK.running;
      }
      return entry;
    }
    entry.phase = nextPhase;
    entry.phaseRank = Math.max(entry.phaseRank, PHASE_RANK[nextPhase] || 0);
    if (opts.attempts) {
      entry.attempts = Math.max(entry.attempts, opts.attempts);
    }
    if (nextPhase === 'tool') {
      entry.tool = opts.tool || entry.tool || 'tool';
    } else if (nextPhase === 'ttft') {
      entry.tool = '';
    }
    if (WAITING_PHASES.has(nextPhase) && (phaseChanged || !entry.waitSince)) {
      entry.waitSince = this.clock();
    }
    const view = this.turns.get(taskId);
    if (WAITING_PHASES.has(nextPhase)) {
      view?.steps?.notePhase(nextPhase, entry.waitSince);
    }
    return prevPhase !== nextPhase ? entry : null;
  }

  syncStopwatch(runningIds) {
    const needsTick =
      this.connStatus === 'live'
      && runningIds.some((id) =>
        FEED_TICK_PHASES.has(this.taskProgress.get(id)?.phase),
      );
    if (!needsTick) {
      this.stopStopwatch();
      return;
    }
    if (!this.stopwatchTimer && !this.replaying) {
      this.stopwatchTimer = setInterval(() => this.tickStopwatch(), STOPWATCH_MS);
      this.stopwatchTimer?.unref?.();
    }
  }

  stopStopwatch() {
    if (this.stopwatchTimer) {
      clearInterval(this.stopwatchTimer);
      this.stopwatchTimer = null;
    }
  }

  tickStopwatch() {
    if (this.replaying || this.connStatus !== 'live') {
      return;
    }
    const running = [...this.activeTasks];
    if (!running.length) {
      this.stopStopwatch();
      return;
    }
    const now = this.clock();
    for (const id of running) {
      const view = this.turns.get(id);
      view?.waitTick?.();
      view?.steps?.tickStopwatch(now);
      view?.dispatchCard?.tickDuration(Date.now());
    }
    this.syncRunning();
  }

  markActive(taskId, specialist) {
    if (taskId) {
      this.activeTasks.add(taskId);
      this.progressFor(taskId, specialist);
    }
    if (this.replaying) {
      return;
    }
    if (!this.activeSig || this.activeSig === 'idle') {
      this.syncRunning();
    } else {
      this.frames.schedule(null, { follow: false, ui: true });
    }
  }

  markInactive(taskId) {
    if (taskId) {
      const view = this.turns.get(taskId);
      if (view?.decidedAt) {
        this.consumeResumeLatch(view);
      }
      this.activeTasks.delete(taskId);
      this.waitingTasks.delete(taskId);
      this.advancePhase(taskId, 'terminal');
    }
    this.activeSig = '';
    this.activeSpec = '';
    this.syncRunning();
  }

  ensureEventTurn(ev) {
    const view = this.ensureTurn(
      ev.task_id,
      ev.specialist,
      ev.session_id,
      ev.payload || null,
    );
    view.setCreatedAt(ev.created_at);
    return view;
  }

  onStep(ev) {
    const view = this.ensureEventTurn(ev);
    this.consumeTaskResumeActivity(ev.task_id);
    const payload = ev.payload || {};
    if (Number.isFinite(payload.ttft_ms)) {
      view.recordTtft(Number(payload.step) || 0, payload.ttft_ms);
    }
    if (view.dispatchCard) {
      const act = summarizeStepActivity(payload);
      view.dispatchCard.setActivity(act, ev.created_at);
      this.board?.upsertFromCard(view.dispatchCard);
      this.board?.setActivity(ev.task_id, act, ev.created_at);
    }
    const prevStepNum = view.steps.lastNum;
    if (view.recordStep(payload, { live: !this.replaying })) {
      if (
        this.historicalOnly
        || (this.replaying && (view.terminal || view.settledAt))
      ) {
        return;
      }
      if (view.dispatchCard && !view.dispatchCard.state.startedAt) {
        view.updateDispatch({
          status: 'running',
          startedAt: ev.created_at || new Date().toISOString(),
        });
      }
      const stepNum = Number(payload.step) || 0;
      if (stepNum >= view.steps.lastNum) {
        const phase = view.steps.phase;
        const resetClock = stepNum > prevStepNum;
        if (phase === 'ttft') {
          this.advancePhase(ev.task_id, 'ttft', {
            specialist: ev.specialist,
            attempts: view.steps.activeAttempts,
            resume: true,
            resetClock,
          });
        } else if (phase === 'tool') {
          this.advancePhase(ev.task_id, 'tool', {
            specialist: ev.specialist,
            tool: view.steps.activeTool,
            resume: true,
            resetClock,
          });
        } else {
          this.advancePhase(ev.task_id, 'running', {
            specialist: ev.specialist,
            resume: this.taskProgress.get(ev.task_id)?.phase === 'tool',
          });
        }
      }
      this.markActive(ev.task_id, ev.specialist);
    }
    if (!this.replaying && Array.isArray(payload.tools) && payload.tools.length) {
      this.hooks.onStepTools?.(payload, {
        specialist: ev.specialist || 'main',
        sessionId: ev.session_id || '',
        taskId: ev.task_id || '',
        seq: Number(ev.seq) || 0,
      });
    }
    if (
      !this.replaying &&
      Array.isArray(payload.tools) &&
      payload.tools.some(
        (t) =>
          t &&
          t.done === true &&
          !t.is_error &&
          (t.name === 'write' || t.name === 'edit' || t.name === 'batch_edit'),
      )
    ) {
      this.hooks.onToolActivity?.();
    }
  }

  onDelta(ev) {
    const view = this.ensureEventTurn(ev);
    if (!view.terminal && progIsNotTerminal(this.taskProgress.get(ev.task_id))) {
      view.isBlocked = false;
    }
    this.consumeTaskResumeActivity(ev.task_id);
    const step = Number(ev.payload?.step) || 0;
    const rawDelta = String(ev.payload?.delta || '');
    let delta = rawDelta;
    if (this.replaying && rawDelta) {
      delta = view.alignReplayDelta(
        rawDelta,
        step,
        ev.payload?.attempt,
        ev.task_id,
        ev.payload?.first_seq,
      );
      if (!delta) {
        return;
      }
    }
    if (Number.isFinite(ev.payload?.ttft_ms)) {
      view.recordTtft(step, ev.payload.ttft_ms, ev.payload?.attempt);
    }
    if (view.ingestDelta(delta, step) !== 'stream') {
      return;
    }
    const deltaSeq = Number(ev.seq) || 0;
    if (deltaSeq > 0 && deltaSeq >= (view.appliedDeltaSeq || 0)) {
      const dKey = view.deltaAttemptKey(step, ev.payload?.attempt, ev.task_id);
      const prior = this.replaying ? '' : (view.appliedDeltaByStep?.get(dKey) || '');
      view.appliedDeltaByStep?.set(dKey, prior + rawDelta);
      view.appliedDeltaSeqByStep?.set(dKey, deltaSeq);
      view.appliedDeltaSeq = deltaSeq;
    }
    view.steps.clearWaiting();
    view.stopWaiting?.();
    if (this.historicalOnly) {
      return;
    }
    const prog = this.taskProgress.get(ev.task_id);
    if (
      view.terminal
      || prog?.phase === 'terminal'
      || prog?.phase === 'approval'
      || this.waitingTasks.has(ev.task_id)
    ) {
      if (this.isTurnVisible(view)) {
        this.frames.schedule(view, { follow: false });
      }
      return;
    }
    this.advancePhase(ev.task_id, 'streaming', {
      specialist: ev.specialist,
      resume: true,
    });
    this.markActive(ev.task_id, ev.specialist);
    if (view.dispatchCard?.state?.status === 'queued') {
      view.dispatchCard.setActivity('正在生成回复…', ev.created_at);
      this.board?.upsertFromCard(view.dispatchCard);
    }
    const projected = view.root.classList.contains('is-dispatch-projection');
    if (this.isTurnVisible(view) && !projected) {
      this.frames.schedule(view);
    }
  }

  settleTurn(view, opts, evCreatedAt = '') {
    if (!view) {
      return;
    }
    this.frames.cancel(view);
    view.settle(opts);
    if (opts?.terminal) {
      view.settledAt = evCreatedAt || view.settledAt || new Date().toISOString();
    }
  }

  onFinal(ev) {
    const view = this.ensureEventTurn(ev);
    if (
      !this.replaying
      && view.finalized
      && view._finalText
      && view._finalText === String(ev.payload?.text || '')
    ) {
      return;
    }
    this.consumeTaskResumeActivity(ev.task_id);
    if (Number.isFinite(ev.payload?.ttft_ms)) {
      view.recordTurnTtft(ev.payload.ttft_ms);
    }
    if (view.dispatchCard) {
      const reason = ev.payload?.alert_reason || '';
      const status = reason === 'blocked'
        ? 'blocked'
        : reason === 'need_decision'
          ? 'need_decision'
          : reason === 'failed'
            ? 'failed'
            : 'done';
      view.updateDispatch({
        status,
        summary: view.dispatchCard.state.summary || ev.payload?.text || '',
        completedAt: ev.created_at || new Date().toISOString(),
        updatedAt: ev.created_at,
      });
      this.board?.upsertFromCard(view.dispatchCard);
    }
    this.settleTurn(view, {
      text: ev.payload?.text || '', terminal: true, finalized: true,
      telemetry: ev.payload?.telemetry || '',
    }, ev.created_at);
    if (this.historicalOnly) {
      this.clearViewApproval(view, ev.task_id);
      this.advancePhase(ev.task_id, 'terminal', { specialist: ev.specialist });
      this.activeTasks.delete(ev.task_id);
      this.waitingTasks.delete(ev.task_id);
      this.activeSig = '';
      return;
    }
    this.clearApproval(ev.task_id);
    if (this.isTurnVisible(view) && !this.replaying) {
      announceStatus(this.doc, (view.spec || 'main') + ' 回复已完成');
    }
    view.isBlocked = ev.payload?.alert_reason === 'blocked';
    this.advancePhase(ev.task_id, 'terminal', {
      specialist: ev.specialist,
    });
    this.markInactive(ev.task_id);
    this.hooks.onTurnSettled?.(ev.task_id || '');
    this.hooks.onSettled();
  }

  onAgentReport(ev) {
    const view = this.ensureEventTurn(ev);
    this.consumeTaskResumeActivity(ev.task_id);
    const text = ev.payload?.text || '';
    const rep = ev.payload?.report_status || 'done';
    if (view.dispatchCard) {
      const status = rep === 'need_decision'
        ? 'need_decision'
        : rep === 'blocked'
          ? 'blocked'
          : rep === 'handoff'
            ? 'handoff'
            : 'done';
      view.updateDispatch({
        status,
        reportStatus: rep,
        summary: text || view.dispatchCard.state.summary,
        updatedAt: ev.created_at,
      });
      this.board?.upsertFromCard(view.dispatchCard);
    }
    this.settleTurn(view, { text, label: 'done' });
    if (this.historicalOnly) {
      view.isTopLevel = false;
      if (rep !== 'need_decision' && rep !== 'blocked') {
        this.advancePhase(ev.task_id, 'terminal', { specialist: ev.specialist });
        this.activeTasks.delete(ev.task_id);
        this.waitingTasks.delete(ev.task_id);
        this.activeSig = '';
      }
      return;
    }
    view.isBlocked = ev.payload?.report_status === 'blocked';
    view.isTopLevel = false;
    this.markInactive(ev.task_id);
  }

  onDecision(ev) {
    const p = ev.payload || {};
    if (Number.isFinite(p.ttft_ms)) {
      this.ensureEventTurn(ev).recordTurnTtft(p.ttft_ms);
    }
    const view = this.ensureEventTurn(ev);
    const id = p.approval_id || ev.task_id || 'default';
    if (this.historicalOnly) {
      if (view.isHistorical) {
        this.settleTurn(view, { text: p.text || '', label: 'waiting' });
        return;
      }
      if (view.terminal || this.hasLocalDecision(view, ev.task_id || view.key)) {
        return;
      }
      if (view.approval?.id === id) {
        // Idempotent replay of the approval already on screen: keep approvalSeq
        // and the approval object stable for ThreadActions.decide.
        return;
      }
    }
    this.approvalSeq += 1;
    view.promptRendered = false;
    view.promptTaskKeys?.clear?.();
    view._provMemoKey = '';
    view.approval = {
      id,
      text: p.text || '需要拍板',
      brief: p.approval_brief || null,
    };
    this.decisionState = stepDecision(this.decisionState, {
      type: 'raise',
      id,
      taskId: ev.task_id || id,
      specialist: ev.specialist || view.spec || 'main',
      text: p.text || '需要拍板',
      brief: p.approval_brief || null,
      seq: ev.seq,
    });
    view.dispatchCard?.update({
      status: 'need_decision',
      updatedAt: ev.created_at,
      queuePosition: 0,
      aheadCount: 0,
    });
    if (view.dispatchCard) this.board?.upsertFromCard(view.dispatchCard);
    this.settleTurn(view, { text: p.text || '', label: 'waiting' });
    this.activeTasks.delete(ev.task_id);
    this.waitingTasks.add(ev.task_id);
    this.advancePhase(ev.task_id, 'approval', { specialist: ev.specialist });
    this.frames.flushNow({ follow: false });
    this.applyFilter();
    this.syncRunning();
  }

  onError(ev) {
    const p = ev.payload || {};
    const view = this.ensureEventTurn(ev);
    if (!this.replaying && view.terminal && view.root.querySelector?.('.err-box')) {
      return;
    }
    this.consumeTaskResumeActivity(ev.task_id);
    view.dispatchCard?.update({ status: 'failed', updatedAt: ev.created_at });
    if (view.dispatchCard) this.board?.upsertFromCard(view.dispatchCard);
    this.settleTurn(view, { label: 'failed', terminal: true });
    view.appendError(p.text || p.error || 'unknown error', {
      retryable: Boolean(p.retryable),
      onRetry: () => this.deps_retry(),
    });
    if (this.historicalOnly) {
      this.clearViewApproval(view, ev.task_id);
      this.advancePhase(ev.task_id, 'terminal', { specialist: ev.specialist });
      this.activeTasks.delete(ev.task_id);
      this.waitingTasks.delete(ev.task_id);
      this.activeSig = '';
      return;
    }
    this.clearApproval(ev.task_id);
    this.markInactive(ev.task_id);
    this.hooks.onTurnSettled?.(ev.task_id || '');
    this.hooks.onSettled();
  }

  deps_retry() {
    if (this.hooks.onRetry) {
      this.hooks.onRetry();
    }
  }

  onAttachment(ev) {
    if (ev.payload?.url) {
      this.ensureEventTurn(ev).attach(ev.payload);
    }
  }

  noteLocalSend(clientRequestId) {
    const req = String(clientRequestId || '').trim();
    if (!req) {
      return;
    }
    this.pendingLocalSends.delete(req);
    this.pendingLocalSends.add(req);
    while (this.pendingLocalSends.size > 16) {
      const oldest = this.pendingLocalSends.values().next().value;
      this.pendingLocalSends.delete(oldest);
    }
  }

  clearLocalSend(clientRequestId) {
    const req = String(clientRequestId || '').trim();
    if (!req) {
      return;
    }
    this.pendingLocalSends.delete(req);
    const shadow = this.steerShadows.get(req);
    if (!shadow) {
      return;
    }
    this.steerShadows.delete(req);
    const view = this.turns.get(shadow.taskId);
    // Undo exactly the -1 this request's early echo wrote; other pending
    // requests for the same text keep their own shadow.
    if (view && (Number(view.steerBalance?.get(shadow.text)) || 0) < 0) {
      view.claimSteerLine(shadow.text, false);
    }
  }

  matchLocalSend(originId) {
    // The server stamps a steer echo with the ingress event id
    // (`web:<thread>:<client_request_id>`).
    for (const source of [this.pendingLocalSends, this.ownSteerReqs]) {
      for (const req of Array.from(source)) {
        if (originId === req || originId.endsWith(':' + req)) {
          return { req, pending: source === this.pendingLocalSends };
        }
      }
    }
    return null;
  }

  consumeLocalSend(req, taskId, text, view = null) {
    if (!req) {
      return;
    }
    this.pendingLocalSends.delete(req);
    this.ownSteerReqs.delete(req);
    this.ownSteerReqs.add(req);
    while (this.ownSteerReqs.size > 16) {
      const oldest = this.ownSteerReqs.values().next().value;
      this.ownSteerReqs.delete(oldest);
    }
    const target = view || this.turns.get(taskId);
    if (
      target
      && (Number(target.steerBalance?.get(text)) || 0) < 0
      && !this.steerShadows.has(req)
    ) {
      // Remember the negative balance this request's echo wrote so a failed
      // POST can undo it instead of swallowing a later local steer.
      this.steerShadows.set(req, { taskId, text });
      while (this.steerShadows.size > 16) {
        const oldest = this.steerShadows.keys().next().value;
        this.steerShadows.delete(oldest);
      }
    }
  }

  onSteerEcho(id, specialist, sessionId, text, meta = {}, opts = {}) {
    const view = this.ensureTurn(id, specialist, sessionId);
    this.consumeTaskResumeActivity(id);
    const added = view.addUserLine(text, {
      isSteer: true,
      isEcho: true,
      skipBalance: this.replaying || Boolean(opts.keepBalance),
      source: resolveSteerSource(meta),
    });
    if (added) {
      this.hooks.onUserPrompt(text);
      if (!this.replaying) {
        this.hooks.onPromptIndex?.();
      }
    }
  }

  applyLifecycleSync(p, id, specialist, evCreatedAt = '', ev = null) {
    const view = this.turns.get(id);
    if (this.historicalOnly) {
      if (!view || view.terminal) {
        return;
      }
      if (p.state === 'decided' || p.state === 'resumed') {
        // Replay only clears the prior approval; do not set local decide latches
        // (decidedAt/awaitingResume), so a newer need_decision later in the same
        // snapshot can still establish the next approval.
        this.clearViewApproval(view, id);
        this.waitingTasks.delete(id);
        return;
      }
      const canSettle =
        view.isHistorical
        || (this.backfillOpen && !this.hasLocalDecision(view, id));
      if (canSettle && (p.state === 'blocked' || TERMINAL_SYNC_STATES.has(p.state))) {
        this.clearViewApproval(view, id);
        this.settleTurn(view, { label: p.state, terminal: true }, evCreatedAt);
        this.activeTasks.delete(id);
        this.waitingTasks.delete(id);
      }
      return;
    }
    // A turn row marked terminal in /history (settledAt) must not be reactivated
    // by replaying an older running/queued state_sync when the terminal event
    // fell outside the /history event window.
    if (
      this.replaying
      && view?.settledAt
      && (p.state === 'running' || p.state === 'queued')
      && !(
        Number(ev?.seq) > (
          Number(threadStore.runLatch(this.eventThreadKey(ev), id)?.seq)
          || (Number(view.lastSeq) || 0)
        )
      )
    ) {
      return;
    }
    if (
      view?.terminal
      && !shouldApplyTaskSync({ terminal: true, state: p.state })
      && (p.state === 'running' || p.state === 'queued')
    ) {
      const wire = ev || {
        task_id: id,
        specialist: specialist || p.specialist || view.spec,
        created_at: evCreatedAt,
        payload: p,
      };
      if (
        p.state === 'running'
        && threadStore.shouldReopenTerminal(this.eventThreadKey(wire), wire, {
          terminal: true,
          isBlocked: Boolean(view.isBlocked),
          settledAt: view.settledAt,
          runStartedAt: view.runStartedAt || '',
        })
      ) {
        this.reopenTurnForRun(id);
      } else {
        return;
      }
    }
    if (view?.dispatchCard) {
      if (p.state === 'queued' || p.state === 'running') {
        const queued = p.state === 'queued';
        view.updateDispatch({
          status: p.state,
          queuePosition: queued ? Number(p.queue_position) || 0 : 0,
          aheadCount: queued ? view.dispatchCard.state.aheadCount : 0,
        });
      } else if (p.state === 'waiting') {
        view.updateDispatch({
          status: 'need_decision',
          queuePosition: 0,
          aheadCount: 0,
        });
      } else if (p.state === 'blocked') {
        view.updateDispatch({
          status: 'blocked',
          queuePosition: 0,
          aheadCount: 0,
        });
      } else if (TERMINAL_SYNC_STATES.has(p.state)) {
        const cur = view.dispatchCard.state.status;
        const next =
          p.state === 'stopped' || p.state === 'interrupted'
            ? p.state
            : TERMINAL.has(cur) && cur !== 'running' && cur !== 'queued'
              ? cur
              : p.state;
        view.updateDispatch({
          status: next,
          queuePosition: 0,
          aheadCount: 0,
        });
      }
      this.board?.upsertFromCard(view.dispatchCard);
    }
    if (isResumedDecision(p) || p.state === 'resumed') {
      if (view?.terminal || view?.isBlocked) {
        const wire = ev || {
          task_id: id,
          specialist: specialist || p.specialist || view.spec,
          created_at: evCreatedAt,
          payload: p,
        };
        if (
          !threadStore.shouldReopenTerminal(
            this.eventThreadKey(wire),
            wire,
            {
              terminal: Boolean(view.terminal),
              isBlocked: Boolean(view.isBlocked),
              settledAt: view.settledAt,
              runStartedAt: view.runStartedAt || '',
            },
          )
        ) {
          return;
        }
        this.reopenTurnForRun(id);
      }
      if (view?.dispatchCard) {
        view.updateDispatch({
          allowResume: true,
          status: 'running',
          reportStatus: '',
          resumedAt: evCreatedAt || undefined,
        });
        this.board?.upsertFromCard(view.dispatchCard);
      }
    }
    if (p.state === 'running') {
      this.markActive(id, specialist);
    }
    if (isResumedDecision(p) || p.state === 'resumed') {
      if (isResumedDecision(p) && view) {
        view.approval = null;
        view.decidedAt = Date.now();
        const key = view.sessionId || specialist || 'main';
        this.awaitingResume.set(key, view);
        this.decisionState = stepDecision(this.decisionState, {
          type: 'clear_task',
          taskId: id,
        });
        this.syncApprovalQueue();
      }
      this.waitingTasks.delete(id);
      this.advancePhase(id, 'running', {
        specialist,
        resume: true,
        exitApproval: true,
      });
      this.markActive(id, specialist);
      return;
    }
    if (p.state === 'queued') {
      this.advancePhase(id, 'queued', {
        specialist: specialist || p.specialist,
        queuePosition: Number(p.queue_position) || 0,
        mode: p.mode || '',
      });
      this.markActive(id, specialist || p.specialist);
      return;
    }
    if (p.state === 'running') {
      this.advancePhase(id, 'running', {
        specialist: specialist || p.specialist,
      });
      this.markActive(id, specialist || p.specialist);
      return;
    }
    if (p.state === 'blocked' || TERMINAL_SYNC_STATES.has(p.state)) {
      if (view) {
        view.approval = null;
        if (p.state === 'blocked') {
          view.isBlocked = true;
        }
      }
      this.decisionState = stepDecision(this.decisionState, {
        type: 'clear_task',
        taskId: id,
      });
      this.syncApprovalQueue();
      this.settleTurn(view, { label: p.state, terminal: true }, evCreatedAt);
      this.markInactive(id);
      this.hooks.onTurnSettled?.(id || '');
      this.hooks.onSettled();
    }
  }

  handleSteerSync(ev, p, id, sessionId) {
    if (p.state !== 'steered' || !p.text) {
      return false;
    }
    const view = this.turns.get(id);
    const originId = String(p.origin_event_id || '');
    const match = originId ? this.matchLocalSend(originId) : null;
    // Frames without an origin id are legacy / replayed and keep the shadow
    // behaviour; with one, only a steer this page posted is ours.
    const own = !originId || Boolean(match);
    const req = match?.pending ? match.req : '';
    // Claim a locally rendered optimistic steer line so replay never
    // duplicates it; only a pending local line may be claimed.
    if (this.replaying && view) {
      const pendingSteer = Number(view.steerBalance?.get(p.text)) || 0;
      if (pendingSteer > 0 && !view.claimSteerLine(p.text, true)) {
        this.consumeLocalSend(req, id, p.text, view);
        return true;
      }
      if (req && pendingSteer <= 0) {
        // Our own echo replayed before the POST response appended the local
        // line: shadow it now so that line is claimed instead of duplicated.
        view.claimSteerLine(p.text, true);
      }
    }
    if (view?.approval) {
      this.clearApproval(id);
      this.waitingTasks.delete(id);
      this.markActive(id, ev.specialist);
    }
    // Another tab / IM / watch steered: render the echo without touching
    // steerBalance, so a later local steer with the same text is not swallowed.
    this.onSteerEcho(id, ev.specialist, sessionId, p.text, p, {
      keepBalance: !this.replaying && !own,
    });
    this.consumeLocalSend(req, id, p.text, view);
    return true;
  }

  renderInterruptedResume(p, id) {
    const view = id ? this.turns.get(id) : null;
    if (!view) {
      return;
    }
    if (p.state === 'resumed') {
      view.resumeRendered = false;
      this.consumeTaskResumeActivity(id);
      return;
    }
    if (p.state !== 'interrupted' || view.resumeRendered) {
      return;
    }
    view.resumeRendered = true;
    view.appendError('进程重启导致执行中断', {
      retryable: true,
      retryLabel: '一键续跑',
      onRetry: () => this.hooks.onResume?.(),
    });
  }

  syncOwnerFor(ev, p) {
    return ev.specialist || p.specialist || '';
  }

  onStateSync(ev) {
    const p = ev.payload || {};
    if (this.replaying && p.state === 'queue_updated') {
      return;
    }
    if (p.state === 'queue_updated' && p.op === 'dispatch_board') {
      if (this.historicalOnly) {
        return;
      }
      const list = Array.isArray(p.dispatch_tasks) ? p.dispatch_tasks : [];
      this.applyDispatchBoardTasks(list);
      this.hooks.onThreadActivity?.(p.thread_activity || null);
      return;
    }
    if (p.state === 'running') {
      const view = this.ensureEventTurn(ev);
      if (this.historicalOnly) {
        return;
      }
      const staleTerminal = view.terminal && !threadStore.shouldReopenTerminal(
        this.eventThreadKey(ev),
        ev,
        {
          terminal: true,
          isBlocked: Boolean(view.isBlocked),
          settledAt: view.settledAt,
          runStartedAt: view.runStartedAt || '',
        },
      );
      if (view.dispatchCard && !staleTerminal) {
        view.updateDispatch({
          status: 'running',
          startedAt: p.started_at || ev.created_at,
          queuePosition: 0,
          aheadCount: 0,
        });
        this.board?.upsertFromCard(view.dispatchCard);
      }
      if (!staleTerminal && p.started_at) {
        view.runStartedAt = p.started_at;
      }
      this.applyLifecycleSync(
        p, ev.task_id || '', ev.specialist, ev.created_at, ev,
      );
      return;
    }
    if (p.state === 'queue_updated') {
      if ((p.op === 'deleted' || p.op === 'steered') && p.task_id) {
        this.retiredQueueTasks.add(p.task_id);
        const view = this.turns.get(p.task_id);
        if (view && !view.body && !view.steps.byNum.size) {
          this.turns.delete(p.task_id);
          view.root.remove();
          view.dispose();
          this.filterDirty = true;
          this.applyFilter();
        }
        this.taskProgress.delete(p.task_id);
        if (
          this.activeTasks.delete(p.task_id)
          || this.waitingTasks.delete(p.task_id)
        ) {
          this.frames.flushNow({ follow: false });
          this.syncRunning({ force: true });
        }
        this.applyFilter();
      }
      this.hooks.onQueueEvent?.(ev);
      return;
    }
    if (
      this.retiredQueueTasks.has(ev.task_id)
      && (!this.turns.has(ev.task_id) || !TERMINAL_SYNC_STATES.has(p.state))
    ) {
      return;
    }
    const id = ev.task_id || '';
    const sessionId = ev.session_id || this.turns.get(id)?.sessionId || '';
    if (this.handleSteerSync(ev, p, id, sessionId)) {
      return;
    }
    const skipBanner =
      (this.replaying && p.transient) ||
      (this._silentSyncReplay && (p.state === 'queued' || p.state === 'running'));
    if (p.state !== 'switched' && !skipBanner) {
      this.appendSystem(
        syncNoteText(p), sessionId, this.syncOwnerFor(ev, p), ev.seq,
      );
    }
    this.renderInterruptedResume(p, id);
    if (p.state === 'archived') {
      this.hooks.onTurnSettled?.(id || '');
    this.hooks.onSettled();
      return;
    }
    if (
      id &&
      (p.state === 'queued' || p.state === 'running') &&
      (!this.turns.get(id)?.terminal || this.turns.get(id)?.isBlocked)
    ) {
      const view = this.ensureTurn(
        id,
        ev.specialist || p.specialist,
        ev.session_id,
      );
      if (
        p.state === 'running' &&
        view.dispatchCard &&
        !view.dispatchCard.state.startedAt
      ) {
        view.updateDispatch({
          startedAt: ev.created_at || new Date().toISOString(),
        });
      }
    }
    this.applyLifecycleSync(p, id, ev.specialist, ev.created_at, ev);
    if (!this.historicalOnly && APPROVAL_CLEAR_STATES.has(p.state)) {
      this.applyFilter();
      this.syncRunning();
    }
  }
}
