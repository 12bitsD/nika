import {
  appendLiveEventToSnapshot,
  mergeSyncIntoSnapshot,
  sessionCache,
  snapshotFromHistory,
} from './session_cache.js';
import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;
const MAX_RECONNECT_MS = 30000;
const MAX_HISTORY_RETRIES = 5;

function makeContext(session, threadKey, handlers) {
  return Object.freeze({
    threadKey,
    generation: session.begin(threadKey),
    handlers,
  });
}

export class ThreadSession {
  constructor({ fetchImpl, eventSourceFactory, cache = sessionCache }) {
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
    this.retryFailures = 0;
    this.sseFailures = 0;
    this._loadingCtx = null;
    this._syncSnapshot = null;
    this._retryKind = 'cold';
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

  close({ keepLoading = false } = {}) {
    if (!keepLoading && this._loadingCtx) {
      const pending = this._loadingCtx;
      this._loadingCtx = null;
      pending.handlers.onLoadingChange?.(false);
    }
    this.generation += 1;
    this.threadKey = '';
    this.threadEpoch = '';
    this.taskRev = 0;
    this._syncSnapshot = null;
    if (this.abortController) {
      this.abortController.abort();
      this.abortController = null;
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
  }

  begin(threadKey) {
    this.close({ keepLoading: threadKey === this.threadKey });
    this.threadKey = threadKey;
    this.lastSeq = 0;
    this.sseSeq = 0;
    this.retryFailures = 0;
    this.sseFailures = 0;
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
  }

  _saveSnapshot(tk, snap) {
    if (!snap) return;
    this.cache?.putMemory(tk, snap);
    void this.cache?.put(tk, snap);
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    this.retryFailures += 1;
    if (this._retryKind === 'cold' && this.lastSeq === 0 && this.retryFailures > MAX_HISTORY_RETRIES) {
      this._endLoading(ctx);
      ctx.handlers.onConnState('连接失败');
      ctx.handlers.onError(message + '（已停止自动重试，可重新打开会话重试）');
      return;
    }
    ctx.handlers.onConnState('retry…');
    if (!isRetry) {
      ctx.handlers.onError(message);
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    const backoff = Math.min(this.retryFailures - 1, 3);
    const delay = RECONNECT_MS * 2 ** backoff;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (this._retryKind === 'sync' && this._syncSnapshot) {
        void this.syncHistory(ctx, this._syncSnapshot, true);
        return;
      }
      if (this.lastSeq > 0) {
        ctx.handlers.onConnState('connecting…');
        this.connect(ctx);
        return;
      }
      void this.openHistory(ctx, true);
    }, delay);
  }

  async open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const cached = this.cache?.getMemory(threadKey) || null;
    if (cached && cached.threadEpoch && cached.latestSeq > 0) {
      this._loadingCtx = next;
      this.threadEpoch = cached.threadEpoch;
      this.taskRev = Number(cached.taskRev) || 0;
      this.noteSeq(cached.latestSeq);
      this._syncSnapshot = cached;
      this._retryKind = 'sync';
      handlers.onSnapshot?.(cached);
      this._endLoading(next);
      this.connect(next);
      return this.syncHistory(next, cached, false);
    }
    const continuing = Boolean(this._loadingCtx);
    this._loadingCtx = next;
    if (!continuing) {
      handlers.onLoadingChange?.(true);
    }
    // Warm IndexedDB snapshot (if any) avoids a cold full /history fetch; a
    // miss falls straight through to cold history without waiting on SSE seq=0.
    const persisted = this.cache?.idbFactory
      ? await this.cache.get(threadKey)
      : null;
    if (!this.isCurrent(next)) {
      return;
    }
    if (persisted && persisted.threadEpoch && persisted.latestSeq > 0) {
      this.threadEpoch = persisted.threadEpoch;
      this.taskRev = Number(persisted.taskRev) || 0;
      this.noteSeq(persisted.latestSeq);
      this._syncSnapshot = persisted;
      this._retryKind = 'sync';
      handlers.onSnapshot?.(persisted);
      this._endLoading(next);
      this.connect(next);
      return this.syncHistory(next, persisted, false);
    }
    return this.openHistory(next, false);
  }

