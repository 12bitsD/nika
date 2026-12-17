// Background OS notifications, leader election, and title/favicon status.
// Privacy invariant: OS notifications and BroadcastChannel frames never carry
// raw payload.text, prompt, or tool output.

const GLOBAL_LIFECYCLE_KINDS = new Set([
  'task_started',
  'final',
  'need_decision',
  'error',
  'state_sync',
]);

const NOTIFY_LOCK_NAME = 'nika-notify-leader';
const NOTIFY_CHANNEL_NAME = 'nika-notify';
const NOTIFY_LAST_SEQ_KEY = 'nika.notify.last_seq';
const NOTIFY_LAST_TS_KEY = 'nika.notify.last_ts';
const NOTIFY_ENABLED_KEY = 'nika-notify-enabled';
const WARM_TAKEOVER_MS = 15000;
const FOCUS_GRACE_MS = 1000;
const PEER_FOCUS_TTL_MS = 5000;
const PEER_FOCUS_HEARTBEAT_MS = 1000;
const DEFAULT_TITLE = 'Nika — Agent Studio';
const DEFAULT_FAVICON = '/static/icon.svg';
const DONE_AGG_WINDOW_MS = 10 * 60 * 1000;

function hasWaitingForTask(card, tid, aid) {
  if (aid && card.waiting.has(aid)) return true;
  if (tid && card.waiting.has(tid)) return true;
  for (const info of card.waiting.values()) {
    if ((tid && info.taskId === tid) || (aid && info.approvalId === aid)) {
      return true;
    }
  }
  return false;
}

function pushDecisionIntent(intents, card, { seq, tk, tid, aid, spec }) {
  const alreadyWaiting = hasWaitingForTask(card, tid, aid);
  card.running.delete(tid);
  card.errors.delete(tid);
  card.waiting.set(aid, { taskId: tid, approvalId: aid, specialist: spec });
  if (!alreadyWaiting) {
    intents.push({
      seq,
      threadKey: tk,
      taskId: tid,
      kind: 'decision',
      specialist: spec,
      tag: `nika-decision-${tk}-${tid || aid}`,
    });
  }
}

function emptyCard() {
  return { running: new Set(), waiting: new Map(), errors: new Map() };
}

function cloneCard(card) {
  return {
    running: new Set(card.running),
    waiting: new Map(card.waiting),
    errors: new Map(card.errors),
  };
}

function isCardEmpty(card) {
  return (
    card.running.size === 0
    && card.waiting.size === 0
    && card.errors.size === 0
  );
}

function pruneCard(cards, tk, card) {
  if (!card || isCardEmpty(card)) {
    cards.delete(tk);
  } else {
    cards.set(tk, card);
  }
}

export function createNotifyState(initialCursor = 0) {
  return {
    cursor: Math.max(0, Number(initialCursor) || 0),
    cards: new Map(),
  };
}

export function advanceLeaderCursor(sseCursor, storedCursor) {
  return Math.max(
    0,
    Number(sseCursor) || 0,
    Number(storedCursor) || 0,
  );
}

export function shouldDispatchAsLeader({
  lockRole,
  seq,
  cursor,
  storedCursor = 0,
}) {
  const n = Number(seq) || 0;
  return (
    lockRole === 'LEADER'
    && n > (Number(cursor) || 0)
    && n > (Number(storedCursor) || 0)
  );
}

export function applyActivitySnapshot(state, snapshot) {
  const cards = new Map();
  for (const t of snapshot?.tasks || []) {
    const tk = String(t.thread_key || '');
    const tid = String(t.task_id || '');
    if (!tk || !tid) {
      continue;
    }
    const card = cards.get(tk) || emptyCard();
    const status = String(t.status || '');
    if (status === 'need_decision') {
      card.waiting.set(tid, {
        taskId: tid,
        approvalId: tid,
        specialist: String(t.specialist || ''),
      });
    } else if (status === 'running' || status === 'queued') {
      card.running.add(tid);
    }
    pruneCard(cards, tk, card);
  }
  return {
    cursor: Math.max(state.cursor, Number(snapshot?.cursor) || 0),
    cards,
  };
}

