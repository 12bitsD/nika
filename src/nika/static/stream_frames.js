function rafSchedule(fn) {
  if (typeof globalThis.requestAnimationFrame === 'function') {
    return globalThis.requestAnimationFrame(fn);
  }
  fn();
  return 0;
}

function rafCancel(id) {
  globalThis.cancelAnimationFrame?.(id);
}

export class StreamingFrameScheduler {
  constructor(onFlush) {
    this.onFlush = onFlush;
    this.raf = 0;
    this.pending = new Set();
    this.followPending = false;
  }

  schedule(view, { follow = true } = {}) {
    if (view) {
      this.pending.add(view);
    }
    this.followPending = this.followPending || Boolean(follow);
    if (this.raf) {
      return;
    }
    let ranSync = false;
    const id = rafSchedule(() => {
      ranSync = true;
      this.raf = 0;
      this.flush();
    });
    if (!ranSync) {
      this.raf = id;
    }
  }

  flush() {
    const views = [...this.pending];
    const follow = this.followPending || views.length > 0;
    this.pending.clear();
    this.followPending = false;
    if (views.length || follow) {
      this.onFlush(views, follow);
    }
  }

  flushNow({ follow = true } = {}) {
    if (this.raf) {
      rafCancel(this.raf);
      this.raf = 0;
    }
    this.followPending = this.followPending || Boolean(follow);
    this.flush();
  }

  cancel(view) {
    this.pending.delete(view);
    if (this.raf && this.pending.size === 0 && !this.followPending) {
      rafCancel(this.raf);
      this.raf = 0;
    }
  }

  clear() {
    this.pending.clear();
    this.followPending = false;
    if (this.raf) {
      rafCancel(this.raf);
      this.raf = 0;
    }
  }
}
