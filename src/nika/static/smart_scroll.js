const DEFAULT_THRESHOLD = 80;
const PILL_BASE_CLASS = 'scroll-pill';

export class SmartScrollController {
  constructor(doc, feedEl, { threshold = DEFAULT_THRESHOLD } = {}) {
    this.doc = doc;
    this.feedEl = feedEl;
    this.threshold = threshold;
    this.pinned = true;
    this.lastTop = 0;
    this.pill = doc.createElement('button');
    this.pill.type = 'button';
    this.pill.className = PILL_BASE_CLASS + ' hidden';
    this.pill.textContent = '↓ 新消息';
    this.pill.addEventListener('click', () => this.scrollToBottom());
    this.feedEl.parentNode?.appendChild(this.pill);
    this.feedEl.addEventListener('scroll', () => this.onScroll());
  }

  distanceFromBottom() {
    const el = this.feedEl;
    return el.scrollHeight - el.scrollTop - el.clientHeight;
  }

  onScroll() {
    this.pinned = this.distanceFromBottom() <= this.threshold;
    if (this.pinned) {
      this.hidePill();
    }
  }

  follow() {
    if (Math.abs(this.feedEl.scrollTop - this.lastTop) > 1) {
      this.onScroll();
    }
    if (!this.pinned) {
      this.pill.className = PILL_BASE_CLASS;
      return;
    }
    this.scrollToBottom();
  }

  scrollToBottom() {
    this.pinned = true;
    this.feedEl.scrollTop = this.feedEl.scrollHeight;
    this.lastTop = this.feedEl.scrollTop;
    this.hidePill();
  }

  reset() {
    this.pinned = true;
    this.feedEl.scrollTop = 0;
    this.lastTop = 0;
    this.hidePill();
  }

  hidePill() {
    this.pill.className = PILL_BASE_CLASS + ' hidden';
  }
}