export function clearCardSeen(state, threadKey) {
  const existing = state.cards.get(threadKey);
  if (!existing || existing.errors.size === 0) {
    return state;
  }
  const cards = new Map(state.cards);
  const card = cloneCard(existing);
  card.errors.clear();
  pruneCard(cards, threadKey, card);
  return { cursor: state.cursor, cards };
}

export function reduceNotifyEvent(state, ev) {
  const seq = Number(ev?.seq) || 0;
  if (seq <= state.cursor) {
    return { state, intents: [] };
  }
  const tk = String(ev?.thread_key || '');
  const kind = String(ev?.kind || '');
  if (!tk || !GLOBAL_LIFECYCLE_KINDS.has(kind)) {
    return { state: { cursor: seq, cards: state.cards }, intents: [] };
  }
  const p = ev.payload || {};
  const tid = String(ev.task_id || '');
  const spec = String(ev.specialist || '');
  const cards = new Map(state.cards);
  const card = cloneCard(cards.get(tk) || emptyCard());
  const intents = [];

  if (kind === 'task_started') {
    if (tid) {
      card.running.add(tid);
    }
    if (String(p.kind || '') === 'ingress') {
      for (const [key, info] of card.waiting) {
        if (info.specialist === spec) {
          card.waiting.delete(key);
        }
      }
    }
  } else if (kind === 'need_decision') {
    const aid = String(p.approval_id || tid || 'default');
    pushDecisionIntent(intents, card, { seq, tk, tid, aid, spec });
  } else if (kind === 'final') {
    const reason = String(p.alert_reason || 'done');
    card.running.delete(tid);
    if (reason === 'need_decision') {
      const aid = String(p.approval_id || tid || 'default');
      pushDecisionIntent(intents, card, { seq, tk, tid, aid, spec });
    } else if (reason === 'failed') {
      for (const [key, info] of card.waiting) {
        if (info.taskId === tid) card.waiting.delete(key);
      }
      const errKey = tid || `anon-${seq}`;
      const hadError = card.errors.has(errKey);
      card.errors.set(errKey, spec);
      if (!hadError) {
        intents.push({
          seq, threadKey: tk, taskId: tid, kind: 'error', specialist: spec,
          tag: `nika-error-${tk}-${errKey}`,
        });
      }
    } else if (reason === 'blocked') {
      for (const [key, info] of card.waiting) {
        if (info.taskId === tid) {
          card.waiting.delete(key);
        }
      }
      intents.push({
        seq, threadKey: tk, taskId: tid, kind: 'blocked', specialist: spec,
        tag: `nika-blocked-${tk}-${tid || seq}`,
      });
    } else {
      if (spec === 'main' || !spec) {
        card.running.clear();
        card.errors.clear();
      }
      for (const [key, info] of card.waiting) {
        if (info.taskId === tid || info.specialist === spec) {
          card.waiting.delete(key);
        }
      }
      intents.push({
        seq, threadKey: tk, taskId: tid, kind: 'done', specialist: spec,
        tag: `nika-done-${tk}`,
      });
    }
  } else if (kind === 'error') {
    card.running.delete(tid);
    const hadError = card.errors.has(tid || `anon-${seq}`);
    card.errors.set(tid || `anon-${seq}`, spec);
    if (!hadError) {
      intents.push({
        seq, threadKey: tk, taskId: tid, kind: 'error', specialist: spec,
      });
    }
  } else if (kind === 'state_sync') {
    const st = String(p.state || '');
    const ptid = String(p.task_id || tid || '');
    if (st === 'stopped' || st === 'archived') {
      cards.delete(tk);
      return { state: { cursor: seq, cards }, intents };
    }
    if (st === 'interrupted') {
      card.running.clear();
    } else if (st === 'decided') {
      const aid = String(p.approval_id || ptid || '');
      const decision = String(p.decision || '');
      if (!aid && !ptid) {
        card.waiting.clear();
      } else {
        for (const [key, info] of card.waiting) {
          if (
            key === aid
            || key === ptid
            || info.taskId === ptid
            || info.approvalId === aid
          ) {
            card.waiting.delete(key);
          }
        }
        if (decision === 'reject') {
          for (const [key, info] of card.waiting) {
            if (info.specialist === spec) {
              card.waiting.delete(key);
            }
          }
        }
      }
      if (decision === 'reject') {
        card.running.clear();
      }
    } else if ((st === 'resumed' || st === 'running') && ptid) {
      card.running.add(ptid);
      for (const [key, info] of card.waiting) {
        if (key === ptid || info.taskId === ptid) {
          card.waiting.delete(key);
        }
      }
    }
  }

  pruneCard(cards, tk, card);
  return { state: { cursor: seq, cards }, intents };
}

