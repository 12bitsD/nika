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
  constructor(onFlush, { onMeasure = null, onFollow = null } = {}) {
    this.onFlush = onFlush;
    this.onMeasure = onMeasure;
    this.onFollow = onFollow;
    this.raf = 0;
    this.pending = new Set();
    this.followPending = false;
    this.uiDirty = false;
  }

  schedule(view, { follow = true, ui = false } = {}) {
    if (view) {
      this.pending.add(view);
    }
    this.followPending = this.followPending || Boolean(follow);
    this.uiDirty = this.uiDirty || Boolean(ui);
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
    const follow = this.followPending;
    const ui = this.uiDirty;
    this.pending.clear();
    this.followPending = false;
    this.uiDirty = false;
    if (!views.length && !follow && !ui) {
      return;
    }
    this.onMeasure?.(views, { follow, ui });
    this.onFlush(views, follow, ui);
    this.onFollow?.({ follow, ui });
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
    if (
      this.raf
      && this.pending.size === 0
      && !this.followPending
      && !this.uiDirty
    ) {
      rafCancel(this.raf);
      this.raf = 0;
    }
  }

  clear() {
    this.pending.clear();
    this.followPending = false;
    this.uiDirty = false;
    if (this.raf) {
      rafCancel(this.raf);
      this.raf = 0;
    }
  }
}
