// Bounded per-thread snapshot cache (memory LRU + IndexedDB persistence).
// Snapshots are pure derived data: the server remains the source of truth and
// every cached open is revalidated via /history/sync?thread_epoch=...&since_seq=....

const DB_NAME = 'nika-session-cache-v1';
const STORE_NAME = 'snapshots';
const DEFAULT_MAX_ENTRIES = 8;
const MAX_CACHED_EVENTS = 4000;
const MAX_CACHED_TURNS = 40;

function boundWindow(snap) {
  const allTurns = Array.isArray(snap.turns) ? snap.turns : [];
  const dropped = Math.max(0, allTurns.length - MAX_CACHED_TURNS);
  const turns = dropped > 0 ? allTurns.slice(dropped) : allTurns.slice();
  const keepIds = new Set(turns.map((t) => String(t?.task_id || '')).filter(Boolean));
  const minSeq = turns.length ? Number(turns[0]?.first_seq) || 0 : Number.POSITIVE_INFINITY;
  const events = (Array.isArray(snap.events) ? snap.events : []).filter((ev) => {
    if (!ev) return false;
    const tid = String(ev.task_id || '');
    if (tid) return keepIds.has(tid);
    return (Number(ev.seq) || 0) >= minSeq;
  }).slice(-MAX_CACHED_EVENTS);
  const oldestOrdinal = dropped > 0
    ? (Number(snap.oldestOrdinal) || 0) + dropped
    : Number(snap.oldestOrdinal) || 0;
  const heightByTaskId = {};
  if (snap.heightByTaskId && typeof snap.heightByTaskId === 'object') {
    for (const [tid, h] of Object.entries(snap.heightByTaskId)) {
      if (keepIds.has(tid) && Number(h) > 0) heightByTaskId[tid] = Number(h);
    }
  }
  return {
    ...snap,
    turns,
    events,
    oldestOrdinal,
    heightByTaskId,
    hasMoreTurns: dropped > 0 || Boolean(snap.hasMoreTurns),
  };
}

export function snapshotFromHistory(threadKey, data, scrollTop = 0) {
  const events = Array.isArray(data?.events) ? data.events.slice(-MAX_CACHED_EVENTS) : [];
  return boundWindow({
    threadKey,
    threadEpoch: String(data?.thread_epoch || data?.threadEpoch || ''),
    taskRev: Number(data?.task_rev ?? data?.taskRev) || 0,
    latestSeq: Number(data?.latest_seq ?? data?.latestSeq) || 0,
    lastReadSeq: Number(data?.last_read_seq ?? data?.lastReadSeq) || 0,
    turns: Array.isArray(data?.turns) ? data.turns : [],
    events,
    oldestOrdinal: Number(data?.oldest_ordinal ?? data?.oldestOrdinal ?? data?.window_start_ordinal) || 0,
    nextBeforeOrdinal: data?.next_before_ordinal ?? data?.nextBeforeOrdinal ?? null,
    totalTurns: Number(data?.total_turns ?? data?.totalTurns) || 0,
    hasMoreTurns: Boolean(data?.has_more_turns ?? data?.hasMoreTurns),
    thread: data?.thread || null,
    scrollTop: Number(scrollTop) || 0,
    scrollAnchor: data?.scrollAnchor || { taskId: '', offsetWithinTurn: 0, mode: 'PINNED' },
    heightByTaskId: data?.heightByTaskId || {},
    savedAt: Date.now(),
  });
}