function badgeSvgDataUrl(color) {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    + '<rect width="32" height="32" rx="8" fill="#1c1814"/>'
    + '<text x="10" y="22" font-family="system-ui,sans-serif" '
    + 'font-size="17" font-weight="700" fill="#e8a33d">N</text>'
    + `<circle cx="24" cy="24" r="7" fill="${color}" `
    + 'stroke="#1c1814" stroke-width="2"/></svg>';
  return `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

const FAVICON_RUNNING = badgeSvgDataUrl('#3b82f6');
const FAVICON_ALERT = badgeSvgDataUrl('#ef4444');

export function deriveBadgeState(state) {
  let hasRunning = false;
  for (const card of state.cards.values()) {
    if (card.waiting.size > 0 || card.errors.size > 0) {
      return {
        kind: 'alert',
        title: '(●) Nika — 待拍板',
        favicon: FAVICON_ALERT,
      };
    }
    if (card.running.size > 0) {
      hasRunning = true;
    }
  }
  if (hasRunning) {
    return {
      kind: 'running',
      title: '(●) Nika — Agent Studio',
      favicon: FAVICON_RUNNING,
    };
  }
  return { kind: 'idle', title: DEFAULT_TITLE, favicon: DEFAULT_FAVICON };
}

export function shouldSuppressNotification({
  visibilityState,
  hasFocus,
  curThread,
  eventThread,
  lastFocusInteractionAt,
  now,
}) {
  if (!curThread || curThread !== eventThread) {
    return false;
  }
  if (visibilityState === 'visible' && hasFocus) {
    return true;
  }
  const last = Number(lastFocusInteractionAt) || 0;
  const ts = Number(now) || 0;
  return last > 0 && ts - last >= 0 && ts - last < FOCUS_GRACE_MS;
}

export function sanitizeNotifyEvent(ev) {
  const p = ev?.payload || {};
  return {
    type: 'event',
    seq: Number(ev?.seq) || 0,
    thread_key: String(ev?.thread_key || ''),
    task_id: String(ev?.task_id || ''),
    kind: String(ev?.kind || ''),
    specialist: String(ev?.specialist || ''),
    alert_reason: String(p.alert_reason || ''),
    state: String(p.state || ''),
    approval_id: String(p.approval_id || ''),
    decision: String(p.decision || ''),
    task_kind: String(p.kind || ''),
  };
}

function eventFromWire(wire) {
  return {
    seq: wire.seq,
    thread_key: wire.thread_key,
    task_id: wire.task_id,
    kind: wire.kind,
    specialist: wire.specialist,
    payload: {
      alert_reason: wire.alert_reason,
      state: wire.state,
      approval_id: wire.approval_id,
      decision: wire.decision,
      kind: wire.task_kind,
    },
  };
}

export function buildNotificationCopy({
  kind,
  specialist,
  customTitle = '',
  aggregatedSpecs = [],
} = {}) {
  // Lock-screen privacy: only user-authored custom_title may appear here;
  // auto-derived prompt titles (threadTitle) are intentionally ignored.
  const who = String(specialist || 'main').slice(0, 32);
  const card = String(customTitle || '').trim().slice(0, 40);
  const prefix = card ? `[${card}] ` : '';
  if (kind === 'blocked') {
    return {
      title: `${prefix}${who} 受阻`,
      body: `${who} 执行受阻，点击查看原因`,
    };
  }
  if (kind === 'decision') {
    return {
      title: `${prefix}${who} 等待拍板`,
      body: '任务待你拍板，点击查看',
    };
  }
  if (kind === 'error' || kind === 'failed') {
    return {
      title: `${prefix}${who} 报错`,
      body: '任务执行出错，点击查看',
    };
  }
  const specs = (aggregatedSpecs || [])
    .map((s) => String(s || '').slice(0, 24))
    .filter(Boolean);
  if (specs.length > 1) {
    return {
      title: `${prefix}分身进展汇总`,
      body: `${specs.join('、')} 已交付，点击查看`,
    };
  }
  return {
    title: card ? `${prefix}${who} 已完成` : `[${who}] Nika 会话提醒`,
    body: '后台任务已完成，点击查看',
  };
}

export class NotificationController {
  constructor({
    doc,
    win,
    getCurrentThread,
    onOpenThread,
    onGlobalSnapshot = null,
    onGlobalEvent = null,
    getThreadTitle = null,
  }) {
    this.doc = doc;
    this.win = win;
    this.getCurrentThread = getCurrentThread;
    this.getThreadTitle = getThreadTitle;
    this.doneAgg = new Map();
    this.onOpenThread = onOpenThread;
    this.onGlobalSnapshot = onGlobalSnapshot;
    this.onGlobalEvent = onGlobalEvent;
    this.state = createNotifyState();
    this.cursor = 0;
    this.lockRole = 'NONE';
    this.es = null;
    this.bc = null;
    this.peerFocusedThreads = new Map();
    this.tabId = 'tab_' + Math.random().toString(36).slice(2, 10);
    this.focusHeartbeat = 0;
    this.releaseLeader = null;
    this.started = false;
    this.lastFocusInteractionAt = 0;
    this.appliedTitle = '';
    this.appliedFavicon = '';
    this.defaultFavicon = (
      this.doc.querySelector?.('link[rel="icon"]')?.getAttribute?.('href')
      || DEFAULT_FAVICON
    );
    this.epoch = 0;
    this.enabled = this.readEnabled();
  }

  readEnabled() {
    try {
      return this.win.localStorage?.getItem(NOTIFY_ENABLED_KEY) !== '0';
    } catch {
      return true;
    }
  }

  readStoredSeq() {
    try {
      return Number(
        this.win.localStorage?.getItem(NOTIFY_LAST_SEQ_KEY) || 0,
      ) || 0;
    } catch {
      return 0;
    }
  }

  writeStoredSeq(seq) {
    try {
      this.win.localStorage?.setItem(NOTIFY_LAST_SEQ_KEY, String(seq));
      this.win.localStorage?.setItem(
        NOTIFY_LAST_TS_KEY, String(Date.now()),
      );
    } catch {
      // Storage may be unavailable in hardened/private contexts.
    }
  }

  isWarmTakeover() {
    try {
      const ts = Number(
        this.win.localStorage?.getItem(NOTIFY_LAST_TS_KEY) || 0,
      ) || 0;
      return ts > 0 && Date.now() - ts < WARM_TAKEOVER_MS;
    } catch {
      return false;
    }
  }

  isNotifySupported() {
    return typeof this.win.Notification === 'function';
  }

  start() {
    if (this.started) {
      return;
    }
    this.started = true;
    this.bindToggleButton();
    this.bindFocusTracking();
    if (typeof this.win.BroadcastChannel === 'function') {
      this.bc = new this.win.BroadcastChannel(NOTIFY_CHANNEL_NAME);
      this.bc.onmessage = (msg) => this.handleBroadcast(msg?.data);
    }
    this.acquireLeader();
    this.renderChrome();
  }

  bindToggleButton() {
    const btn = this.doc.getElementById('notifyBtn');
    if (!btn) {
      return;
    }
    const syncBtn = () => {
      if (!this.isNotifySupported()) {
        btn.disabled = true;
        btn.setAttribute('aria-pressed', 'false');
        btn.title = '当前浏览器不支持系统通知';
        return;
      }
      const perm = this.win.Notification.permission;
      const on = this.enabled && perm === 'granted';
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.classList.toggle('active', on);
      btn.title = on ? '后台通知已开启（点击关闭）' : '开启后台系统通知';
    };
    btn.addEventListener('click', async () => {
      if (!this.isNotifySupported()) {
        return;
      }
      if (this.win.Notification.permission === 'default') {
        const perm = await this.win.Notification.requestPermission();
        this.enabled = perm === 'granted';
      } else {
        this.enabled = !this.enabled;
      }
      try {
        this.win.localStorage?.setItem(
          NOTIFY_ENABLED_KEY, this.enabled ? '1' : '0',
        );
      } catch {
        // ignore storage errors
      }
      syncBtn();
    });
    syncBtn();
  }

  handleBroadcast(data) {
    if (!data) {
      return;
    }
    if (data.type === 'snapshot') {
      this.applySnapshot(data);
      return;
    }
    if (data.type === 'event') {
      this.ingest(eventFromWire(data), false);
      return;
    }
    const tk = String(data.threadKey || '');
    if (!tk) {
      return;
    }
    if (data.type === 'focus-ping') {
      this.broadcastFocus();
      return;
    }
    const sender = String(data.tabId || '');
    if (sender && sender === this.tabId) {
      return;
    }
    if (data.type === 'focus') {
      const ts = Number(data.ts) || Date.now();
      this.peerFocusedThreads.set(sender || `tk:${tk}`, { tk, ts });
      this.hasPeerFocus('', Date.now());
    } else if (data.type === 'blur') {
      if (sender) {
        this.peerFocusedThreads.delete(sender);
      } else {
        for (const [k, v] of this.peerFocusedThreads) {
          if (v.tk === tk) this.peerFocusedThreads.delete(k);
        }
      }
    }
  }

  isTabActive() {
    return this.doc.visibilityState === 'visible' && this.isFocused();
  }

  broadcastFocus() {
    const tk = this.getCurrentThread();
    if (!tk || !this.isTabActive()) {
      return;
    }
    this.bc?.postMessage?.({
      type: 'focus',
      tabId: this.tabId,
      threadKey: tk,
      ts: Date.now(),
    });
  }

  broadcastBlur() {
    const tk = this.getCurrentThread();
    if (!tk) {
      return;
    }
    this.bc?.postMessage?.({ type: 'blur', tabId: this.tabId, threadKey: tk });
  }

  hasPeerFocus(threadKey, now = Date.now()) {
    let found = false;
    for (const [key, entry] of this.peerFocusedThreads) {
      const ts = Number(entry?.ts) || 0;
      if (now - ts >= PEER_FOCUS_TTL_MS || ts - now > PEER_FOCUS_TTL_MS) {
        this.peerFocusedThreads.delete(key);
      } else if (threadKey && entry.tk === threadKey) {
        found = true;
      }
    }
    return found;
  }

  bindFocusTracking() {
    const markInteraction = () => {
      const now = Date.now();
      this.lastFocusInteractionAt = now;
      for (const [key, entry] of this.doneAgg) {
        if (!entry || now - Number(entry.updatedAt || 0) >= DONE_AGG_WINDOW_MS) {
          this.doneAgg.delete(key);
        }
      }
      const tk = this.getCurrentThread();
      if (tk && this.doc.visibilityState === 'visible') {
        this.doneAgg.delete(tk);
        this.state = clearCardSeen(this.state, tk);
        this.renderChrome();
      }
    };
    this.win.addEventListener?.('focus', markInteraction);
    this.win.addEventListener?.('pointerdown', markInteraction, true);
    this.win.addEventListener?.('keydown', markInteraction, true);
    this.win.addEventListener?.('focus', () => this.broadcastFocus());
    this.win.addEventListener?.(
      'pointerdown', () => this.broadcastFocus(), true,
    );
    this.win.addEventListener?.(
      'keydown', () => this.broadcastFocus(), true,
    );
    this.win.addEventListener?.('blur', () => this.broadcastBlur());
    this.doc.addEventListener?.('visibilitychange', () => {
      if (this.doc.visibilityState === 'visible') {
        markInteraction();
        this.broadcastFocus();
      } else {
        this.broadcastBlur();
      }
    });
    if (!this.focusHeartbeat && this.win.setInterval) {
      this.focusHeartbeat = this.win.setInterval(
        () => this.broadcastFocus(),
        PEER_FOCUS_HEARTBEAT_MS,
      );
    }
    this.win.addEventListener?.('pagehide', () => {
      this.broadcastBlur();
      this.releaseLock();
    });
  }

  notifyThreadSeen(tk) {
    this.broadcastFocus();
    this.doneAgg.delete(tk);
    this.state = clearCardSeen(this.state, tk);
    this.renderChrome();
  }

  acquireLeader() {
    const locks = this.win.navigator?.locks;
    if (locks && typeof locks.request === 'function') {
      locks.request(NOTIFY_LOCK_NAME, () => this.runLeader());
      return;
    }
    void this.runLeader();
  }

  runLeader() {
    this.bc?.postMessage?.({ type: 'focus-ping', tabId: this.tabId });
    this.closeStream();
    const epoch = ++this.epoch;
    this.lockRole = 'LEADER';
    const stored = this.readStoredSeq();
    // Only replay on a recent leader handoff (<15s). After sleep or a cold
    // start, activity_snapshot already resyncs all open tasks; replaying a
    // stale cursor forces the server to scan millions of step events.
    const startCursor = this.isWarmTakeover()
      ? advanceLeaderCursor(this.cursor, stored)
      : 0;
    this.cursor = advanceLeaderCursor(this.cursor, stored);
    this.state = {
      cursor: advanceLeaderCursor(this.state.cursor, stored),
      cards: this.state.cards,
    };
    if (typeof this.win.EventSource === 'function') {
      const url = startCursor > 0
        ? `/api/events?after_seq=${encodeURIComponent(startCursor)}`
        : '/api/events';
      const es = new this.win.EventSource(url);
      this.es = es;
      es.addEventListener('activity_snapshot', (msg) => {
        if (epoch !== this.epoch || this.lockRole !== 'LEADER') {
          return;
        }
        let snap = null;
        try {
          snap = JSON.parse(msg.data);
        } catch {
          return;
        }
        this.applySnapshot(snap, { broadcast: true });
      });
      es.onmessage = (msg) => {
        if (epoch !== this.epoch || this.lockRole !== 'LEADER') {
          return;
        }
        let ev = null;
        try {
          ev = JSON.parse(msg.data);
        } catch {
          return;
        }
        const wire = sanitizeNotifyEvent(ev);
        this.ingest(ev, true);
        this.bc?.postMessage?.(wire);
      };
    }
    return new Promise((resolve) => {
      this.releaseLeader = resolve;
    });
  }

  applySnapshot(snap, { broadcast = false } = {}) {
    const snapCursor = Math.max(0, Number(snap?.cursor) || 0);
    if (snapCursor < this.cursor) {
      // Server event log was reset/restored to an earlier epoch.
      this.cursor = snapCursor;
      this.state = { cursor: snapCursor, cards: new Map() };
      this.writeStoredSeq(snapCursor);
    }
    this.state = applyActivitySnapshot(this.state, snap);
    this.cursor = Math.max(this.cursor, this.state.cursor);
    this.onGlobalSnapshot?.(snap);
    this.renderChrome();
    if (broadcast) {
      const tasks = (snap?.tasks || []).slice(0, 200).map((t) => ({
        thread_key: String(t?.thread_key || ''),
        task_id: String(t?.task_id || ''),
        specialist: String(t?.specialist || '').slice(0, 32),
        status: String(t?.status || '').slice(0, 24),
      }));
      this.bc?.postMessage?.({
        type: 'snapshot',
        epoch: String(snap?.epoch || ''),
        cursor: snapCursor,
        tasks,
      });
    }
  }

  closeStream() {
    this.epoch++;
    if (this.es) {
      this.es.close();
      this.es = null;
    }
  }

  releaseLock() {
    this.closeStream();
    this.lockRole = 'NONE';
    const release = this.releaseLeader;
    this.releaseLeader = null;
    release?.();
  }

  ingest(ev, asLeader) {
    if (this.lockRole !== 'LEADER' && asLeader) {
      return;
    }
    const stored = asLeader ? this.readStoredSeq() : 0;
    const dispatchable = asLeader && shouldDispatchAsLeader({
      lockRole: this.lockRole,
      seq: ev.seq,
      cursor: this.cursor,
      storedCursor: stored,
    });
    const { state, intents } = reduceNotifyEvent(this.state, ev);
    this.state = state;
    this.cursor = Math.max(this.cursor, state.cursor);
    this.onGlobalEvent?.(ev, asLeader);
    if (asLeader && dispatchable && intents.length > 0) {
      // Persist cursor synchronously BEFORE constructing any Notification.
      this.writeStoredSeq(state.cursor);
      for (const intent of intents) {
        this.maybeNotify(intent);
      }
    } else if (asLeader && intents.length > 0) {
      // Even if suppressed (focused), record progress before potential crash.
      this.writeStoredSeq(state.cursor);
    }
    this.renderChrome();
  }

  maybeNotify(intent) {
    if (!this.enabled || !this.isNotifySupported()) {
      return;
    }
    if (this.win.Notification.permission !== 'granted') {
      return;
    }
    const suppressed = shouldSuppressNotification({
      visibilityState: this.doc.visibilityState,
      hasFocus: this.isFocused(),
      curThread: this.getCurrentThread(),
      eventThread: intent.threadKey,
      lastFocusInteractionAt: this.lastFocusInteractionAt,
      now: Date.now(),
    }) || this.hasPeerFocus(intent.threadKey);
    if (suppressed) {
      return;
    }
    const tk = intent.threadKey;
    let aggregatedSpecs = [];
    if (intent.kind === 'done') {
      const now = Date.now();
      const prev = this.doneAgg.get(tk);
      const entry =
        prev && now - Number(prev.updatedAt || 0) < DONE_AGG_WINDOW_MS
          ? prev
          : { specs: new Set(), updatedAt: now };
      entry.specs.add(intent.specialist || 'main');
      entry.updatedAt = now;
      if (this.doneAgg.size > 64 && !this.doneAgg.has(tk)) {
        this.doneAgg.delete(this.doneAgg.keys().next().value);
      }
      this.doneAgg.set(tk, entry);
      aggregatedSpecs = [...entry.specs];
    }
    const customTitle = String(this.getThreadTitle?.(tk) || '').slice(0, 40);
    const copy = buildNotificationCopy({
      kind: intent.kind,
      specialist: intent.specialist,
      customTitle,
      aggregatedSpecs,
    });
    const tag =
      intent.tag ||
      (intent.kind === 'blocked'
        ? `nika-blocked-${tk}-${intent.taskId}`
        : `nika-${intent.kind}-${tk}`);
    const notice = new this.win.Notification(copy.title, {
      body: copy.body,
      tag,
      icon: this.defaultFavicon || DEFAULT_FAVICON,
    });
    notice.onclick = () => {
      this.win.focus?.();
      this.onOpenThread(intent.threadKey);
      notice.close?.();
    };
  }

  isFocused() {
    if (typeof this.doc.hasFocus === 'function') {
      return this.doc.hasFocus();
    }
    return true;
  }

  renderChrome() {
    const badge = deriveBadgeState(this.state);
    if (this.appliedTitle !== badge.title) {
      this.doc.title = badge.title;
      this.appliedTitle = badge.title;
    }
    const nextFavicon = badge.kind === 'idle'
      ? (this.defaultFavicon || DEFAULT_FAVICON)
      : badge.favicon;
    if (this.appliedFavicon !== nextFavicon) {
      const link = this.doc.querySelector?.('link[rel="icon"]');
      if (link) {
        link.setAttribute('href', nextFavicon);
        this.appliedFavicon = nextFavicon;
      }
    }
  }
}
