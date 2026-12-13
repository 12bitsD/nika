// Two-tier session /history cache: bounded in-memory LRU + optional IndexedDB.
// Safe to import in Node (no top-level browser globals).

const MEBIBYTE = 1024 * 1024;
const DEFAULT_MAX_ENTRIES = 8;
const DEFAULT_MAX_BYTES = 24 * MEBIBYTE;
const DEFAULT_MAX_IDB_ENTRIES = 12;
const DEFAULT_MAX_IDB_ITEM_BYTES = 12 * MEBIBYTE;
const DEFAULT_DB_NAME = 'nika-studio-cache';
const DEFAULT_ETAG_KEY = 'nika-history-etags';
const MAX_ETAG_ENTRIES = 16;
const IDB_STORE = 'history';
const IDB_VERSION = 1;
const DEFAULT_IDB_TIMEOUT_MS = 1500;

function isValidHistory(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  if (data.turns !== undefined && !Array.isArray(data.turns)) return false;
  if (data.events !== undefined && !Array.isArray(data.events)) return false;
  return Array.isArray(data.turns) || Array.isArray(data.events);
}

function estimateBytes(value) {
  try {
    return JSON.stringify(value).length * 2;
  } catch {
    return Number.POSITIVE_INFINITY;
  }
}

function isTurnOlder(turn, firstNewTurn) {
  if (!turn?.task_id || !firstNewTurn?.task_id) return false;
  if (turn.task_id === firstNewTurn.task_id) return false;
  const aFirst = Number(turn.first_seq) || 0;
  const bFirst = Number(firstNewTurn.first_seq) || 0;
  if (aFirst > 0 && bFirst > 0) return aFirst < bFirst;
  const aTime = String(turn.created_at || turn.updated_at || '');
  const bTime = String(firstNewTurn.created_at || firstNewTurn.updated_at || '');
  if (aTime && bTime && aTime !== bTime) return aTime < bTime;
  const aLast = Number(turn.last_seq) || 0;
  const bSeq = bFirst || Number(firstNewTurn.last_seq) || 0;
  return aLast > 0 && bSeq > 0 && aLast < bSeq;
}

function eventKey(ev) {
  if (!ev || typeof ev !== 'object') return '';
  if (ev.seq !== undefined && ev.seq !== null && ev.seq !== '') {
    return 's:' + String(ev.seq);
  }
  return '';
}

function mergeEarlierEvents(pageEvents, existingEvents, baseTurnIds) {
  const out = [];
  const seen = new Set();
  const seenObj = new Set();
  for (const ev of [...pageEvents, ...existingEvents]) {
    if (!ev || typeof ev !== 'object') continue;
    if (ev.task_id && baseTurnIds.has(ev.task_id)) continue;
    const key = eventKey(ev);
    if (key) {
      if (seen.has(key)) continue;
      seen.add(key);
    } else {
      if (seenObj.has(ev)) continue;
      seenObj.add(ev);
    }
    out.push(ev);
  }
  return out;
}

export function withEarlier(entry) {
  const data = isValidHistory(entry?.data)
    ? entry.data
    : { turns: [], events: [] };
  const earlierTurns = Array.isArray(entry?.earlierTurns)
    ? entry.earlierTurns
    : [];
  const earlierEvents = Array.isArray(entry?.earlierEvents)
    ? entry.earlierEvents
    : [];
  const hasMoreTurns = Boolean(entry?.hasMoreTurns ?? data.has_more_turns);
  if (!earlierTurns.length && !earlierEvents.length) {
    return { ...data, has_more_turns: hasMoreTurns };
  }
  const baseTurnIds = new Set(
    (data.turns || []).map((t) => t?.task_id).filter(Boolean),
  );
  const seenTurns = new Set(baseTurnIds);
  const turns = [];
  for (const turn of earlierTurns) {
    const id = turn?.task_id;
    if (!id || seenTurns.has(id)) continue;
    seenTurns.add(id);
    turns.push(turn);
  }
  for (const turn of data.turns || []) {
    turns.push(turn);
  }
  const mergedEarlier = mergeEarlierEvents([], earlierEvents, baseTurnIds);
  const seenEvents = new Set(
    mergedEarlier.map(eventKey).filter(Boolean),
  );
  const events = [...mergedEarlier];
  for (const ev of data.events || []) {
    const key = eventKey(ev);
    if (key && seenEvents.has(key)) continue;
    if (key) seenEvents.add(key);
    events.push(ev);
  }
  return { ...data, turns, events, has_more_turns: hasMoreTurns };
}

