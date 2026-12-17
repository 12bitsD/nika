import { createTransportState, stepTransport } from './connection_state.js';
import {
  appendLiveEventToSnapshot,
  mergeSyncIntoSnapshot,
  snapshotFromHistory,
} from './session_cache.js';
import { HistoryCache, withEarlier } from './history_cache.js';
import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;
const MAX_SSE_RECONNECT_MS = 15000;
// Per-context guard so retries cannot dispatch concurrent /history fetches;
// requests arriving while in flight coalesce into one rerun after completion.
const inFlightHistoryCtxs = new WeakSet();
const pendingHistoryReruns = new WeakSet();
const MAX_RETRY_MS = 30000;
const MAX_HISTORY_RETRIES = 5;
const HISTORY_TIMEOUT_MS = 15000;
const SSE_CONNECT_TIMEOUT_MS = 15000;
const SNAPSHOT_PERSIST_MS = 300;

function makeContext(session, threadKey, handlers) {
  return Object.freeze({
    threadKey,
    generation: session.begin(threadKey),
    handlers,
  });
}

export class ThreadSession {
  constructor({
    fetchImpl,
    eventSourceFactory,
    cache = new HistoryCache(),
  }) {
    this.fetchImpl = fetchImpl;
    this.eventSourceFactory = eventSourceFactory;
    this.cache = cache;
    this.generation = 0;
    this.threadKey = '';
    this.lastSeq = 0;
    this.sseSeq = 0;
    this.epoch = '';
    this.threadEpoch = '';
    this.taskRev = 0;
    this.abortController = null;
    this._syncSnapshot = null;
    this._syncInFlight = false;
    this._reconnectAfterSync = false;
    this._persistTimer = null;
    this.source = null;
    this.reconnectTimer = null;
    this.connectTimer = null;
    this.retryFailures = 0;
    this.sseRetryFailures = 0;
    this.transport = createTransportState();
    this._loadingCtx = null;
    this._ctx = null;
  }

  _stepTransport(ctx, event) {
    // Transport FSM owns the connection phase/status text; the retry counters
    // below stay authoritative for scheduling intents (history vs SSE).
    const { state, effect } = stepTransport(this.transport, event);
    this.transport = state;
    if (effect.connState != null) {
      ctx?.handlers.onConnState?.(effect.connState);
    }
    return effect;
  }

  _clearConnectTimer() {
    if (this.connectTimer !== null) {
      clearTimeout(this.connectTimer);
      this.connectTimer = null;
    }
  }

  isCurrent(ctx) {
    return (
      ctx.generation === this.generation && ctx.threadKey === this.threadKey
    );
  }

  _endLoading(ctx) {
    if (this._loadingCtx !== ctx) {
      return;
    }
    this._loadingCtx = null;
    ctx.handlers.onLoadingChange?.(false);
  }

  _scheduleSnapshotPersist(tk, snap) {
    if (this._persistTimer === null) {
      this._persistTimer = setTimeout(() => {
        this._persistTimer = null;
        if (this._syncSnapshot) {
          this.cache?.put?.(this._syncSnapshot.threadKey || tk, this._syncSnapshot);
        }
      }, SNAPSHOT_PERSIST_MS);
      this._persistTimer?.unref?.();
    }
  }

  _flushSnapshotPersist() {
    if (this._persistTimer !== null) {
      clearTimeout(this._persistTimer);
      this._persistTimer = null;
      if (this._syncSnapshot?.threadKey) {
        this.cache?.put?.(this._syncSnapshot.threadKey, this._syncSnapshot);
      }
    }
  }

