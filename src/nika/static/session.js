import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;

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
  }

  isCurrent(ctx) {
    return (
      ctx.generation === this.generation && ctx.threadKey === this.threadKey
    );
  }

  close() {
    this.generation += 1;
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
    this.close();
    this.threadKey = threadKey;
    this.lastSeq = 0;
    this.abortController = new AbortController();
    return this.generation;
  }

  noteSeq(seq) {
    this.lastSeq = Math.max(this.lastSeq, Number(seq) || 0);
  }

  scheduleHistoryRetry(ctx, message, isRetry) {
    ctx.handlers.onConnState('retry…');
    if (!isRetry) {
      ctx.handlers.onError(message);
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.isCurrent(ctx)) {
        void this.open(ctx.threadKey, ctx.handlers, true);
      }
    }, RECONNECT_MS);
  }

  open(threadKey, handlers, isRetry = false) {
    const next = makeContext(this, threadKey, handlers);
    return this.openHistory(next, isRetry);
  }

  async openHistory(ctx, isRetry) {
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
      ctx.handlers.onHistory(data);
      if (!this.isCurrent(ctx)) {
        return;
      }
      this.connect(ctx);
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if (aborted || !this.isCurrent(ctx)) {
        return;
      }
      this.scheduleHistoryRetry(ctx, '历史加载失败，请重试', isRetry);
    }
  }

  connect(ctx) {
    const path = '/events?after_seq=' + this.lastSeq;
    const source = this.eventSourceFactory(threadApiUrl(ctx.threadKey, path));
    this.source = source;
    source.onopen = () => {
      if (this.isCurrent(ctx) && source === this.source) {
        ctx.handlers.onConnState('live');
      }
    };
    source.onmessage = (event) => {
      const stale = !this.isCurrent(ctx) || source !== this.source;
      if (stale) {
        return;
      }
      const ev = JSON.parse(event.data);
      this.noteSeq(ev.seq);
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
