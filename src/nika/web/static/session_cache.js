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
  const baseOldest = Number(snap.oldestOrdinal ?? snap.oldest_ordinal) || 0;
  const oldestOrdinal = baseOldest + dropped;
  const hasMore = dropped > 0 || Boolean(snap.hasMoreTurns ?? snap.has_more_turns);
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
    oldest_ordinal: oldestOrdinal,
    heightByTaskId,
    hasMoreTurns: hasMore,
    has_more_turns: hasMore,
  };
}

export function snapshotFromHistory(threadKey, data, scrollTop = 0) {
  const events = Array.isArray(data?.events) ? data.events.slice(-MAX_CACHED_EVENTS) : [];
  const ep = String(data?.thread_epoch || data?.threadEpoch || '');
  const rev = Number(data?.task_rev ?? data?.taskRev) || 0;
  const seq = Number(data?.latest_seq ?? data?.latestSeq) || 0;
  const lr = Number(data?.last_read_seq ?? data?.lastReadSeq) || 0;
  return boundWindow({
    ...data,
    threadKey,
    threadEpoch: ep,
    thread_epoch: ep,
    taskRev: rev,
    task_rev: rev,
    latestSeq: seq,
    latest_seq: seq,
    lastReadSeq: lr,
    last_read_seq: lr,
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
      threadEpoch: String(data?.thread_epoch || prev.threadEpoch || prev.thread_epoch || ''),
      thread_epoch: String(data?.thread_epoch || prev.thread_epoch || prev.threadEpoch || ''),
      taskRev: Math.max(Number(prev.taskRev ?? prev.task_rev) || 0, Number(data?.task_rev) || 0),
      task_rev: Math.max(Number(prev.task_rev ?? prev.taskRev) || 0, Number(data?.task_rev) || 0),
      latestSeq: Math.max(Number(prev.latestSeq ?? prev.latest_seq) || 0, Number(data?.latest_seq) || 0),
      latest_seq: Math.max(Number(prev.latest_seq ?? prev.latestSeq) || 0, Number(data?.latest_seq) || 0),
      lastReadSeq: Math.max(Number(prev.lastReadSeq ?? prev.last_read_seq) || 0, Number(data?.last_read_seq) || 0),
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
  const nextSeq = Math.max(Number(prev.latestSeq ?? prev.latest_seq) || 0, Number(data?.latest_seq) || 0);
  const prevTotal = Number(prev.totalTurns ?? prev.total_turns) || 0;
  const addedTurns = Math.max(0, nextTurns.length - (prev.turns || []).length);
  const total = Math.max(prevTotal, nextTurns.length, prevTotal + addedTurns);
  const nextEp = String(data?.thread_epoch || prev.threadEpoch || prev.thread_epoch || '');
  const nextRev = Math.max(Number(prev.taskRev ?? prev.task_rev) || 0, Number(data?.task_rev) || 0);
  return boundWindow({
    ...prev,
    threadEpoch: nextEp,
    thread_epoch: nextEp,
    taskRev: nextRev,
    task_rev: nextRev,
    latestSeq: nextSeq,
    latest_seq: nextSeq,
    lastReadSeq: Math.max(Number(prev.lastReadSeq ?? prev.last_read_seq) || 0, Number(data?.last_read_seq) || 0),
    turns: nextTurns,
    events: nextEvents,
    totalTurns: total,
    total_turns: total,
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
    // Lower-bound lands on the first entry with seq >= the new one, so an
    // equal seq sits at lo (lo - 1 is strictly smaller).
    if (Number(nextEvents[lo]?.seq) === seq) return prev;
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
  const liveSeq = Math.max(Number(prev.latestSeq ?? prev.latest_seq) || 0, seq);
  const liveTotal = Math.max(Number(prev.totalTurns ?? prev.total_turns) || 0, nextTurns.length);
  const next = {
    ...prev,
    latestSeq: liveSeq,
    latest_seq: liveSeq,
    turns: nextTurns,
    events: nextEvents,
    totalTurns: liveTotal,
    total_turns: liveTotal,
  };
  // Avoid re-filtering thousands of events on every streaming delta; prune the
  // turn window only when a new turn pushes past the bound.
  return nextTurns.length > MAX_CACHED_TURNS ? boundWindow(next) : next;
}

export class SessionSnapshotCache {
  constructor({
    idbFactory = globalThis.indexedDB,
    maxEntries = DEFAULT_MAX_ENTRIES,
    storage = undefined,
  } = {}) {
    this.idbFactory = idbFactory || null;
    this.maxEntries = Math.max(1, maxEntries);
    this.mem = new Map();
    this._dbPromise = null;
    this._storageOverride = storage;
    this.etagStorageKey = 'nika-session-cache-etag-v1';
  }

  _getStorage() {
    try {
      return this._storageOverride !== undefined
        ? this._storageOverride
        : globalThis.localStorage;
    } catch {
      return null;
    }
  }

  _readEtagMap() {
    const storage = this._getStorage();
    if (!storage) return {};
    try {
      const raw = storage.getItem(this.etagStorageKey);
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return {};
      }
      return parsed;
    } catch {
      return {};
    }
  }

  _writeEtagMap(map) {
    const storage = this._getStorage();
    if (!storage) return;
    try {
      storage.setItem(this.etagStorageKey, JSON.stringify(map));
    } catch {}
  }

  _setEtag(key, etag) {
    const map = this._readEtagMap();
    delete map[key];
    if (etag) map[key] = etag;
    const keys = Object.keys(map);
    while (keys.length > DEFAULT_MAX_ENTRIES * 4) {
      delete map[keys.shift()];
    }
    this._writeEtagMap(map);
  }

  _removeEtag(key) {
    const map = this._readEtagMap();
    if (!(key in map)) return;
    delete map[key];
    this._writeEtagMap(map);
  }

  // ETag + mtime hints survive a F5 warm reload: without them the first
  // /history request would re-download a body the snapshot already holds.
  getEtag(tk) {
    const key = String(tk || '');
    if (!key) return '';
    const map = this._readEtagMap();
    return typeof map[key] === 'string' ? map[key] : '';
  }

  getMemory(tk) {
    const hit = this.mem.get(tk);
    if (!hit) return null;
    this.mem.delete(tk);
    this.mem.set(tk, hit);
    return hit;
  }

  // Every stored snapshot carries its own threadKey: IndexedDB uses it as the
  // keyPath, and a cold-open /history payload has no such field.
  _withKey(tk, snap) {
    const key = String(tk || '');
    if (!key || !snap || snap.threadKey) return snap;
    return { ...snap, threadKey: key };
  }

  putMemory(tk, snap) {
    if (!tk || !snap) return;
    const record = this._withKey(tk, snap);
    if (this.mem.has(tk)) this.mem.delete(tk);
    this.mem.set(tk, record);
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

  async put(tk, snap, etag = '') {
    // The ETag rides on the record itself: the 304 warm-reload fallback
    // compares `entry.etag` against the If-None-Match hint it sent. Incremental
    // /history/sync saves pass no ETag and must keep the last known one, or the
    // next warm reload would re-download a body the snapshot already holds.
    const explicit = typeof etag === 'string' && etag ? etag : '';
    const keepEtag = explicit || this.getMemory(tk)?.etag || '';
    const base = this._withKey(tk, snap);
    let record = base;
    if (base && typeof base === 'object') {
      record = { ...base };
      if (keepEtag) record.etag = keepEtag;
      else delete record.etag;
    }
    this.putMemory(tk, record);
    if (keepEtag) this._setEtag(tk, keepEtag);
    const db = await this._openDb();
    if (!db || !record) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        tx.objectStore(STORE_NAME).put(record);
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
    this._removeEtag(tk);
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

  prependEarlier(threadKey, pageData) {
    const snap = this.getMemory(threadKey);
    if (!snap) return;
    const oldest = Number(pageData?.oldest_ordinal ?? pageData?.window_start_ordinal);
    this.putMemory(threadKey, {
      ...snap,
      oldestOrdinal: Number.isFinite(oldest) ? oldest : snap.oldestOrdinal,
      nextBeforeOrdinal: pageData?.next_before_ordinal ?? snap.nextBeforeOrdinal ?? null,
      hasMoreTurns: Boolean(pageData?.has_more_turns),
    });
  }

  // main's session paths call `invalidate()` when a snapshot is proven stale
  // (404/410, retired epoch); a snapshot cache drops the whole record.
  invalidate(tk) {
    return this.remove(tk);
  }

  async clear() {
    this.mem.clear();
    this._writeEtagMap({});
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