export class HistoryCache {
  constructor({
    maxEntries = DEFAULT_MAX_ENTRIES,
    maxBytes = DEFAULT_MAX_BYTES,
    maxIdbEntries = DEFAULT_MAX_IDB_ENTRIES,
    maxIdbItemBytes = DEFAULT_MAX_IDB_ITEM_BYTES,
    dbName = DEFAULT_DB_NAME,
    indexedDB: idbOverride,
    idbTimeoutMs = DEFAULT_IDB_TIMEOUT_MS,
    etagStorageKey = DEFAULT_ETAG_KEY,
    storage: storageOverride,
  } = {}) {
    this.maxEntries = Math.max(1, Number(maxEntries) || DEFAULT_MAX_ENTRIES);
    this.maxBytes = Math.max(1, Number(maxBytes) || DEFAULT_MAX_BYTES);
    this.maxIdbEntries = Math.max(
      1, Number(maxIdbEntries) || DEFAULT_MAX_IDB_ENTRIES,
    );
    this.maxIdbItemBytes = Math.max(
      1, Number(maxIdbItemBytes) || DEFAULT_MAX_IDB_ITEM_BYTES,
    );
    this.dbName = dbName;
    this._idbOverride = idbOverride;
    this.idbTimeoutMs = Math.max(
      1, Number(idbTimeoutMs) || DEFAULT_IDB_TIMEOUT_MS,
    );
    this.etagStorageKey = etagStorageKey;
    this.mtimeStorageKey = etagStorageKey + '-mtimes';
    this._storageOverride = storageOverride;
    this._memory = new Map();
    this._memoryBytes = 0;
    this._dbPromise = null;
    this._gen = 0;
    this._keyGens = new Map();
  }

  getMemory(threadKey) {
    const key = String(threadKey || '');
    if (!key) return null;
    const slot = this._memory.get(key);
    if (!slot) return null;
    this._memory.delete(key);
    this._memory.set(key, slot);
    return slot.entry;
  }

  async get(threadKey) {
    const key = String(threadKey || '');
    if (!key) return null;
    const mem = this.getMemory(key);
    if (mem) return mem;
    const gen = this._gen;
    const keyGen = this._keyGen(key);
    const fresh = () => gen === this._gen && keyGen === this._keyGen(key);
    const db = await this._openDb();
    if (!db || !fresh()) return null;
    const raw = await this._runRequest(db, 'readonly', (store) => store.get(key));
    if (!fresh() || !isValidHistory(raw?.data)) return null;
    const entry = this._normalizeEntry(raw);
    this._setMtime(key, entry.cachedAt);
    this._setMemory(key, entry);
    return this.getMemory(key);
  }

  put(threadKey, data, etag = '') {
    const key = String(threadKey || '');
    if (!key || !isValidHistory(data)) return;
    const prev = this._memory.get(key)?.entry || null;
    const entry = this._buildEntry(key, data, etag, prev);
    const slot = this._setMemory(key, entry);
    if (!slot) {
      this._removeEtag(key);
      return;
    }
    if (slot.bytes > this.maxIdbItemBytes) {
      // Too large for IDB: drop stale IDB row + ETag hint so F5 never
      // validates a newer ETag against an older persisted snapshot.
      this._removeEtag(key);
      const gen = this._gen;
      const keyGen = this._keyGen(key);
      void this._openDb()
        .then((db) => {
          if (!db || gen !== this._gen || keyGen !== this._keyGen(key)) return;
          return this._runTransaction(db, (store) => {
            store.delete(key);
          });
        })
        .catch(() => {});
      return;
    }
    this._setEtag(key, typeof etag === 'string' ? etag : '');
    this._persist(slot.entry, this._gen, this._keyGen(key), slot.bytes);
  }

  getEtag(threadKey) {
    const key = String(threadKey || '');
    if (!key) return '';
    const map = this._readEtagMap();
    const etag = typeof map[key] === 'string' ? map[key] : '';
    if (etag) {
      delete map[key];
      map[key] = etag;
      this._writeEtagMap(map);
    }
    return etag;
  }

  prependEarlier(threadKey, pageData) {
    const key = String(threadKey || '');
    if (!key || !isValidHistory(pageData)) return;
    const prev = this._memory.get(key)?.entry || null;
    if (!prev) return;
    const prevEpoch = prev.data?.epoch;
    if (prevEpoch && pageData.epoch && prevEpoch !== pageData.epoch) return;
    const baseTurnIds = new Set(
      (prev.data?.turns || []).map((t) => t?.task_id).filter(Boolean),
    );
    const seenTurns = new Set(baseTurnIds);
    const earlierTurns = [];
    for (const turn of [
      ...(pageData.turns || []),
      ...(prev.earlierTurns || []),
    ]) {
      const id = turn?.task_id;
      if (!id || seenTurns.has(id)) continue;
      seenTurns.add(id);
      earlierTurns.push(turn);
    }
    const earlierEvents = mergeEarlierEvents(
      pageData.events || [],
      prev.earlierEvents || [],
      baseTurnIds,
    );
    const entry = {
      threadKey: key,
      etag: prev.etag || '',
      cachedAt: Date.now(),
      data: prev.data,
      earlierTurns,
      earlierEvents,
      hasMoreTurns: Boolean(pageData.has_more_turns),
    };
    const slot = this._setMemory(key, entry);
    if (slot) {
      this._persist(slot.entry, this._gen, this._keyGen(key), slot.bytes);
    }
  }