export function mergeSyncIntoSnapshot(prev, data, scrollTop = prev?.scrollTop || 0) {
  if (!prev || data?.reset || data?.epoch_mismatch) {
    return snapshotFromHistory(prev?.threadKey || '', data, 0);
  }
  if (data?.unchanged) {
    return {
      ...prev,
      threadEpoch: String(data?.thread_epoch || prev.threadEpoch || ''),
      taskRev: Math.max(prev.taskRev || 0, Number(data?.task_rev) || 0),
      latestSeq: Math.max(prev.latestSeq || 0, Number(data?.latest_seq) || 0),
      lastReadSeq: Math.max(prev.lastReadSeq || 0, Number(data?.last_read_seq) || 0),
      scrollTop: Number(scrollTop) || 0,
      savedAt: Date.now(),
    };
  }
  const replace = data?.replace_events && typeof data.replace_events === 'object'
    ? data.replace_events
    : {};
  const replacedIds = new Set(Object.keys(replace));
  const deletedIds = new Set((data?.deleted_task_ids || []).map(String));
  const seenSeq = new Set();
  const nextEvents = [];
  for (const ev of prev.events || []) {
    if (ev && !replacedIds.has(ev.task_id) && !deletedIds.has(String(ev.task_id)) && !seenSeq.has(ev.seq)) {
      seenSeq.add(ev.seq);
      nextEvents.push(ev);
    }
  }
  for (const list of Object.values(replace)) {
    for (const ev of Array.isArray(list) ? list : []) {
      if (ev && !seenSeq.has(ev.seq)) {
        seenSeq.add(ev.seq);
        nextEvents.push(ev);
      }
    }
  }
  for (const ev of data?.events || []) {
    if (ev && !seenSeq.has(ev.seq)) {
      seenSeq.add(ev.seq);
      nextEvents.push(ev);
    }
  }
  nextEvents.sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));

  const turnIndex = new Map();
  const keptPrevTurns = (prev.turns || []).filter((t) => !deletedIds.has(String(t?.task_id || '')));
  keptPrevTurns.forEach((t, idx) => {
    if (t?.task_id) turnIndex.set(t.task_id, idx);
  });
  const nextTurns = keptPrevTurns;
  for (const turn of data?.turns || []) {
    if (!turn?.task_id) continue;
    const at = turnIndex.get(turn.task_id);
    if (at === undefined) {
      turnIndex.set(turn.task_id, nextTurns.length);
      nextTurns.push(turn);
    } else {
      nextTurns[at] = turn;
    }
  }
  nextTurns.sort((a, b) => (Number(a.first_seq) || 0) - (Number(b.first_seq) || 0));
  const nextSeq = Math.max(prev.latestSeq || 0, Number(data?.latest_seq) || 0);
  const addedTurns = Math.max(0, nextTurns.length - (prev.turns || []).length);
  return boundWindow({
    ...prev,
    threadEpoch: String(data?.thread_epoch || prev.threadEpoch || ''),
    taskRev: Math.max(prev.taskRev || 0, Number(data?.task_rev) || 0),
    latestSeq: nextSeq,
    lastReadSeq: Math.max(prev.lastReadSeq || 0, Number(data?.last_read_seq) || 0),
    turns: nextTurns,
    events: nextEvents,
    totalTurns: Math.max(prev.totalTurns || 0, nextTurns.length, (prev.totalTurns || 0) + addedTurns),
    scrollTop: Number(scrollTop) || 0,
    savedAt: Date.now(),
  });
}

