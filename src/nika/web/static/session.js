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
  constructor({ fetchImpl, eventSourceFactory }) {
    this.fetchImpl = fetchImpl;
    this.eventSourceFactory = eventSourceFactory;
    this.generation = 0;
    this.threadKey = '';
    this.lastSeq = 0;
    this.abortController = null;
    this.source = null;
    this.reconnectTimer = null;
    this.retryFailures = 0;
    this._loadingCtx = null;
    this._ctx = null;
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
    this._ctx = null;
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
    this.retryFailures = 0;
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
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

  _scheduleRetry(ctx, delay, forceHistory = false) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.isCurrent(ctx)) {
        return;
      }
      // Re-fetch /history on cold-open/retired-epoch retries OR while the last
      // applied /history epoch is still behind threadStore.epoch (even if a
      // plain SSE reconnect grabbed this timer slot while openHistory flew).
      const needHistory =
        forceHistory
        || this.lastSeq === 0
        || (this.retryFailures <= MAX_HISTORY_RETRIES && this._isHistoryStale(ctx));
      if (needHistory) {
        void this.openHistory(ctx, true);
      } else if (!this.source) {
        ctx.handlers.onConnState('connecting…');
        this.connect(ctx);
      }
    }, delay);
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
    this._scheduleRetry(ctx, this._backoffDelay(), this._isHistoryStale(ctx));
  }

  open(threadKey, handlers) {
    const next = makeContext(this, threadKey, handlers);
    const continuing = Boolean(this._loadingCtx);
    this._loadingCtx = next;
    this._ctx = next;
    if (!continuing) {
      handlers.onLoadingChange?.(true);
    }
    return this.openHistory(next, false);
  }

  async openHistory(ctx, isRetry) {
    if (!this.source) {
      ctx.handlers.onConnState('connecting…');
    }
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
      ctx.handlers.onHistory(data, ctx);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
      }
      if (this.reconnectTimer === null && !this._isHistoryStale(ctx)) {
        this.retryFailures = 0;
      }
      this.connect(ctx);
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if (aborted || !this.isCurrent(ctx)) {
        return;
      }
      console.error('[nika] history load failed', err);
      this.scheduleHistoryRetry(ctx, '历史加载失败，请重试', isRetry);
    }
  }

  revalidateHistory(ctx = this._ctx) {
    if (!ctx || !this.isCurrent(ctx) || this.reconnectTimer !== null) {
      return;
    }
    this.retryFailures += 1;
    if (this.retryFailures > MAX_HISTORY_RETRIES) {
      return;
    }
    this._scheduleRetry(ctx, this._backoffDelay(), true);
  }

  connect(ctx) {
    if (this.source) {
      const previous = this.source;
      this.source = null;
      previous.close();
    }
    const path = '/events?after_seq=' + this.lastSeq;
    const source = this.eventSourceFactory(threadApiUrl(ctx.threadKey, path));
    this.source = source;
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        if (this.reconnectTimer === null && !this._isHistoryStale(ctx)) {
          this.retryFailures = 0;
        }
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
      // Reuse the in-flight history revalidation/retry timer.
      return;
    }
    // A fresh SSE reconnect cycle opens one new bounded revalidation window
    // when the last applied /history epoch is still behind, so slow rolling
    // restarts (>35s) still self-heal once the server catches up.
    if (this._isHistoryStale(ctx) && this.retryFailures > MAX_HISTORY_RETRIES) {
      this.retryFailures = 0;
    }
    this._scheduleRetry(ctx, RECONNECT_MS);
  }
}
