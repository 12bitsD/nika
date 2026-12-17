// Cross-device unread divider anchored to real OutputEvent seq intervals.
// Hot-path invariant: text_delta events do zero DOM reads/writes and zero layout.

import { READING } from './scroll_state.js';

const READ_FLOOR_KEY = 'nika-read-floor';
const NEAR_BOTTOM_PX = 24;
const READ_DEBOUNCE_MS = 250;
const MAX_FLOOR_ENTRIES = 128;

function parseFloorMap(raw) {
  if (!raw) {
    return {};
  }
  try {
    const obj = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
      return {};
    }
    return obj;
  } catch {
    return {};
  }
}

export function advanceReadFloor(current, candidate) {
  return Math.max(0, Number(current) || 0, Number(candidate) || 0);
}

export function locateUnreadDivider(
  items,
  readSeq,
  { hasMoreTurns = false } = {},
) {
  const r = Math.max(0, Number(readSeq) || 0);
  if (r <= 0) {
    return { mode: 'HIDDEN', index: -1, targetId: '' };
  }
  const seqItems = items.filter((it) => (Number(it.lastSeq) || 0) > 0);
  if (seqItems.length === 0) {
    return { mode: 'HIDDEN', index: -1, targetId: '' };
  }
  if (hasMoreTurns) {
    const minLoaded = Math.min(
      ...seqItems.map((it) => {
        const first = Number(it.firstSeq) || 0;
        return first > 0 ? first : Number(it.lastSeq) || 0;
      }),
    );
    if (minLoaded > r) {
      return {
        mode: 'ABOVE_WINDOW',
        index: 0,
        targetId: seqItems[0].id,
      };
    }
  }
  for (let i = 0; i < items.length; i++) {
    if ((Number(items[i].lastSeq) || 0) > r) {
      return { mode: 'AT_TURN', index: i, targetId: items[i].id };
    }
  }
  return { mode: 'HIDDEN', index: -1, targetId: '' };
}

export function shouldReportRead({
  visibilityState,
  hasFocus,
  isCurrentThread,
  distanceFromBottom,
}) {
  return (
    visibilityState === 'visible'
    && Boolean(hasFocus)
    && Boolean(isCurrentThread)
    && Number(distanceFromBottom) <= NEAR_BOTTOM_PX
  );
}

export class ReadReportDebouncer {
  constructor({
    delayMs = READ_DEBOUNCE_MS,
    setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
    clearTimeoutFn = (id) => clearTimeout(id),
    postRead,
  } = {}) {
    this.delayMs = delayMs;
    this.setTimeoutFn = setTimeoutFn;
    this.clearTimeoutFn = clearTimeoutFn;
    this.postRead = postRead;
    this.pending = new Map();
  }

  schedule(tk, seq) {
    if (!tk) {
      return;
    }
    const prev = this.pending.get(tk);
    const target = advanceReadFloor(prev?.seq || 0, seq);
    if (prev && prev.timer !== null) {
      this.clearTimeoutFn(prev.timer);
    }
    const timer = this.setTimeoutFn(() => {
      const entry = this.pending.get(tk);
      this.pending.delete(tk);
      if (entry && entry.seq > 0) {
        void this.postRead(tk, entry.seq);
      }
    }, this.delayMs);
    this.pending.set(tk, { seq: target, timer });
  }

  cancel() {
    for (const entry of this.pending.values()) {
      if (entry.timer !== null) {
        this.clearTimeoutFn(entry.timer);
      }
    }
    this.pending.clear();
  }

  flush() {
    const entries = [...this.pending.entries()];
    this.cancel();
    for (const [tk, entry] of entries) {
      if (entry.seq > 0 && tk) {
        void this.postRead(tk, entry.seq, { keepalive: true });
      }
    }
  }
}

export class UnreadController {
  constructor({ doc, win, getCurrentThread, apiFetch }) {
    this.doc = doc;
    this.win = win;
    this.getCurrentThread = getCurrentThread;
    this.apiFetch = apiFetch;
    this.floors = this.loadFloors();
    this.threads = new Map();
    this.win.addEventListener?.('storage', (ev) => {
      if (!ev || ev.key === READ_FLOOR_KEY || ev.key === null) {
        const incoming = ev?.key === null
          ? this.loadFloors()
          : parseFloorMap(ev.newValue);
        this.mergeStoredFloors(incoming);
      }
    });
    this.placedKey = '';
    this.dividerEl = null;
    this.bannerEl = null;
    this.boundFeed = null;
    this.onLoadEarlier = null;
    this.liveRaf = 0;
    this.pendingLive = null;
    this.debouncer = new ReadReportDebouncer({
      postRead: (tk, seq, opt) => this.postRead(tk, seq, opt),
    });
  }