  close({ keepLoading = false } = {}) {
    this._flushSnapshotPersist();
    this._syncSnapshot = null;
    this._syncInFlight = false;
    this._reconnectAfterSync = false;
    if (!keepLoading && this._loadingCtx) {
      const pending = this._loadingCtx;
      this._loadingCtx = null;
      pending.handlers.onLoadingChange?.(false);
    }
    this.generation += 1;
    this.threadKey = '';
    this._ctx = null;
    if (this.abortController) {
      this.abortController.abort();
      this.abortController = null;
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this._clearConnectTimer();
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    this._stepTransport(null, { type: 'close' });
  }

  clearCache() {
    this.close();
    this.cache?.clear?.();
  }

  begin(threadKey) {
    this.close({ keepLoading: threadKey === this.threadKey });
    this.threadKey = threadKey;
    this.lastSeq = 0;
    this.sseSeq = 0;
    this.epoch = '';
    this.retryFailures = 0;
    this.sseRetryFailures = 0;
    this.threadEpoch = '';
    this.taskRev = 0;
    this._stepTransport(null, { type: 'open' });
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
  }

  noteEpoch(epoch) {
    const ep = String(epoch || '');
    if (!ep) return;
    if (this.epoch && this.epoch !== ep) {
      this.lastSeq = 0;
    }
    this.epoch = ep;
  }

  noteThreadEpoch(threadEpoch) {
    const te = String(threadEpoch || '');
    if (te) {
      this.threadEpoch = te;
    }
  }

  noteHistory(data) {
    this.noteEpoch(data?.epoch);
    this.noteThreadEpoch(data?.thread_epoch || data?.threadEpoch);
    const tr = Number(data?.task_rev ?? data?.taskRev);
    if (Number.isFinite(tr) && tr > 0) this.taskRev = Math.max(this.taskRev, tr);
    this.noteSeq(data?.latest_seq || 0);
    for (const ev of data?.events || []) {
      this.noteSeq(ev?.seq);
    }
  }

  prependEarlier(threadKey, pageData, byteHint = 0) {
    this.cache?.prependEarlier?.(threadKey, pageData, byteHint);
  }

  _backoffDelay() {
    const backoff = Math.min(Math.max(this.retryFailures - 1, 0), 3);
    return Math.min(15000, RECONNECT_MS * 2 ** backoff);
  }

  _isHistoryStale(ctx) {
    return Boolean(ctx.handlers.isHistoryStale?.());
  }

  isHistoryStale() {
    return Boolean(
      this._ctx && this.isCurrent(this._ctx) && this._isHistoryStale(this._ctx),
    );
  }

  _scheduleRetry(ctx, delay, kind = 'sse') {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      // Re-fetch /history on explicit revalidation, cold-open history retries,
      // or while the last applied /history epoch is behind threadStore.epoch
      // (even if a plain SSE reconnect grabbed this slot while openHistory flew).
      const needHistory =
        kind === 'revalidate'
        || (kind === 'history-retry' && (this.lastSeq === 0 || this._isHistoryStale(ctx)))
        || (this.retryFailures <= MAX_HISTORY_RETRIES && this._isHistoryStale(ctx));
      if (needHistory) {
        void this.openHistory(ctx, true);
      } else if (!this.source) {
        this._endLoading(ctx);
        if (this._syncInFlight) {
          // A /history/sync delta is still in flight: resubscribe from its
          // `finally` instead of racing a second SSE stream.
          this._reconnectAfterSync = true;
          return;
        }
        this._stepTransport(ctx, { type: 'retry_fire', hasSeq: true });
        this.connect(ctx);
      }
    }, delay);
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    // Keep the initial loading indicator steady across the first few retries;
    // after that, unblock the feed. Cold offline keeps retrying forever;
    // already-loaded / stale revalidation shares the bounded retryFailures
    // budget (<= MAX_HISTORY_RETRIES) and relies on SSE reconnect or the
    // low-frequency activity poll to restart the cycle.
    this.retryFailures += 1;
    const retryingRevalidation = (
      this.lastSeq > 0 || this._isHistoryStale(ctx)
    );
    const exhaustedInitial = (
      this.lastSeq === 0 && this.retryFailures > MAX_HISTORY_RETRIES
    );
    const exhaustedBounded = (
      retryingRevalidation && this.retryFailures > MAX_HISTORY_RETRIES
    );
    // A live SSE stream is not a disconnect: pass hasSeq so the transport
    // keeps phase=retry instead of reporting offline while chunks still flow.
    this._stepTransport(ctx, {
      type: 'history_error',
      hasSeq: this.lastSeq > 0 || Boolean(this.source),
    });
    if (exhaustedInitial || exhaustedBounded) {
      this._endLoading(ctx);
      if (this.retryFailures === MAX_HISTORY_RETRIES + 1) {
        ctx.handlers.onError(
          message + (exhaustedBounded ? '（等待自动恢复）' : '（将持续自动重连）'),
        );
      }
    } else if (!isRetry) {
      ctx.handlers.onError(message);
    }
    if (exhaustedBounded) {
      return;
    }
    const backoff = Math.min(Math.max(this.retryFailures - 1, 0), 5);
    const delay = Math.min(MAX_RETRY_MS, RECONNECT_MS * 2 ** backoff);
    this._scheduleRetry(ctx, delay, 'history-retry');
  }

  open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const continuing = Boolean(this._loadingCtx);
    const flatSnap = this.cache?.getMemory?.(threadKey);
    const skipSpinner = Boolean(handlers.onSnapshot && flatSnap && !flatSnap.data);
    this._loadingCtx = next;
    this._ctx = next;
    if (!continuing && !skipSpinner) {
      handlers.onLoadingChange?.(true);
    }
    return this.openHistory(next, false);
  }

  _requestTimeout(signal, ms = HISTORY_TIMEOUT_MS) {
    const reqAbort = new AbortController();
    const state = { timedOut: false };
    const onSessionAbort = () => reqAbort.abort();
    if (signal?.aborted) {
      reqAbort.abort();
    } else {
      signal?.addEventListener('abort', onSessionAbort, { once: true });
    }
    const timeoutId = setTimeout(() => {
      state.timedOut = true;
      reqAbort.abort();
    }, ms);
    timeoutId?.unref?.();
    return {
      signal: reqAbort.signal,
      timedOut: () => state.timedOut,
      dispose: () => {
        clearTimeout(timeoutId);
        signal?.removeEventListener('abort', onSessionAbort);
      },
    };
  }

  fetchHistory(threadKey, signal, etag = '') {
    const opt = { signal, cache: 'no-store' };
    if (etag) {
      opt.headers = { 'If-None-Match': etag };
    }
    return this.fetchImpl(threadApiUrl(threadKey, '/history'), opt);
  }

  applyCached(ctx, entry, requestBaseSeq = 0) {
    // A cache hit is not a network success: never clear retryFailures here, or
    // a retired-epoch cache entry would reset backoff on every revalidation.
    this._stepTransport(ctx, { type: 'history_ok' });
    const snap = entry?.data || entry;
    this._syncSnapshot = snap;
    this.sseSeq = 0;
    this.noteHistory(snap);
    if (!entry?.data && ctx.handlers.onSnapshot) {
      ctx.handlers.onSnapshot(snap);
    } else {
      const view = entry?.data ? withEarlier(entry) : snap;
      ctx.handlers.onHistory(view, { fromCache: true }, requestBaseSeq);
    }
    if (!this.isCurrent(ctx)) {
      return false;
    }
    this._endLoading(ctx);
    this.connect(ctx);
    return true;
  }

  resubscribe(ctx) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this._clearConnectTimer();
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    if (this.isCurrent(ctx)) {
      this.connect(ctx);
    }
  }

  _deliverRevalidated(ctx, data, requestBaseSeq = 0) {
    const prevEpoch = this.epoch;
    const prevThreadEpoch = this.threadEpoch;
    const entry = this.cache?.getMemory?.(ctx.threadKey) || null;
    const sameEpoch = Boolean(
      entry
      && (!entry.data?.epoch || !data?.epoch || entry.data.epoch === data.epoch),
    );
    const view = sameEpoch && entry ? withEarlier({ ...entry, data }) : data;
    ctx.handlers.onHistory(view, {
      revalidate: true,
      hasMoreTurns: entry
        ? entry.hasMoreTurns
        : Boolean(data?.has_more_turns),
    }, requestBaseSeq);
    if (!this.isCurrent(ctx)) {
      return;
    }
    const epochChanged = Boolean(
      data?.epoch && String(data.epoch) !== String(prevEpoch || ''),
    );
    // An external `/rewind` rotates the thread epoch without touching the DB
    // epoch; the reset feed only renders up to the snapshot head, so the old
    // stream must be replaced to replay whatever arrived after it.
    const threadEpochChanged = Boolean(
      data?.thread_epoch
      && String(data.thread_epoch) !== String(prevThreadEpoch || ''),
    );
    if (epochChanged || threadEpochChanged) {
      // Drop the old stream and resubscribe at the fresh snapshot watermark.
      this.lastSeq = 0;
      if (epochChanged) {
        this.epoch = '';
      }
      this.noteHistory(data);
      this.resubscribe(ctx);
    }
  }

  async _syncDelta(ctx, signal, entry, snap) {
    const tk = ctx.threadKey;
    const baseSeq = Number(snap.latestSeq ?? snap.latest_seq) || 0;
    const taskRev = Number(snap.taskRev ?? snap.task_rev) || 0;
    const ep = String(snap.threadEpoch || snap.thread_epoch || '');
    const sseFloorAtStart = this.sseSeq;
    const query = '/history/sync?thread_epoch=' + encodeURIComponent(ep)
      + '&since_seq=' + String(baseSeq)
      + '&since_task_rev=' + String(taskRev);
    const req = this._requestTimeout(signal);
    this._syncInFlight = true;
    try {
      let resp;
      try {
        resp = await this.fetchImpl(threadApiUrl(tk, query), {
          signal: req.signal,
          cache: 'no-store',
        });
      } catch {
        return;
      }
      if (!this.isCurrent(ctx)) return;
      if (!resp.ok) {
        if (resp.status === 404 || resp.status === 410) {
          this.resubscribeAbort(ctx);
          this.cache?.invalidate?.(tk);
          this.cache?.remove?.(tk);
          ctx.handlers.onHistory(null, { missing: true, status: resp.status });
        }
        return;
      }
      let data;
      try {
        data = await resp.json();
      } catch {
        return;
      }
      if (!this.isCurrent(ctx)) return;
      this._stepTransport(ctx, { type: 'history_ok' });
      if (data?.epoch) this.noteEpoch(data.epoch);
      if (data?.thread_epoch) this.threadEpoch = String(data.thread_epoch);
      if (data?.task_rev) this.taskRev = Math.max(this.taskRev, Number(data.task_rev) || 0);
      if (data?.epoch_mismatch || data?.reset) {
        this.sseSeq = 0;
        this.lastSeq = Number(data?.latest_seq) || 0;
        this.epoch = String(data?.epoch || '');
        const nextSnap = snapshotFromHistory(tk, data, 0);
        this._syncSnapshot = nextSnap;
        ctx.handlers.onCacheSave?.(nextSnap);
        if (entry?.data) {
          this.cache.put(tk, nextSnap, '');
        } else {
          this.cache.putMemory?.(tk, nextSnap);
          void this.cache.put?.(tk, nextSnap);
        }
        ctx.handlers.onThreadMeta?.(nextSnap);
        if (ctx.handlers.onSyncReset) {
          ctx.handlers.onSyncReset(nextSnap);
        } else {
          ctx.handlers.onHistory(nextSnap, { revalidate: true });
        }
        if (this.isCurrent(ctx)) {
          this.resubscribe(ctx);
        }
        return;
      }
      this.noteSeq(data?.latest_seq || baseSeq);
      const nextSnap = mergeSyncIntoSnapshot(snap, data, snap.scrollTop || 0);
      nextSnap.threadKey = tk;
      this._syncSnapshot = nextSnap;
      ctx.handlers.onCacheSave?.(nextSnap);
      if (entry?.data) {
        // Preserve ETag + earlier pages on incremental delta updates.
        this.cache.put(tk, nextSnap, entry.etag || '');
      } else {
        this.cache.putMemory?.(tk, nextSnap);
        void this.cache.put?.(tk, nextSnap);
      }
      if (data?.unchanged) {
        ctx.handlers.onSyncUnchanged?.(data);
      } else {
        ctx.handlers.onSyncDelta?.(data, {
          baseSeq,
          appliedFloor: this.sseSeq,
          sseFloorAtStart,
          snapshotEvents: nextSnap.events,
        });
      }
    } finally {
      req.dispose();
      if (this.isCurrent(ctx)) {
        this._syncInFlight = false;
        if (this._reconnectAfterSync) {
          this._reconnectAfterSync = false;
          this.resubscribe(ctx);
        }
      }
    }
  }

  async revalidate(ctx, signal, etag, requestBaseSeq = 0) {
    const memEntry = this.cache?.getMemory?.(ctx.threadKey) || null;
    const snapData = memEntry?.data || memEntry;
    if (snapData && (snapData.thread_epoch || snapData.threadEpoch)) {
      try {
        await this._syncDelta(ctx, signal, memEntry, snapData);
      } finally {
        if (this.isCurrent(ctx)) {
          ctx.handlers.onRevalidateSettled?.();
        }
      }
      return;
    }
    try {
      let resp;
      const req = this._requestTimeout(signal);
      try {
        resp = await this.fetchHistory(ctx.threadKey, req.signal, etag);
      } catch {
        // Keep cached view + SSE reconnect on transient failure.
        return;
      } finally {
        req.dispose();
      }
      if (!this.isCurrent(ctx) || resp.status === 304) {
        return;
      }
      if (!resp.ok) {
        if (resp.status === 404 || resp.status === 410) {
          this.resubscribeAbort(ctx);
          this.cache?.invalidate?.(ctx.threadKey);
          ctx.handlers.onHistory(null, {
            missing: true,
            status: resp.status,
          });
        } else if (this.isCurrent(ctx) && this._isHistoryStale(ctx)) {
          this.scheduleHistoryRetry(
            ctx,
            '历史加载失败: ' + String(resp.status),
            true,
          );
        }
        return;
      }
      const nextEtag = resp.headers?.get?.('etag') || '';
      let data;
      try {
        data = await resp.json();
      } catch {
        return;
      }
      if (!this.isCurrent(ctx)) {
        return;
      }
      const byteHint = Number(resp.headers?.get?.('content-length')) || 0;
      this._syncSnapshot = data;
      this.sseSeq = 0;
      this.cache.put(ctx.threadKey, data, nextEtag, byteHint);
      ctx.handlers.onThreadMeta?.(data);
      this._deliverRevalidated(ctx, data, requestBaseSeq);
    } finally {
      if (this.isCurrent(ctx)) {
        ctx.handlers.onRevalidateSettled?.();
      }
    }
  }

  resubscribeAbort(ctx) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this._clearConnectTimer();
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    this._stepTransport(ctx, { type: 'missing' });
  }

  async openHistory(ctx, isRetry) {
    if (inFlightHistoryCtxs.has(ctx)) {
      pendingHistoryReruns.add(ctx);
      return;
    }
    inFlightHistoryCtxs.add(ctx);
    try {
      return await this._openHistory(ctx, isRetry);
    } finally {
      inFlightHistoryCtxs.delete(ctx);
      if (pendingHistoryReruns.has(ctx)) {
        pendingHistoryReruns.delete(ctx);
        if (
          this.isCurrent(ctx)
          && this._isHistoryStale(ctx)
          && this.reconnectTimer === null
        ) {
          // Respect backoff: reuse any already-armed retry timer; only arm a
          // fresh backoff retry when none is pending. Successful refreshes
          // (not stale) drop the coalesced rerun entirely.
          this.revalidateHistory(ctx);
          if (
            this.reconnectTimer === null
            && this.retryFailures > MAX_HISTORY_RETRIES
            && !this.source
          ) {
            // Budget exhausted while no SSE stream is open: surface offline;
            // the activity poll / SSE reconnect restarts revalidation.
            this._stepTransport(ctx, { type: 'history_error', hasSeq: false });
          }
        }
      }
    }
  }

  async _openHistory(ctx, isRetry) {
    const requestBaseSeq = Number(ctx.handlers.requestBaseSeq?.())
      || Number(this.lastSeq) || 0;
    // Snapshot the cursor right after a cache render (before the network
    // response is awaited); SSE may legitimately advance views afterwards.
    let cacheBaseSeq = 0;
    const snapshotCacheBaseSeq = () => {
      cacheBaseSeq = Math.max(
        requestBaseSeq,
        Number(ctx.handlers.requestBaseSeq?.()) || 0,
        Number(this.lastSeq) || 0,
      );
      return cacheBaseSeq;
    };
    // Loading history is not a disconnect: no connState is emitted here, so a
    // live session never degrades while a slow /history is in flight.
    const signal = this.abortController.signal;
    const mem = this.cache?.getMemory?.(ctx.threadKey) || null;
    if (mem) {
      if (this.applyCached(ctx, mem, requestBaseSeq)) {
        // Cache render advances the applied cursor (e.g. cold open from E1
        // cache at 500): snapshot it before the revalidate fetch starts.
        const revalBaseSeq = snapshotCacheBaseSeq();
        await this.revalidate(ctx, signal, mem.etag, revalBaseSeq);
      }
      return;
    }

    let netSettled = false;
    let usedCache = false;
    let idbSettled = false;
    let idbEntry = null;
    // Seed the initial request with the synchronous localStorage ETag hint so
    // an unchanged F5 warm reload gets a 0-byte 304 instead of re-downloading.
    const hintEtag = this.cache?.getEtag?.(ctx.threadKey) || '';
    const netReq = this._requestTimeout(signal);
    const netPromise = this.fetchHistory(ctx.threadKey, netReq.signal, hintEtag);
    const idbReady = typeof this.cache?._getIdb !== 'function' || Boolean(this.cache._getIdb());
    const idbPromise = this.cache?.get && idbReady
      ? Promise.resolve(this.cache.get(ctx.threadKey)).catch(() => null)
      : Promise.resolve(null);
    void idbPromise.then((entry) => {
      idbSettled = true;
      idbEntry = entry;
      if (netSettled || usedCache || !entry || !this.isCurrent(ctx)) {
        return;
      }
      usedCache = this.applyCached(ctx, entry, requestBaseSeq);
      if (usedCache) snapshotCacheBaseSeq();
    });

    const settleCatchUp = () => {
      if (usedCache && this.isCurrent(ctx)) {
        ctx.handlers.onRevalidateSettled?.();
      }
    };
    const fallbackToCache = async (expectedEtag = '') => {
      if (this.lastSeq > 0 && !expectedEtag && !this.cache?.getMemory?.(ctx.threadKey)) {
        // An active session with a known SSE watermark reconnects via
        // scheduleHistoryRetry -> connect() directly; don't stall on IDB.
        return false;
      }
      if (usedCache) {
        return !expectedEtag || idbEntry?.etag === expectedEtag;
      }
      const entry = idbSettled ? idbEntry : await idbPromise;
      if (expectedEtag && entry?.etag !== expectedEtag) {
        return false;
      }
      if (entry && this.isCurrent(ctx)) {
        usedCache = this.applyCached(ctx, entry, requestBaseSeq);
        if (usedCache) snapshotCacheBaseSeq();
      }
      return usedCache;
    };

    const applyFresh = async (resp) => {
      const etag = resp.headers?.get?.('etag') || '';
      const byteHint = Number(resp.headers?.get?.('content-length')) || 0;
      const data = await resp.json();
      if (!this.isCurrent(ctx)) {
        return;
      }
      this._stepTransport(ctx, { type: 'history_ok' });
      this._syncSnapshot = data;
      if (data?.thread_epoch) {
        ctx.handlers.onCacheSave?.(data);
      }
      this.cache?.put?.(ctx.threadKey, data, etag, byteHint);
      ctx.handlers.onThreadMeta?.(data);
      if (usedCache) {
        this._deliverRevalidated(ctx, data, cacheBaseSeq);
        return;
      }
      this.noteHistory(data);
      ctx.handlers.onHistory(data, undefined, requestBaseSeq);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (this.reconnectTimer === null && !this._isHistoryStale(ctx)) {
        this.retryFailures = 0;
      }
      this.connect(ctx);
    };

    try {
      let resp = await netPromise;
      netSettled = true;
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (resp.status === 304) {
        if (await fallbackToCache(hintEtag)) {
          settleCatchUp();
          return;
        }
        if (!this.isCurrent(ctx)) {
          return;
        }
        // 304 without an IDB body (evicted / cleared): retry once without INM.
        const retryReq = this._requestTimeout(signal);
        try {
          resp = await this.fetchHistory(ctx.threadKey, retryReq.signal, '');
        } finally {
          retryReq.dispose();
        }
        if (!this.isCurrent(ctx)) {
          return;
        }
      }
      if (!resp.ok) {
        if (resp.status === 404 || resp.status === 410) {
          this.resubscribeAbort(ctx);
          this.cache?.invalidate?.(ctx.threadKey);
          ctx.handlers.onHistory(null, {
            missing: true,
            status: resp.status,
          });
          return;
        }
        if (resp.status >= 500 || resp.status === 429) {
          if (await fallbackToCache()) {
            settleCatchUp();
            return;
          }
        } else if (usedCache) {
          settleCatchUp();
        }
        if (!this.isCurrent(ctx)) {
          return;
        }
        const msg = '历史加载失败: ' + String(resp.status);
        this.scheduleHistoryRetry(ctx, msg, isRetry);
        return;
      }
      await applyFresh(resp);
      settleCatchUp();
    } catch (err) {
      netSettled = true;
      const aborted = err?.name === 'AbortError';
      const timedOut = netReq.timedOut();
      if (!this.isCurrent(ctx) || (aborted && !timedOut)) {
        return;
      }
      if (await fallbackToCache()) {
        settleCatchUp();
        return;
      }
      if (!this.isCurrent(ctx)) {
        return;
      }
      console.error('[nika] history load failed', err);
      this.scheduleHistoryRetry(
        ctx,
        timedOut ? '历史加载超时，请重试' : '历史加载失败，请重试',
        isRetry,
      );
    } finally {
      netReq.dispose();
    }
  }

  revalidateHistory(ctx = this._ctx) {
    if (!ctx || ctx !== this._ctx) {
      ctx = this._ctx;
    }
    if (
      !ctx
      || !this.isCurrent(ctx)
      || this.reconnectTimer !== null
      || this.retryFailures > MAX_HISTORY_RETRIES
    ) {
      return;
    }
    this.retryFailures += 1;
    if (this.retryFailures > MAX_HISTORY_RETRIES) {
      return;
    }
    this._scheduleRetry(ctx, this._backoffDelay(), 'revalidate');
  }

  connect(ctx) {
    this._clearConnectTimer();
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    let path = '/events?after_seq=' + this.lastSeq;
    if (this.threadEpoch) {
      const ep = encodeURIComponent(this.threadEpoch);
      path += '&epoch=' + ep + '&thread_epoch=' + ep;
    }
    const source = this.eventSourceFactory(threadApiUrl(ctx.threadKey, path));
    this.source = source;
    this.connectTimer = setTimeout(() => {
      this.connectTimer = null;
      if (!this.isCurrent(ctx) || source !== this.source) {
        return;
      }
      source.close();
      this.source = null;
      this._stepTransport(ctx, { type: 'sse_timeout' });
      this.scheduleReconnect(ctx);
    }, SSE_CONNECT_TIMEOUT_MS);
    this.connectTimer?.unref?.();
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        this._clearConnectTimer();
        this.sseRetryFailures = 0;
        if (this.reconnectTimer === null && !this._isHistoryStale(ctx)) {
          this.retryFailures = 0;
        }
        this._stepTransport(ctx, { type: 'sse_open' });
      }
    };
    source.onmessage = (event) => {
      const stale = !this.isCurrent(ctx) || source !== this.source;
      if (stale) {
        return;
      }
      const ev = JSON.parse(event.data);
      if (!shouldAcceptSseSeq(this.lastSeq, ev.seq)) {
        return;
      }
      const seq = Number(ev.seq);
      this.lastSeq = seq;
      this.sseSeq = Math.max(this.sseSeq, seq);
      if (this._syncSnapshot && this.threadEpoch) {
        const next = appendLiveEventToSnapshot(this._syncSnapshot, ev);
        if (next !== this._syncSnapshot) {
          next.threadKey = ctx.threadKey;
          this._syncSnapshot = next;
          const mem = this.cache?.getMemory?.(ctx.threadKey);
          if (mem && !mem.data) {
            this.cache.putMemory?.(ctx.threadKey, next);
          }
          this._scheduleSnapshotPersist(ctx.threadKey, next);
        }
      }
      ctx.handlers.onEvent(ev);
    };
    source.onerror = () => {
      const wasCurrent = source === this.source;
      this._clearConnectTimer();
      source.close();
      if (wasCurrent) {
        this.source = null;
        this._stepTransport(ctx, { type: 'sse_error' });
      }
      if (!wasCurrent || !this.isCurrent(ctx)) {
        return;
      }
      if (this._syncInFlight) {
        this._reconnectAfterSync = true;
        return;
      }
      if (this._syncSnapshot && this.threadEpoch && this.abortController) {
        const entry = this.cache?.getMemory?.(ctx.threadKey) || null;
        if (entry) {
          void this._syncDelta(
            ctx, this.abortController.signal, entry, this._syncSnapshot,
          );
        }
      }
      this.scheduleReconnect(ctx);
    };
  }

  scheduleReconnect(ctx) {
    if (this.reconnectTimer !== null) {
      // Reuse the in-flight history revalidation/retry timer.
      return;
    }
    // A fresh SSE reconnect cycle opens one new bounded revalidation window
    // when the last applied /history epoch is still behind, so slow rolling
    // restarts (>35s) still self-heal once the server catches up.
    if (this._isHistoryStale(ctx) && this.retryFailures > MAX_HISTORY_RETRIES) {
      this.retryFailures = 0;
    }
    const backoff = Math.min(this.sseRetryFailures, 4);
    this.sseRetryFailures += 1;
    const delay = Math.min(MAX_SSE_RECONNECT_MS, RECONNECT_MS * 2 ** backoff);
    this._scheduleRetry(ctx, delay);
  }
}
