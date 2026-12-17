import { shouldAcceptSseSeq } from './session_state.js';
import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;
const MAX_SSE_RECONNECT_MS = 15000;
const MAX_RETRY_MS = 30000;
const MAX_HISTORY_RETRIES = 5;
const HISTORY_TIMEOUT_MS = 15000;
const SSE_CONNECT_TIMEOUT_MS = 15000;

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
    this.connectTimer = null;
    this.retryFailures = 0;
    this.sseRetryFailures = 0;
    this._loadingCtx = null;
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
    this._clearConnectTimer();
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
    this.sseRetryFailures = 0;
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    // Keep the initial loading indicator steady across the first few retries;
    // after that, unblock the feed and keep retrying with capped backoff so
    // the session self-heals once the server recovers.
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
      if (this.lastSeq > 0) {
        this._endLoading(ctx);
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

  async openHistory(ctx, isRetry) {
    ctx.handlers.onConnState('connecting…');
    const sessionSignal = this.abortController.signal;
    const reqAbort = new AbortController();
    const onSessionAbort = () => reqAbort.abort();
    let timedOut = false;
    if (sessionSignal.aborted) {
      reqAbort.abort();
    } else {
      sessionSignal.addEventListener('abort', onSessionAbort, { once: true });
    }
    const timeoutId = setTimeout(() => {
      timedOut = true;
      reqAbort.abort();
    }, HISTORY_TIMEOUT_MS);
    timeoutId?.unref?.();
    try {
      const resp = await this.fetchImpl(
        threadApiUrl(ctx.threadKey, '/history'),
        { signal: reqAbort.signal },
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
      ctx.handlers.onThreadMeta?.(data);
      ctx.handlers.onHistory(data);
      this._endLoading(ctx);
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.retryFailures = 0;
      this.connect(ctx);
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if (!this.isCurrent(ctx) || (!timedOut && aborted)) {
        return;
      }
      console.error('[nika] history load failed', err);
      this.scheduleHistoryRetry(
        ctx,
        timedOut ? '历史加载超时，请重试' : '历史加载失败，请重试',
        isRetry,
      );
    } finally {
      clearTimeout(timeoutId);
      sessionSignal.removeEventListener('abort', onSessionAbort);
    }
  }

  connect(ctx) {
    this._clearConnectTimer();
    const path = '/events?after_seq=' + this.lastSeq;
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
      this.lastSeq = Number(ev.seq);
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
      if (this.isCurrent(ctx) && !this.source) {
        this.connect(ctx);
      }
    }, delay);
  }
}
