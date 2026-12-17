import { createTransportState, stepTransport } from './connection_state.js';
import {
  appendLiveEventToSnapshot,
  mergeSyncIntoSnapshot,
  snapshotFromHistory,
} from './session_cache.js';
import { HistoryCache, withEarlier } from './history_cache.js';
import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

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
    this.transport = createTransportState();
    this._loadingCtx = null;
  }

  _stepTransport(ctx, event) {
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

  noteHistory(data) {
    this.noteEpoch(data?.epoch);
    const te = String(data?.thread_epoch || data?.threadEpoch || '');
    if (te) this.threadEpoch = te;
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

  scheduleHistoryRetry(ctx, message, isRetry) {
    // Keep the initial loading indicator steady across the first few retries;
    // after that, unblock the feed and keep retrying with capped backoff so
    // the session self-heals once the server recovers.
    const effect = this._stepTransport(ctx, {
      type: 'history_error',
      hasSeq: this.lastSeq > 0,
    });
    if (effect.exhaustedInitial) {
      this._endLoading(ctx);
      if (effect.firstExhausted) {
        ctx.handlers.onError(message + '（将持续自动重连）');
      }
    } else if (!isRetry) {
      ctx.handlers.onError(message);
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      const hasSeq = this.lastSeq > 0;
      this._stepTransport(ctx, { type: 'retry_fire', hasSeq });
      if (hasSeq) {
        this._endLoading(ctx);
        if (!this.source) {
          this.connect(ctx);
        }
        return;
      }
      // Internal history retry: reuse ctx so transport historyFailures and
      // backoff keep advancing instead of being reset by open()/begin().
      void this.openHistory(ctx, true);
    }, effect.retry.delayMs);
  }

  open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const continuing = Boolean(this._loadingCtx);
    const flatSnap = this.cache?.getMemory?.(threadKey);
    const skipSpinner = Boolean(handlers.onSnapshot && flatSnap && !flatSnap.data);
    this._loadingCtx = next;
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

  applyCached(ctx, entry) {
    this._stepTransport(ctx, { type: 'history_ok' });
    const snap = entry?.data || entry;
    this._syncSnapshot = snap;
    this.sseSeq = 0;
    this.noteHistory(snap);
    if (!entry?.data && ctx.handlers.onSnapshot) {
      ctx.handlers.onSnapshot(snap);
    } else {
      const view = entry?.data ? withEarlier(entry) : snap;
      ctx.handlers.onHistory(view, { fromCache: true });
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

  _deliverRevalidated(ctx, data) {
    const prevEpoch = this.epoch;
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
    });
    if (!this.isCurrent(ctx)) {
      return;
    }
    const epochChanged = Boolean(
      data?.epoch && String(data.epoch) !== String(prevEpoch || ''),
    );
    if (epochChanged) {
      // DB epoch flipped while cached SSE was open on the old epoch's seq:
      // drop the old stream and resubscribe at the fresh snapshot watermark.
      this.lastSeq = 0;
      this.epoch = '';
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

  async revalidate(ctx, signal, etag) {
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
      this._deliverRevalidated(ctx, data);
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
    const signal = this.abortController.signal;
    const mem = this.cache?.getMemory?.(ctx.threadKey) || null;
    if (mem) {
      if (this.applyCached(ctx, mem)) {
        await this.revalidate(ctx, signal, mem.etag);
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
      usedCache = this.applyCached(ctx, entry);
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
        usedCache = this.applyCached(ctx, entry);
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
        this._deliverRevalidated(ctx, data);
        return;
      }
      this.noteHistory(data);
      ctx.handlers.onHistory(data);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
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
        resp = await this.fetchHistory(ctx.threadKey, signal, '');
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

  connect(ctx) {
    this._clearConnectTimer();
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
      const effect = this._stepTransport(ctx, { type: 'sse_timeout' });
      this.scheduleReconnect(ctx, effect.retry.delayMs);
    }, SSE_CONNECT_TIMEOUT_MS);
    this.connectTimer?.unref?.();
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        this._clearConnectTimer();
        if (this.reconnectTimer !== null) {
          clearTimeout(this.reconnectTimer);
          this.reconnectTimer = null;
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
      if (!wasCurrent || !this.isCurrent(ctx)) {
        return;
      }
      this.source = null;
      const effect = this._stepTransport(ctx, { type: 'sse_error' });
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
      this.scheduleReconnect(ctx, effect.retry.delayMs);
    };
  }

  scheduleReconnect(ctx, delayMs) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.isCurrent(ctx) && !this.source && !this._syncInFlight) {
        this._stepTransport(ctx, { type: 'retry_fire', hasSeq: true });
        this.connect(ctx);
      }
    }, delayMs);
  }
}