  loadFloors() {
    try {
      const parsed = parseFloorMap(
        this.win.localStorage?.getItem(READ_FLOOR_KEY),
      );
      const out = {};
      for (const [k, v] of Object.entries(parsed)) {
        const n = Math.max(0, Number(v) || 0);
        if (n > 0) {
          out[k] = n;
        }
      }
      return out;
    } catch {
      return {};
    }
  }

  mergeStoredFloors(incoming) {
    if (!incoming || typeof incoming !== 'object') {
      return;
    }
    let currentChanged = false;
    const cur = this.getCurrentThread();
    for (const [k, v] of Object.entries(incoming)) {
      const n = Math.max(0, Number(v) || 0);
      if (n <= this.getFloor(k)) {
        continue;
      }
      this.floors[k] = n;
      const st = this.threads.get(k);
      if (st) {
        st.readSeq = advanceReadFloor(st.readSeq, n);
      }
      if (k === cur) {
        currentChanged = true;
      }
    }
    if (currentChanged && this.boundFeed) {
      this.syncDivider(this.boundFeed);
    }
  }

  saveFloors() {
    try {
      this.mergeStoredFloors(this.loadFloors());
      const keys = Object.keys(this.floors);
      if (keys.length > MAX_FLOOR_ENTRIES) {
        for (const k of keys.slice(0, keys.length - MAX_FLOOR_ENTRIES)) {
          delete this.floors[k];
        }
      }
      this.win.localStorage?.setItem(
        READ_FLOOR_KEY, JSON.stringify(this.floors),
      );
    } catch {
      // ignore storage quota / privacy errors
    }
  }

  getFloor(tk) {
    return Math.max(0, Number(this.floors[tk]) || 0);
  }

  bumpFloor(tk, seq) {
    const next = advanceReadFloor(this.getFloor(tk), seq);
    if (next > this.getFloor(tk)) {
      this.floors[tk] = next;
      this.saveFloors();
    }
    const st = this.threads.get(tk);
    if (st) {
      st.readSeq = advanceReadFloor(st.readSeq, next);
    }
    return next;
  }

