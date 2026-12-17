import {
  appendLiveEventToSnapshot,
  mergeSyncIntoSnapshot,
  sessionCache,
  snapshotFromHistory,
} from './session_cache.js';
import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;
const MAX_SSE_RECONNECT_MS = 15000;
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
    cache = sessionCache,
  }) {
    this.fetchImpl = fetchImpl;
    this.eventSourceFactory = eventSourceFactory;
    this.cache = cache;
    this.generation = 0;
    this.threadKey = '';
    this.threadEpoch = '';
    this.taskRev = 0;
    this.lastSeq = 0;
    this.sseSeq = 0;
    this.abortController = null;
    this.source = null;
    this.reconnectTimer = null;
    this.connectTimer = null;
    this.retryFailures = 0;
    this.sseRetryFailures = 0;
    this._loadingCtx = null;
    this._syncSnapshot = null;
    this._syncInFlight = false;
    this._reconnectAfterSync = false;
    this._persistTimer = null;
  }

  _clearConnectTimer() {
    if (this.connectTimer !== null) {
      clearTimeout(this.connectTimer);
      this.connectTimer = null;
    }
  }

  _clearPersistTimer() {
    if (this._persistTimer !== null) {
      clearTimeout(this._persistTimer);
      this._persistTimer = null;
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
    this._loadingShown = false;
    ctx.handlers.onLoadingChange?.(false);
  }

  close({ keepLoading = false } = {}) {
    if (!keepLoading && this._loadingCtx) {
      const pending = this._loadingCtx;
      const shown = this._loadingShown;
      this._loadingCtx = null;
      this._loadingShown = false;
      if (shown) {
        pending.handlers.onLoadingChange?.(false);
      }
    }
    this._flushSnapshotPersist();
    this.generation += 1;
    this.threadKey = '';
    this._syncSnapshot = null;
    this._syncInFlight = false;
    this._reconnectAfterSync = false;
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
  }

  clearCache() {
    this.close();
    this.cache?.clear?.();
  }

  begin(threadKey) {
    this.close({ keepLoading: threadKey === this.threadKey });
    this.threadKey = threadKey;
    this.threadEpoch = '';
    this.taskRev = 0;
    this.lastSeq = 0;
    this.sseSeq = 0;
    this.retryFailures = 0;
    this.sseRetryFailures = 0;
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
  }

  noteEpoch(epoch) {
    const ep = String(epoch || '');
    if (!ep) return;
    if (this.threadEpoch && this.threadEpoch !== ep) {
      this.lastSeq = 0;
    }
    this.threadEpoch = ep;
  }

  noteHistory(data) {
    this.noteEpoch(data?.thread_epoch || data?.threadEpoch || '');
    this.noteSeq(data?.latest_seq || 0);
    for (const ev of data?.events || []) {
      this.noteSeq(ev?.seq);
    }
  }

  _saveSnapshot(tk, snap, { immediate = false } = {}) {
    if (!snap) return;
    snap.threadKey = tk;
    this.cache?.putMemory?.(tk, snap);
    if (immediate) {
      this._clearPersistTimer();
      void this.cache?.put?.(tk, snap);
      return;
    }
    if (this._persistTimer === null) {
      this._persistTimer = setTimeout(() => {
        this._persistTimer = null;
        if (this._syncSnapshot) {
          void this.cache?.put?.(this._syncSnapshot.threadKey, this._syncSnapshot);
        }
      }, SNAPSHOT_PERSIST_MS);
      this._persistTimer?.unref?.();
    }
  }

  _flushSnapshotPersist() {
    if (this._persistTimer !== null) {
      this._clearPersistTimer();
      if (this._syncSnapshot) {
        void this.cache?.put?.(this._syncSnapshot.threadKey, this._syncSnapshot);
      }
    }
  }

  prependEarlier(threadKey, pageData) {
    const snap = this.cache?.getMemory?.(threadKey);
    if (!snap) return;
    const oldest = Number(pageData?.oldest_ordinal ?? pageData?.window_start_ordinal);
    this.cache.putMemory(threadKey, {
      ...snap,
      oldestOrdinal: Number.isFinite(oldest) ? oldest : snap.oldestOrdinal,
      nextBeforeOrdinal: pageData?.next_before_ordinal ?? snap.nextBeforeOrdinal ?? null,
      hasMoreTurns: Boolean(pageData?.has_more_turns),
    });
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    this.retryFailures += 1;
    const exhaustedInitial = (
      this.lastSeq === 0 && this.retryFailures > MAX_HISTORY_RETRIES
    );
    if (exhaustedInitial) {
      this._endLoading(ctx);
      ctx.handlers.onConnState('offline');
      if (this.retryFailures === MAX_HISTORY_RETRIES + 1) {
        ctx.handlers.onError(message + '（将持续自动重连）');
      }
    } else {
      ctx.handlers.onConnState('retry…');
      if (!isRetry) {
        ctx.handlers.onError(message);
      }
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    const backoff = Math.min(this.retryFailures - 1, 5);
    const delay = Math.min(MAX_RETRY_MS, RECONNECT_MS * 2 ** backoff);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (this.lastSeq > 0 && this._syncSnapshot?.threadEpoch) {
        void this.syncHistory(ctx, this._syncSnapshot, true);
        return;
      }
      if (this.lastSeq > 0) {
        this._endLoading(ctx);
        ctx.handlers.onConnState('connecting…');
        this.connect(ctx);
        return;
      }
      void this.openHistory(ctx, true);
    }, delay);
  }

  open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const continuing = Boolean(this._loadingCtx);
    const hasMem = Boolean(this.cache?.getMemory?.(threadKey));
    this._loadingCtx = next;
    if (!continuing) {
      this._loadingShown = !hasMem;
      if (this._loadingShown) {
        handlers.onLoadingChange?.(true);
      }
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

  applyCached(ctx, snap) {
    this.retryFailures = 0;
    this._syncSnapshot = snap;
    this.threadEpoch = snap.threadEpoch || '';
    this.taskRev = Number(snap.taskRev) || 0;
    this.noteSeq(snap.latestSeq || 0);
    for (const ev of snap.events || []) {
      this.noteSeq(ev?.seq);
    }
    if (ctx.handlers.onSnapshot) {
      ctx.handlers.onSnapshot(snap);
    } else {
      ctx.handlers.onHistory?.(snap, { fromCache: true, fromSnapshot: true });
    }
    ctx.handlers.onThreadMeta?.(snap);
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
    ctx.handlers.onConnState?.('');
  }

  async syncHistory(ctx, prevSnap, isRetry) {
    if (!this.isCurrent(ctx) || !this.abortController) {
      return;
    }
    const signal = this.abortController.signal;
    const baseSeq = Number(prevSnap.latestSeq) || 0;
    const sseFloorAtStart = this.sseSeq;
    const query = '/history/sync?thread_epoch=' + encodeURIComponent(prevSnap.threadEpoch || '')
      + '&since_seq=' + String(baseSeq)
      + '&since_task_rev=' + String(Number(prevSnap.taskRev) || 0);
    const req = this._requestTimeout(signal);
    this._syncInFlight = true;
    try {
      const resp = await this.fetchImpl(threadApiUrl(ctx.threadKey, query), {
        signal: req.signal,
        cache: 'no-store',
      });
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (!resp.ok) {
        if (resp.status === 404 || resp.status === 410) {
          this.resubscribeAbort(ctx);
          ctx.handlers.onHistory?.(null, { missing: true, status: resp.status });
          return;
        }
        const msg = '历史同步失败: ' + String(resp.status);
        this.scheduleHistoryRetry(ctx, msg, isRetry);
        return;
      }
      const data = await resp.json();
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.retryFailures = 0;
      if (data?.thread_epoch) {
        this.threadEpoch = String(data.thread_epoch);
      }
      this.taskRev = Math.max(this.taskRev, Number(data?.task_rev) || 0);
      if (data?.epoch_mismatch || data?.reset) {
        this.sseSeq = 0;
        this.noteSeq(data?.latest_seq || 0);
        const snap = snapshotFromHistory(ctx.threadKey, data, 0);
        this._syncSnapshot = snap;
        ctx.handlers.onCacheSave?.(snap);
        this._saveSnapshot(ctx.threadKey, snap, { immediate: true });
        if (ctx.handlers.onSyncReset) {
          ctx.handlers.onSyncReset(data);
        } else {
          ctx.handlers.onHistory?.(data, { revalidate: true });
        }
        if (this.isCurrent(ctx)) {
          this.resubscribe(ctx);
        }
        return;
      }
      this.noteSeq(data?.latest_seq || baseSeq);
      const snap = mergeSyncIntoSnapshot(prevSnap, data, prevSnap.scrollTop);
      this._syncSnapshot = snap;
      ctx.handlers.onCacheSave?.(snap);
      this._saveSnapshot(ctx.threadKey, snap);
      if (data?.unchanged) {
        ctx.handlers.onSyncUnchanged?.(data);
      } else {
        ctx.handlers.onSyncDelta?.(data, {
          baseSeq,
          appliedFloor: this.sseSeq,
          sseFloorAtStart,
          snapshotEvents: snap.events,
        });
      }
      if (this._reconnectAfterSync) {
        this._reconnectAfterSync = false;
        this.resubscribe(ctx);
      }
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if ((aborted && !req.timedOut()) || !this.isCurrent(ctx)) {
        return;
      }
      this.scheduleHistoryRetry(ctx, '历史同步失败，请重试', isRetry);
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

  async openHistory(ctx, isRetry) {
    ctx.handlers.onConnState('connecting…');
    const signal = this.abortController.signal;
    const mem = this.cache?.getMemory?.(ctx.threadKey) || null;
    if (mem) {
      if (this.applyCached(ctx, mem)) {
        await this.syncHistory(ctx, mem, false);
        if (this.isCurrent(ctx)) {
          ctx.handlers.onRevalidateSettled?.();
        }
      }
      return;
    }

    let netSettled = false;
    let usedCache = false;
    let idbSettled = false;
    let idbEntry = null;
    const netReq = this._requestTimeout(signal);
    const netPromise = this.fetchImpl(threadApiUrl(ctx.threadKey, '/history'), {
      signal: netReq.signal,
      cache: 'no-store',
    });
    const idbReady = typeof this.cache?._openDb !== 'function' || !this.cache._dbPromise;
    const idbPromise = !idbReady && this.cache?.get
      ? Promise.resolve(this.cache.get(ctx.threadKey)).catch(() => null)
      : Promise.resolve(null);
    void idbPromise.then((entry) => {
      idbSettled = true;
      idbEntry = entry;
      if (netSettled || usedCache || !entry || !this.isCurrent(ctx)) {
        return;
      }
      usedCache = this.applyCached(ctx, entry);
      if (usedCache) {
        void this.syncHistory(ctx, entry, false).then(() => {
          if (this.isCurrent(ctx)) ctx.handlers.onRevalidateSettled?.();
        });
      }
    });

    const fallbackToCache = async () => {
      if (this.lastSeq > 0 && !this.cache?.getMemory?.(ctx.threadKey)) {
        return false;
      }
      if (usedCache) {
        return true;
      }
      const entry = idbSettled ? idbEntry : await idbPromise;
      if (entry && this.isCurrent(ctx)) {
        usedCache = this.applyCached(ctx, entry);
        if (usedCache) {
          void this.syncHistory(ctx, entry, false).then(() => {
            if (this.isCurrent(ctx)) ctx.handlers.onRevalidateSettled?.();
          });
        }
      }
      return usedCache;
    };

    try {
      const resp = await netPromise;
      netSettled = true;
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (!resp.ok) {
        if (resp.status === 404 || resp.status === 410) {
          this.resubscribeAbort(ctx);
          ctx.handlers.onHistory?.(null, {
            missing: true,
            status: resp.status,
          });
          return;
        }
        if (resp.status >= 500 || resp.status === 429) {
          if (await fallbackToCache()) {
            return;
          }
        } else if (usedCache) {
          return;
        }
        if (!this.isCurrent(ctx)) {
          return;
        }
        const msg = '历史加载失败: ' + String(resp.status);
        this.scheduleHistoryRetry(ctx, msg, isRetry);
        return;
      }
      const data = await resp.json();
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.retryFailures = 0;
      this.sseSeq = 0;
      this.noteHistory(data);
      this.taskRev = Number(data?.task_rev) || 0;
      const snap = snapshotFromHistory(ctx.threadKey, data, 0);
      this._syncSnapshot = snap;
      ctx.handlers.onCacheSave?.(snap);
      this._saveSnapshot(ctx.threadKey, snap, { immediate: true });
      ctx.handlers.onThreadMeta?.(data);
      if (usedCache) {
        if (ctx.handlers.onSyncReset) {
          ctx.handlers.onSyncReset(data);
        } else {
          ctx.handlers.onHistory?.(data, { revalidate: true });
        }
        if (this.isCurrent(ctx)) {
          this.resubscribe(ctx);
        }
        return;
      }
      ctx.handlers.onHistory?.(data);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.connect(ctx);
    } catch (err) {
      netSettled = true;
      const aborted = err?.name === 'AbortError';
      const timedOut = netReq.timedOut();
      if (!this.isCurrent(ctx) || (aborted && !timedOut)) {
        return;
      }
      if (await fallbackToCache()) {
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
      ctx.handlers.onConnState('retry…');
      this.scheduleReconnect(ctx);
    }, SSE_CONNECT_TIMEOUT_MS);
    this.connectTimer?.unref?.();
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        this._clearConnectTimer();
        this.retryFailures = 0;
        this.sseRetryFailures = 0;
        ctx.handlers.onConnState('live');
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
      if (this._syncSnapshot) {
        const next = appendLiveEventToSnapshot(this._syncSnapshot, ev);
        if (next !== this._syncSnapshot) {
          this._syncSnapshot = next;
          this._saveSnapshot(ctx.threadKey, next);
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
        ctx.handlers.onConnState('retry…');
      }
      if (!wasCurrent || !this.isCurrent(ctx)) {
        return;
      }
      // While /history/sync is already revalidating, wait for its fresh
      // thread_epoch before reconnecting instead of firing a blind timer that
      // would hit 409 again with the stale epoch.
      if (this._syncInFlight) {
        this._reconnectAfterSync = true;
        return;
      }
      if (this._syncSnapshot?.threadEpoch) {
        void this.syncHistory(ctx, this._syncSnapshot, true);
      }
      this.scheduleReconnect(ctx);
    };
  }

  scheduleReconnect(ctx) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    const backoff = Math.min(this.sseRetryFailures, 4);
    this.sseRetryFailures += 1;
    const delay = Math.min(MAX_SSE_RECONNECT_MS, RECONNECT_MS * 2 ** backoff);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.isCurrent(ctx) && !this.source && !this._syncInFlight) {
        this.connect(ctx);
      }
    }, delay);
  }
}