  async syncHistory(ctx, prevSnap, isRetry) {
    ctx.handlers.onConnState('connecting…');
    const signal = this.abortController.signal;
    const baseSeq = Number(prevSnap.latestSeq) || 0;
    const sseFloorAtStart = this.sseSeq;
    const query = '/history/sync?thread_epoch=' + encodeURIComponent(prevSnap.threadEpoch || '')
      + '&since_seq=' + String(baseSeq)
      + '&since_task_rev=' + String(Number(prevSnap.taskRev) || 0);
    try {
      const resp = await this.fetchImpl(threadApiUrl(ctx.threadKey, query), { signal });
      if (!this.isCurrent(ctx)) return;
      if (!resp.ok) {
        this._retryKind = 'sync';
        this.scheduleHistoryRetry(ctx, '增量同步失败: ' + String(resp.status), isRetry);
        return;
      }
      const data = await resp.json();
      if (!this.isCurrent(ctx)) return;
      this.retryFailures = 0;
      if (data?.epoch_mismatch || data?.reset) {
        // Server returns the full tail snapshot in the same response: apply it
        // once and reconnect SSE at the new epoch watermark (no refetch loop).
        this.threadEpoch = String(data.thread_epoch || '');
        this.taskRev = Number(data.task_rev) || 0;
        this.lastSeq = Number(data.latest_seq) || 0;
        this._retryKind = 'cold';
        const snap = snapshotFromHistory(ctx.threadKey, data, 0);
        this._syncSnapshot = snap;
        if (this.source) {
          const old = this.source;
          this.source = null;
          old.close();
        }
        ctx.handlers.onHistory?.(data);
        this._endLoading(ctx);
        this.connect(ctx);
        this._saveSnapshot(ctx.threadKey, snap);
        ctx.handlers.onCacheSave?.(snap);
        return;
      }
      this.noteSeq(data?.latest_seq || baseSeq);
      this.taskRev = Math.max(this.taskRev, Number(data?.task_rev) || 0);
      const snap = mergeSyncIntoSnapshot(prevSnap, data, prevSnap.scrollTop);
      snap.threadKey = ctx.threadKey;
      this._syncSnapshot = snap;
      if (data?.unchanged) {
        ctx.handlers.onSyncUnchanged?.(data);
      } else {
        ctx.handlers.onSyncDelta?.(data, {
          baseSeq,
          appliedFloor: this.sseSeq,
          sseFloorAtStart,
        });
      }
      this._saveSnapshot(ctx.threadKey, snap);
      ctx.handlers.onCacheSave?.(snap);
    } catch (err) {
      if (err?.name === 'AbortError' || !this.isCurrent(ctx)) return;
      this._retryKind = 'sync';
      this.scheduleHistoryRetry(ctx, '增量同步失败，后台重试中', isRetry);
    }
  }

  async openHistory(ctx, isRetry) {
    this._retryKind = 'cold';
    ctx.handlers.onConnState('connecting…');
    const signal = this.abortController.signal;
    try {
      const resp = await this.fetchImpl(
        threadApiUrl(ctx.threadKey, '/history'),
        { signal },
      );
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (!resp.ok) {
        const msg = '历史加载失败: ' + String(resp.status);
        this.scheduleHistoryRetry(ctx, msg, isRetry);
        return;
      }
      const data = await resp.json();
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.threadEpoch = String(data?.thread_epoch || '');
      this.taskRev = Number(data?.task_rev) || 0;
      this.noteSeq(data.latest_seq || 0);
      for (const ev of data.events || []) {
        this.noteSeq(ev.seq);
      }
      // Open SSE as soon as the watermark is known, before synchronous DOM
      // rendering blocks the main thread; seq watermark deduplicates overlap.
      this.retryFailures = 0;
      this.connect(ctx);
      ctx.handlers.onHistory(data);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
      }
      const snap = snapshotFromHistory(ctx.threadKey, data, 0);
      this._syncSnapshot = snap;
      this._saveSnapshot(ctx.threadKey, snap);
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if (aborted || !this.isCurrent(ctx)) {
        return;
      }
      console.error('[nika] history load failed', err);
      this.scheduleHistoryRetry(ctx, '历史加载失败，请重试', isRetry);
    }
  }

  connect(ctx) {
    if (this.source) {
      return;
    }
    let path = '/events?after_seq=' + this.lastSeq;
    if (this.threadEpoch) {
      const ep = encodeURIComponent(this.threadEpoch);
      path += '&epoch=' + ep + '&thread_epoch=' + ep;
    }
    const source = this.eventSourceFactory(threadApiUrl(ctx.threadKey, path));
    this.source = source;
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        this.sseFailures = 0;
        this.retryFailures = 0;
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
          next.threadKey = ctx.threadKey;
          this._syncSnapshot = next;
          this.cache?.putMemory(ctx.threadKey, next);
        }
      }
      ctx.handlers.onEvent(ev);
    };
    source.onerror = () => {
      const wasCurrent = source === this.source;
      source.close();
      if (wasCurrent) {
        this.source = null;
        this.sseFailures += 1;
        ctx.handlers.onConnState('retry…');
      }
      if (!wasCurrent || !this.isCurrent(ctx)) {
        return;
      }
      // Revalidate the per-thread cursor before replaying SSE: if the card was
      // purged/rewound while disconnected, /history/sync resets the snapshot and
      // reconnects at the new watermark instead of silently missing new events.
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
    this.sseFailures = Math.max(1, this.sseFailures);
    const delay = Math.min(
      MAX_RECONNECT_MS,
      RECONNECT_MS * 2 ** Math.min(this.sseFailures - 1, 5),
    );
    this.sseFailures += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.isCurrent(ctx) && !this.source) {
        this.connect(ctx);
      }
    }, delay);
  }
}