  ensureElements() {
    if (!this.dividerEl) {
      const el = this.doc.createElement('div');
      el.className = 'unread-divider';
      el.dataset.unreadDivider = '1';
      const label = this.doc.createElement('span');
      label.textContent = '以下为未读消息';
      el.appendChild(label);
      this.dividerEl = el;
    }
    if (!this.bannerEl) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className = 'unread-above-banner';
      btn.dataset.unreadAbove = '1';
      btn.textContent = '↑ 更早有未读消息，点击加载';
      btn.addEventListener('click', async () => {
        if (this.onLoadEarlier) {
          await this.onLoadEarlier();
          this.scrollToDivider();
        }
      });
      this.bannerEl = btn;
    }
  }

  bindFeed(feed, { onLoadEarlier } = {}) {
    this.ensureElements();
    if (this.boundFeed === feed) {
      this.onLoadEarlier = onLoadEarlier || this.onLoadEarlier;
      return;
    }
    this.boundFeed = feed;
    this.onLoadEarlier = onLoadEarlier || null;
    feed.feedEl.addEventListener?.('scroll', () => {
      this.scheduleScrollRead(feed);
    }, { passive: true });
    this.win.addEventListener?.('focus', () => this.maybeAutoRead(feed));
    this.doc.addEventListener?.('visibilitychange', () => {
      if (this.doc.visibilityState === 'visible') {
        this.maybeAutoRead(feed);
      } else {
        this.debouncer.flush();
      }
    });
    this.win.addEventListener?.('pagehide', () => this.debouncer.flush());
  }

  syncFromHistory(tk, data, feed, { isPrepend = false } = {}) {
    if (!tk) {
      return;
    }
    const serverSeq = Math.max(
      0,
      Number(data?.lastReadSeq ?? data?.last_read_seq) || 0,
    );
    const prev = this.threads.get(tk) || { readSeq: 0, hasMoreTurns: false };
    const readSeq = advanceReadFloor(serverSeq, this.getFloor(tk));
    const hasMoreTurns = Boolean(
      data?.hasMoreTurns ?? data?.has_more_turns,
    );
    this.threads.set(tk, { readSeq, hasMoreTurns });
    if (this.getCurrentThread() === tk) {
      this.syncDivider(feed);
    }
  }

  clearPlacement() {
    if (this.dividerEl?.parentNode) {
      this.dividerEl.remove();
    }
    if (this.bannerEl?.parentNode) {
      this.bannerEl.remove();
    }
    this.placedKey = '';
  }

  collectVisibleItems(feed) {
    const items = [];
    const inner = feed?.inner;
    if (!inner) {
      return items;
    }
    for (const el of inner.children || []) {
      const cls = el.classList;
      if (!cls || cls.contains('hidden') || cls.contains('conn-notice')) {
        continue;
      }
      if (cls.contains('turn')) {
        const tid = el.dataset?.taskId || '';
        const view = feed.turns.get(tid);
        if (!view) {
          continue;
        }
        const lastSeq = Math.max(0, Number(view.lastSeq) || 0);
        const firstSeq = Number.isFinite(view.firstSeq)
          ? view.firstSeq
          : lastSeq;
        items.push({
          id: tid,
          kind: 'turn',
          el,
          firstSeq,
          lastSeq,
        });
      } else if (cls.contains('sys-line')) {
        const seq = Math.max(0, Number(el._seq) || 0);
        if (seq > 0) {
          items.push({ id: '', kind: 'sys', el, firstSeq: seq, lastSeq: seq });
        }
      }
    }
    return items;
  }

  syncDivider(feed, { force = false } = {}) {
    const tk = this.getCurrentThread();
    const st = this.threads.get(tk);
    if (!tk || !st || !feed?.inner || !this.dividerEl) {
      this.clearPlacement();
      return null;
    }
    const items = this.collectVisibleItems(feed);
    const loc = locateUnreadDivider(items, st.readSeq, {
      hasMoreTurns: st.hasMoreTurns,
    });
    const key = loc.mode === 'HIDDEN'
      ? ''
      : `${tk}|${loc.mode}|${loc.targetId}`;
    const mounted = Boolean(
      this.dividerEl?.parentNode || this.bannerEl?.parentNode,
    );
    if (!force && key === this.placedKey && (!key || mounted)) {
      return loc;
    }
    this.clearPlacement();
    if (loc.mode === 'AT_TURN' && items[loc.index]?.el) {
      feed.inner.insertBefore(this.dividerEl, items[loc.index].el);
      this.placedKey = key;
    } else if (loc.mode === 'ABOVE_WINDOW') {
      const anchor = feed.loadMoreBtn?.parentNode
        ? feed.loadMoreBtn.nextSibling
        : feed.inner.children[0] || null;
      feed.inner.insertBefore(this.bannerEl, anchor || null);
      this.placedKey = key;
    }
    return loc;
  }

  restoreScrollIfNeeded(feed) {
    const loc = this.syncDivider(feed);
    if (!loc || loc.mode !== 'AT_TURN' || !this.dividerEl?.parentNode) {
      return false;
    }
    this.scrollToDivider(feed);
    return true;
  }

  scrollToDivider(feed = this.boundFeed) {
    if (!feed || !this.dividerEl?.parentNode) {
      return;
    }
    const feedEl = feed.feedEl;
    feed.scroller.runProgrammatic(() => {
      const feedRect = feedEl.getBoundingClientRect();
      const divRect = this.dividerEl.getBoundingClientRect();
      const docTop = divRect.top - feedRect.top + feedEl.scrollTop;
      const target = Math.max(
        0,
        docTop - feedEl.clientHeight / 2 + divRect.height / 2,
      );
      feedEl.scrollTop = target;
    });
    feed.scroller.applyAction({ type: 'restore', mode: READING });
  }

  scheduleScrollRead(feed) {
    if (typeof this.win.requestAnimationFrame !== 'function') {
      this.maybeAutoRead(feed);
      return;
    }
    this.pendingScrollFeed = feed;
    if (this.scrollRaf) {
      return;
    }
    this.scrollRaf = this.win.requestAnimationFrame(() => {
      this.scrollRaf = 0;
      const target = this.pendingScrollFeed;
      this.pendingScrollFeed = null;
      if (target) {
        this.maybeAutoRead(target);
      }
    });
  }

  distanceFromBottom(feed) {
    if (feed?.scroller?.pinned === true) {
      return 0;
    }
    const el = feed?.feedEl;
    if (!el) {
      return Number.POSITIVE_INFINITY;
    }
    return Math.max(0, el.scrollHeight - el.scrollTop - el.clientHeight);
  }

  isPageFocused() {
    return typeof this.doc.hasFocus === 'function'
      ? this.doc.hasFocus()
      : true;
  }

  canReport(tk, feed) {
    if (
      feed?.pendingCacheCatchUp ||
      (this.doc.visibilityState || 'visible') !== 'visible' ||
      this.getCurrentThread() !== tk ||
      !this.isPageFocused()
    ) {
      return false;
    }
    return shouldReportRead({
      visibilityState: 'visible',
      hasFocus: true,
      isCurrentThread: true,
      distanceFromBottom: this.distanceFromBottom(feed),
    });
  }

  latestVisibleSeq(feed, readSeq = 0) {
    let maxSeq = 0;
    let hiddenClamp = Number.POSITIVE_INFINITY;
    const floor = Math.max(0, Number(readSeq) || 0);
    for (const view of new Set(feed.turns.values())) {
      const lastSeq = Math.max(0, Number(view.lastSeq) || 0);
      if (!lastSeq) {
        continue;
      }
      if (feed.isTurnVisible(view)) {
        maxSeq = Math.max(maxSeq, lastSeq);
      } else if (lastSeq > floor) {
        const firstSeq = Number.isFinite(view.firstSeq)
          ? view.firstSeq
          : lastSeq;
        hiddenClamp = Math.min(hiddenClamp, firstSeq - 1);
      }
    }
    for (const el of feed.sysLines || []) {
      const seq = Math.max(0, Number(el._seq) || 0);
      if (!seq) {
        continue;
      }
      if (!el.classList.contains('hidden')) {
        maxSeq = Math.max(maxSeq, seq);
      } else if (seq > floor) {
        hiddenClamp = Math.min(hiddenClamp, seq - 1);
      }
    }
    return Math.min(maxSeq, hiddenClamp);
  }

  maybeAutoRead(feed) {
    const tk = this.getCurrentThread();
    if (!tk || !feed || !this.canReport(tk, feed)) {
      return false;
    }
    const st = this.threads.get(tk);
    const floor = advanceReadFloor(st?.readSeq || 0, this.getFloor(tk));
    const seq = this.latestVisibleSeq(feed, floor);
    if (seq <= 0) {
      return false;
    }
    if (!st) {
      this.threads.set(tk, { readSeq: 0, hasMoreTurns: false });
    }
    if (seq <= this.getFloor(tk) && (!st || seq <= st.readSeq)) {
      return false;
    }
    this.scheduleRead(tk, seq, feed);
    return true;
  }

  scheduleRead(tk, seq, feed = this.boundFeed) {
    const next = this.bumpFloor(tk, seq);
    if (next > 0) {
      this.clearPlacement();
      this.debouncer.schedule(tk, next);
      if (feed) {
        this.syncDivider(feed);
      }
    }
  }

  hasUnreadInFeed(tk, feed) {
    const st = tk ? this.threads.get(tk) : null;
    if (!st || !feed) {
      return false;
    }
    const readSeq = advanceReadFloor(st.readSeq, this.getFloor(tk));
    for (const view of new Set(feed.turns.values())) {
      if (
        feed.isTurnVisible(view)
        && (Number(view.lastSeq) || 0) > readSeq
      ) {
        return true;
      }
    }
    for (const el of feed.sysLines || []) {
      if (!el.classList.contains('hidden') && (Number(el._seq) || 0) > readSeq) {
        return true;
      }
    }
    return false;
  }

  onUserSent(tk, feed) {
    if (!tk || !feed) {
      return;
    }
    const readSeq = advanceReadFloor(
      this.threads.get(tk)?.readSeq || 0,
      this.getFloor(tk),
    );
    const seq = this.latestVisibleSeq(feed, readSeq);
    if (seq > 0) {
      this.scheduleRead(tk, seq, feed);
    } else {
      this.clearPlacement();
    }
  }

  onLiveEvent(tk, ev, feed) {
    if (!tk || !ev) {
      return;
    }
    // text_delta: placeTurn already updated view.lastSeq in memory.
    // Return before any DOM read/write or layout measurement.
    if (ev.kind === 'text_delta') {
      return;
    }
    const terminal = ev.kind === 'final'
      || ev.kind === 'error'
      || ev.kind === 'need_decision'
      || ev.kind === 'state_sync';
    if (terminal || typeof this.win.requestAnimationFrame !== 'function') {
      this.flushLiveCheck(tk, ev.seq, feed);
      return;
    }
    // Coalesce high-frequency step/tool events into one rAF layout check.
    this.pendingLive = { tk, seq: ev.seq, feed };
    if (!this.liveRaf) {
      this.liveRaf = this.win.requestAnimationFrame(() => {
        this.liveRaf = 0;
        const pending = this.pendingLive;
        this.pendingLive = null;
        if (pending) {
          this.flushLiveCheck(pending.tk, pending.seq, pending.feed);
        }
      });
    }
  }

  flushLiveCheck(tk, seq, feed) {
    if (this.getCurrentThread() !== tk) {
      return;
    }
    if (this.maybeAutoRead(feed)) {
      return;
    }
    const st = this.threads.get(tk);
    if (st && (Number(seq) || 0) > st.readSeq && !this.placedKey) {
      this.syncDivider(feed);
    }
  }

  async postRead(tk, seq, { keepalive = false } = {}) {
    try {
      const r = await this.apiFetch(
        `/api/threads/${encodeURIComponent(tk)}/read`,
        {
          method: 'POST',
          credentials: 'same-origin',
          keepalive,
          body: JSON.stringify({ seq }),
        },
      );
      if (r?.ok) {
        const data = await r.json();
        this.bumpFloor(tk, data.last_read_seq);
      }
    } catch {
      // Floor is already persisted locally; next scroll/history load retries.
    }
  }
}