  invalidate(threadKey) {
    const key = String(threadKey || '');
    if (!key) return;
    this._removeEtag(key);
    this._removeMtime(key);
    const slot = this._memory.get(key);
    if (slot) {
      this._memoryBytes -= slot.bytes;
      this._memory.delete(key);
    }
    this._keyGens.set(key, this._keyGen(key) + 1);
    const gen = this._gen;
    const keyGen = this._keyGen(key);
    void this._openDb()
      .then((db) => {
        if (!db || gen !== this._gen || keyGen !== this._keyGen(key)) return;
        return this._runTransaction(db, (store) => {
          store.delete(key);
        });
      })
      .catch(() => {});
  }

  clear() {
    this._memory.clear();
    this._memoryBytes = 0;
    this._gen += 1;
    this._keyGens.clear();
    const storage = this._getStorage();
    try {
      storage?.removeItem?.(this.etagStorageKey);
      storage?.removeItem?.(this.mtimeStorageKey);
    } catch {}
    const gen = this._gen;
    void this._openDb()
      .then((db) => {
        if (!db || gen !== this._gen) return;
        return this._runTransaction(db, (store) => {
          store.clear();
        });
      })
      .catch(() => {});
  }

  _keyGen(key) {
    return this._keyGens.get(key) || 0;
  }

  _normalizeEntry(raw) {
    const data = raw.data;
    return {
      threadKey: String(raw.threadKey),
      etag: typeof raw.etag === 'string' ? raw.etag : '',
      cachedAt: Number(raw.cachedAt) || Date.now(),
      data,
      earlierTurns: Array.isArray(raw.earlierTurns) ? raw.earlierTurns : [],
      earlierEvents: Array.isArray(raw.earlierEvents) ? raw.earlierEvents : [],
      hasMoreTurns: Boolean(raw.hasMoreTurns ?? data.has_more_turns),
    };
  }

  _buildEntry(key, data, etag, prev) {
    const sameEpoch = Boolean(
      prev &&
      (!prev.data?.epoch || !data.epoch || prev.data.epoch === data.epoch),
    );
    let earlierTurns = [];
    let earlierEvents = [];
    let hasMoreTurns = Boolean(data.has_more_turns);
    const firstNew = (data.turns || [])[0] || null;
    if (sameEpoch && prev?.earlierTurns?.length && firstNew) {
      const baseTurnIds = new Set(
        (data.turns || []).map((t) => t?.task_id).filter(Boolean),
      );
      const seen = new Set(baseTurnIds);
      for (const turn of prev.earlierTurns) {
        if (!turn?.task_id || seen.has(turn.task_id)) continue;
        if (!isTurnOlder(turn, firstNew)) continue;
        seen.add(turn.task_id);
        earlierTurns.push(turn);
      }
      if (earlierTurns.length) {
        earlierEvents = mergeEarlierEvents(
          [], prev.earlierEvents || [], baseTurnIds,
        );
        const prevFirstId = prev.data?.turns?.[0]?.task_id;
        if (
          prev.hasMoreTurns === false &&
          prevFirstId &&
          baseTurnIds.has(prevFirstId)
        ) {
          hasMoreTurns = false;
        }
      }
    }
    return {
      threadKey: key,
      etag: typeof etag === 'string' ? etag : '',
      cachedAt: Date.now(),
      data,
      earlierTurns,
      earlierEvents,
      hasMoreTurns,
    };
  }

  _setMemory(key, entry) {
    const bytes = estimateBytes(entry);
    const prev = this._memory.get(key);
    if (prev) {
      this._memoryBytes -= prev.bytes;
      this._memory.delete(key);
    }
    if (!Number.isFinite(bytes) || bytes > this.maxBytes) {
      return null;
    }
    const slot = { entry, bytes };
    this._memory.set(key, slot);
    this._memoryBytes += bytes;
    while (
      this._memory.size > this.maxEntries ||
      (this._memoryBytes > this.maxBytes && this._memory.size > 1)
    ) {
      const oldestKey = this._memory.keys().next().value;
      if (oldestKey === undefined || oldestKey === key) break;
      this._memoryBytes -= this._memory.get(oldestKey).bytes;
      this._memory.delete(oldestKey);
    }
    return this._memory.get(key) || null;
  }

