export class StreamingFrameScheduler {
  constructor(onFlush) {
    this.onFlush = onFlush;
    this.raf = 0;
    this.pending = new Set();
  }

  schedule(view) {
    this.pending.add(view);
    if (!this.raf) {
      this.raf = requestAnimationFrame(() => {
        this.raf = 0;
        this.flush();
      });
    }
  }

  flush() {
    const views = [...this.pending];
    this.pending.clear();
    if (views.length) {
      this.onFlush(views);
    }
  }

  cancel(view) {
    this.pending.delete(view);
    if (this.raf && this.pending.size === 0) {
      cancelAnimationFrame(this.raf);
      this.raf = 0;
    }
  }

  clear() {
    this.pending.clear();
    if (this.raf) {
      cancelAnimationFrame(this.raf);
      this.raf = 0;
    }
  }
}