export function appendLiveEventToSnapshot(prev, ev) {
  if (!prev || !ev || !(Number(ev.seq) > 0)) return prev;
  const seq = Number(ev.seq);
  const prevEvents = prev.events || [];
  const lastEv = prevEvents[prevEvents.length - 1];
  const lastEvSeq = Number(lastEv?.seq) || 0;
  if (seq === lastEvSeq) return prev;
  let nextEvents;
  if (seq >= lastEvSeq) {
    // Monotonic fast path: O(1) tail append without sorting or rescanning.
    nextEvents = prevEvents.length >= MAX_CACHED_EVENTS
      ? [...prevEvents.slice(-(MAX_CACHED_EVENTS - 1)), ev]
      : [...prevEvents, ev];
  } else {
    // Rare out-of-order / coalesced frame: binary-insert into sorted order.
    nextEvents = prevEvents.slice();
    let lo = 0;
    let hi = nextEvents.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if ((Number(nextEvents[mid]?.seq) || 0) < seq) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Number(nextEvents[lo - 1]?.seq) === seq) return prev;
    nextEvents.splice(lo, 0, ev);
    if (nextEvents.length > MAX_CACHED_EVENTS) nextEvents.shift();
  }
  const nextTurns = (prev.turns || []).slice();
  const tid = String(ev.task_id || '');
  if (tid) {
    const idx = nextTurns.findIndex((t) => String(t?.task_id || '') === tid);
    const p = ev.payload || {};
    const patch = {
      last_seq: Math.max(Number(idx >= 0 ? nextTurns[idx]?.last_seq : 0) || 0, seq),
    };
    if (ev.kind === 'task_started') {
      patch.first_seq = Math.min(Number(idx >= 0 ? nextTurns[idx]?.first_seq : seq) || seq, seq);
      if (p.prompt) patch.prompt = String(p.prompt);
      if (p.kind) patch.kind = p.kind;
      if (p.status) patch.status = p.status;
    }
    if (ev.kind === 'final') patch.status = 'done';
    else if (ev.kind === 'error') patch.status = 'failed';
    else if (ev.kind === 'task_started' || ev.kind === 'step' || ev.kind === 'text_delta') {
      if (!patch.status && idx >= 0 && nextTurns[idx]?.status === 'done') patch.status = 'running';
    }
    if (idx >= 0) {
      nextTurns[idx] = { ...nextTurns[idx], ...patch };
    } else {
      nextTurns.push({
        task_id: tid,
        session_id: ev.session_id || '',
        specialist: ev.specialist || 'main',
        kind: p.kind || 'ingress',
        status: patch.status || 'running',
        prompt: p.prompt || '',
        first_seq: patch.first_seq || seq,
        last_seq: seq,
        created_at: ev.created_at || '',
      });
      nextTurns.sort((a, b) => (Number(a.first_seq) || 0) - (Number(b.first_seq) || 0));
    }
  }
  const next = {
    ...prev,
    latestSeq: Math.max(prev.latestSeq || 0, seq),
    turns: nextTurns,
    events: nextEvents,
    totalTurns: Math.max(prev.totalTurns || 0, nextTurns.length),
  };
  // Avoid re-filtering thousands of events on every streaming delta; prune the
  // turn window only when a new turn pushes past the bound.
  return nextTurns.length > MAX_CACHED_TURNS ? boundWindow(next) : next;
}

export class SessionSnapshotCache {
  constructor({ idbFactory = globalThis.indexedDB, maxEntries = DEFAULT_MAX_ENTRIES } = {}) {
    this.idbFactory = idbFactory || null;
    this.maxEntries = Math.max(1, maxEntries);
    this.mem = new Map();
    this._dbPromise = null;
  }

  getMemory(tk) {
    const hit = this.mem.get(tk);
    if (!hit) return null;
    this.mem.delete(tk);
    this.mem.set(tk, hit);
    return hit;
  }

  putMemory(tk, snap) {
    if (!tk || !snap) return;
    if (this.mem.has(tk)) this.mem.delete(tk);
    this.mem.set(tk, snap);
    while (this.mem.size > this.maxEntries) {
      const oldest = this.mem.keys().next().value;
      this.mem.delete(oldest);
    }
  }

  _openDb() {
    if (!this.idbFactory) return Promise.resolve(null);
    if (this._dbPromise) return this._dbPromise;
    this._dbPromise = new Promise((resolve) => {
      try {
        const req = this.idbFactory.open(DB_NAME, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(STORE_NAME)) {
            db.createObjectStore(STORE_NAME, { keyPath: 'threadKey' });
          }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
        req.onblocked = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
    return this._dbPromise;
  }

  async get(tk) {
    const mem = this.getMemory(tk);
    if (mem) return mem;
    const db = await this._openDb();
    if (!db) return null;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_NAME, 'readonly');
        const req = tx.objectStore(STORE_NAME).get(tk);
        req.onsuccess = () => {
          const snap = req.result || null;
          if (snap) this.putMemory(tk, snap);
          resolve(snap);
        };
        req.onerror = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
  }

  async put(tk, snap) {
    this.putMemory(tk, snap);
    const db = await this._openDb();
    if (!db || !snap) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        tx.objectStore(STORE_NAME).put(snap);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
        tx.onabort = () => resolve();
      } catch {
        resolve();
      }
    });
  }

  async remove(tk) {
    this.mem.delete(tk);
    const db = await this._openDb();
    if (!db) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        tx.objectStore(STORE_NAME).delete(tk);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
        tx.onabort = () => resolve();
      } catch {
        resolve();
      }
    });
  }

  async clear() {
    this.mem.clear();
    const db = await this._openDb();
    if (!db) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        tx.objectStore(STORE_NAME).clear();
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
        tx.onabort = () => resolve();
      } catch {
        resolve();
      }
    });
  }
}

export const sessionCache = new SessionSnapshotCache();