  _getIdb() {
    if (this._idbOverride !== undefined) return this._idbOverride;
    return globalThis.indexedDB;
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
    if (etag) {
      map[key] = etag;
    }
    const keys = Object.keys(map);
    while (keys.length > MAX_ETAG_ENTRIES) {
      const oldest = keys.shift();
      delete map[oldest];
    }
    this._writeEtagMap(map);
  }

  _removeEtag(key) {
    const map = this._readEtagMap();
    if (!(key in map)) return;
    delete map[key];
    this._writeEtagMap(map);
  }

  _readMtimeMap() {
    const storage = this._getStorage();
    if (!storage) return {};
    try {
      const parsed = JSON.parse(storage.getItem(this.mtimeStorageKey) || '{}');
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? parsed
        : {};
    } catch {
      return {};
    }
  }

  _writeMtimeMap(map) {
    try {
      this._getStorage()?.setItem?.(this.mtimeStorageKey, JSON.stringify(map));
    } catch {}
  }

  _setMtime(key, ts) {
    const map = this._readMtimeMap();
    delete map[key];
    map[key] = Number(ts) || Date.now();
    const keys = Object.keys(map);
    while (keys.length > MAX_ETAG_ENTRIES) {
      delete map[keys.shift()];
    }
    this._writeMtimeMap(map);
  }

  _removeMtime(key) {
    const map = this._readMtimeMap();
    if (!(key in map)) return;
    delete map[key];
    this._writeMtimeMap(map);
  }

  _openDb() {
    if (this._dbPromise) return this._dbPromise;
    const idb = this._getIdb();
    if (!idb || typeof idb.open !== 'function') return Promise.resolve(null);
    this._dbPromise = new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => finish(null), this.idbTimeoutMs);
      timer.unref?.();
      const finish = (db) => {
        if (settled) {
          try {
            db?.close?.();
          } catch {}
          return;
        }
        settled = true;
        clearTimeout(timer);
        resolve(db);
      };
      try {
        const req = idb.open(this.dbName, IDB_VERSION);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(IDB_STORE)) {
            db.createObjectStore(IDB_STORE, { keyPath: 'threadKey' });
          }
        };
        req.onsuccess = () => {
          const db = req.result;
          db.onversionchange = () => {
            try {
              db.close();
            } catch {}
            this._dbPromise = null;
          };
          finish(db);
        };
        req.onerror = () => finish(null);
        req.onblocked = () => finish(null);
      } catch {
        finish(null);
      }
    }).then((db) => {
      if (!db) this._dbPromise = null;
      return db;
    });
    return this._dbPromise;
  }

  _runRequest(db, mode, makeRequest) {
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => finish(null), this.idbTimeoutMs);
      timer.unref?.();
      const finish = (val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(val);
      };
      try {
        const tx = db.transaction(IDB_STORE, mode);
        const req = makeRequest(tx.objectStore(IDB_STORE));
        req.onsuccess = () => finish(req.result ?? null);
        req.onerror = () => finish(null);
        tx.onabort = () => finish(null);
        tx.onerror = () => finish(null);
      } catch {
        finish(null);
      }
    });
  }

  _runTransaction(db, work) {
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => finish(), this.idbTimeoutMs);
      timer.unref?.();
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve();
      };
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite');
        tx.oncomplete = () => finish();
        tx.onabort = () => finish();
        tx.onerror = () => finish();
        work(tx.objectStore(IDB_STORE));
      } catch {
        finish();
      }
    });
  }

  _persist(entry, gen, keyGen, bytes = estimateBytes(entry)) {
    if (bytes > this.maxIdbItemBytes) return;
    void this._openDb()
      .then((db) => {
        const key = entry.threadKey;
        if (!db || gen !== this._gen || keyGen !== this._keyGen(key)) return;
        this._setMtime(key, entry.cachedAt);
        return this._runTransaction(db, (store) => {
          store.put(entry);
          const countReq = store.count();
          countReq.onsuccess = () => {
            const excess = (Number(countReq.result) || 0) - this.maxIdbEntries;
            if (excess <= 0) return;
            const keysReq = store.getAllKeys();
            keysReq.onsuccess = () => {
              const mtimes = this._readMtimeMap();
              const keys = Array.isArray(keysReq.result) ? keysReq.result : [];
              const victims = keys
                .map(String)
                .filter((k) => k && k !== key)
                .sort(
                  (a, b) =>
                    (Number(mtimes[a]) || 0) - (Number(mtimes[b]) || 0) ||
                    a.localeCompare(b),
                );
              for (let i = 0; i < excess && i < victims.length; i += 1) {
                store.delete(victims[i]);
                this._removeMtime(victims[i]);
                this._removeEtag(victims[i]);
              }
            };
          };
        });
      })
      .catch(() => {});
  }
}
