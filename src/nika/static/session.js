import { threadApiUrl } from './store.js';

const RECONNECT_MS = 1500;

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

  isCurrent(generation, threadKey) {
    return (
      generation === this.generation && threadKey === this.threadKey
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

  async open(threadKey, handlers) {
    const generation = this.begin(threadKey);
    handlers.onConnState('connecting…');
    const signal = this.abortController.signal;
    try {
      const resp = await this.fetchImpl(
        threadApiUrl(threadKey, '/history'),
        { signal },
      );
      if (!this.isCurrent(generation, threadKey)) {
        return;
      }
      if (!resp.ok) {
        handlers.onConnState('offline');
        handlers.onError('历史加载失败: ' + String(resp.status));
        return;
      }
      const data = await resp.json();
      if (!this.isCurrent(generation, threadKey)) {
        return;
      }
      handlers.onHistory(data);
      if (!this.isCurrent(generation, threadKey)) {
        return;
      }
      this.connect(threadKey, generation, handlers);
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      if (aborted || !this.isCurrent(generation, threadKey)) {
        return;
      }
      handlers.onConnState('offline');
      handlers.onError('历史加载失败，请重试');
    }
  }

  connect(threadKey, generation, handlers) {
    const url = threadApiUrl(threadKey, '/events?after_seq=' + this.lastSeq);
    const source = this.eventSourceFactory(url);
    this.source = source;
    source.onopen = () => {
      if (this.isCurrent(generation, threadKey) && source === this.source) {
        handlers.onConnState('live');
      }
    };
    source.onmessage = (event) => {
      const stale =
        !this.isCurrent(generation, threadKey) || source !== this.source;
      if (stale) {
        return;
      }
      const ev = JSON.parse(event.data);
      this.noteSeq(ev.seq);
      handlers.onEvent(ev);
    };
    source.onerror = () => {
      const wasCurrent = source === this.source;
      source.close();
      if (wasCurrent) {
        this.source = null;
        handlers.onConnState('retry…');
      }
      if (!wasCurrent || !this.isCurrent(generation, threadKey)) {
        return;
      }
      this.scheduleReconnect(threadKey, generation, handlers);
    };
  }

  scheduleReconnect(threadKey, generation, handlers) {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      const canResume =
        this.isCurrent(generation, threadKey) && !this.source;
      if (canResume) {
        this.connect(threadKey, generation, handlers);
      }
    }, RECONNECT_MS);
  }
}
