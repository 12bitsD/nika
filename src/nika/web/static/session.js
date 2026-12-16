import { HistoryCache, withEarlier } from './history_cache.js';
import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;
const MAX_HISTORY_RETRIES = 5;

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
    this.epoch = '';
    this.abortController = null;
    this.source = null;
    this.reconnectTimer = null;
    this.retryFailures = 0;
    this._loadingCtx = null;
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

  clearCache() {
    this.close();
    this.cache?.clear?.();
  }

  begin(threadKey) {
    this.close({ keepLoading: threadKey === this.threadKey });
    this.threadKey = threadKey;
    this.lastSeq = 0;
    this.epoch = '';
    this.retryFailures = 0;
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
    this.noteSeq(data?.latest_seq || 0);
    for (const ev of data?.events || []) {
      this.noteSeq(ev?.seq);
    }
  }

  prependEarlier(threadKey, pageData, byteHint = 0) {
    this.cache?.prependEarlier?.(threadKey, pageData, byteHint);
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    // Keep the initial loading indicator steady across bounded retry backoff;
    // terminal failure or close() ends it and leaves the error notice visible.
    this.retryFailures += 1;
    if (this.lastSeq === 0 && this.retryFailures > MAX_HISTORY_RETRIES) {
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
    const delay = Math.min(15000, RECONNECT_MS * 2 ** backoff);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (this.lastSeq > 0) {
        ctx.handlers.onConnState('connecting…');
        this.connect(ctx);
        return;
      }
      // Internal history retry: reuse ctx so retryFailures and backoff keep
      // advancing instead of being reset by open()/begin().
      void this.openHistory(ctx, true);
    }, delay);
  }

  open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const continuing = Boolean(this._loadingCtx);
    this._loadingCtx = next;
    if (!continuing) {
      handlers.onLoadingChange?.(true);
    }
    return this.openHistory(next, false);
  }

  withRevalidateTimeout(signal) {
    if (typeof AbortSignal?.any === 'function' && typeof AbortSignal?.timeout === 'function') {
      return AbortSignal.any([signal, AbortSignal.timeout(10000)]);
    }
    return signal;
  }

  fetchHistory(threadKey, signal, etag = '') {
    const opt = { signal, cache: 'no-store' };
    if (etag) {
      opt.headers = { 'If-None-Match': etag };
    }
    return this.fetchImpl(threadApiUrl(threadKey, '/history'), opt);
  }

  applyCached(ctx, entry) {
    this.retryFailures = 0;
    this.noteHistory(entry.data);
    ctx.handlers.onHistory(withEarlier(entry), { fromCache: true });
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

  async revalidate(ctx, signal, etag) {
    try {
      let resp;
      try {
        resp = await this.fetchHistory(
          ctx.threadKey,
          this.withRevalidateTimeout(signal),
          etag,
        );
      } catch {
        // Keep cached view + SSE reconnect on transient failure.
        return;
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
      this.cache.put(ctx.threadKey, data, nextEtag, byteHint);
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
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    ctx.handlers.onConnState?.('');
  }

  async openHistory(ctx, isRetry) {
    ctx.handlers.onConnState('connecting…');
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
    const netPromise = this.fetchHistory(
      ctx.threadKey,
      this.withRevalidateTimeout(signal),
      hintEtag,
    );
    const idbPromise = this.cache?.get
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
      this.retryFailures = 0;
      this.cache?.put?.(ctx.threadKey, data, etag, byteHint);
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
      if (aborted || !this.isCurrent(ctx)) {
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
      this.scheduleHistoryRetry(ctx, '历史加载失败，请重试', isRetry);
    }
  }

  connect(ctx) {
    const path = '/events?after_seq=' + this.lastSeq;
    const source = this.eventSourceFactory(threadApiUrl(ctx.threadKey, path));
    this.source = source;
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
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
      this.lastSeq = Number(ev.seq);
      ctx.handlers.onEvent(ev);
    };
    source.onerror = () => {
      const wasCurrent = source === this.source;
      source.close();
      if (wasCurrent) {
        this.source = null;
        ctx.handlers.onConnState('retry…');
      }
      if (!wasCurrent || !this.isCurrent(ctx)) {
        return;
      }
      this.scheduleReconnect(ctx);
    };
  }

  scheduleReconnect(ctx) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.isCurrent(ctx) && !this.source) {
        this.connect(ctx);
      }
    }, RECONNECT_MS);
  }
}
