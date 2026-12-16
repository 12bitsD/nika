import {
  PINNED,
  READING,
  DRAGGING,
  initialBottomSettle,
  initialScrollState,
  shouldFollow,
  stepBottomSettle,
  transitionScroll,
} from './scroll_state.js';

const PILL_BASE_CLASS = 'scroll-pill';
const SCROLLBAR_TRACK_PX = 18;
const SMOOTH_JUMP_MAX_PX = 1600;

export class SmartScrollController {
  constructor(doc, feedEl) {
    this.doc = doc;
    this.feedEl = feedEl;
    this.state = initialScrollState();
    this.lastTop = 0;
    this._programmatic = false;
    this._progQueue = [];
    this._progRaf = 0;
    this._progTimer = null;
    this._touchY = null;
    this._smoothTarget = false;
    this._settle = { active: false };
    this._settleRaf = 0;
    this._observedInner = null;
    this.pill = doc.createElement('button');
    this.pill.type = 'button';
    this.pill.className = PILL_BASE_CLASS + ' hidden';
    this.pill.textContent = '↓ 新消息';
    this.pill.addEventListener('click', () =>
      this.scrollToBottom(true, { settle: true }),
    );
    this.feedEl.parentNode?.appendChild(this.pill);
    this.feedEl.addEventListener('scroll', () => this.onScroll());
    this.bindGestures();
    this._lastClientHeight = feedEl.clientHeight || 0;
    if (typeof globalThis.ResizeObserver === 'function') {
      this._resizeObs = new globalThis.ResizeObserver(() => this.onViewportResize());
      this._resizeObs.observe(feedEl);
    }
  }

  get pinned() {
    return this.state.mode === PINNED;
  }

  set pinned(value) {
    if (!value) {
      this.cancelBottomSettle();
      this._programmatic = false;
      this._smoothTarget = false;
    }
    this.state = transitionScroll(this.state, {
      type: 'restore',
      mode: value ? PINNED : READING,
    });
    this.syncPill();
  }

  get mode() {
    return this.state.mode;
  }

  bindGestures() {
    const el = this.feedEl;
    const win = this.doc.defaultView || globalThis;
    el.addEventListener(
      'wheel',
      (e) => {
        this.cancelAnchorSettle();
        if (e.deltaY < -1) {
          this._clearProgrammatic();
          this.applyAction({
            type: 'wheel-up',
            canScrollUp: el.scrollTop > 1,
          });
        } else if (e.deltaY > 1) {
          this._clearProgrammatic();
          this.applyAction({
            type: 'wheel-down',
            dist: this.distanceFromBottom(),
          });
        }
      },
      { passive: true },
    );
    el.addEventListener(
      'touchstart',
      (e) => {
        this._touchY = e.touches?.[0]?.clientY ?? null;
      },
      { passive: true },
    );
    el.addEventListener(
      'touchmove',
      (e) => {
        const y = e.touches?.[0]?.clientY;
        if (y === undefined || this._touchY === null) {
          return;
        }
        const dy = y - this._touchY;
        this._touchY = y;
        if (Math.abs(dy) > 3) {
          this.cancelAnchorSettle();
        }
        if (dy > 3) {
          this._clearProgrammatic();
          this.applyAction({ type: 'wheel-up', canScrollUp: el.scrollTop > 1 });
        } else if (dy < -3) {
          this._clearProgrammatic();
          this.applyAction({ type: 'wheel-down', dist: this.distanceFromBottom() });
        }
      },
      { passive: true },
    );
    el.addEventListener(
      'pointerdown',
      (e) => {
        if (e.pointerType && e.pointerType !== 'mouse') {
          return;
        }
        if (e.button !== undefined && e.button !== 0) {
          return;
        }
        const rect = el.getBoundingClientRect?.();
        if (rect && typeof e.clientX === 'number' && e.clientX >= rect.right - SCROLLBAR_TRACK_PX) {
          this.cancelAnchorSettle();
          this._clearProgrammatic();
          this.applyAction({ type: 'drag-start' });
        }
      },
      { passive: true },
    );
    const endDrag = () => {
      if (this.state.mode === DRAGGING) {
        this.applyAction({ type: 'drag-end', dist: this.distanceFromBottom() });
        if (this.pinned) {
          this.scrollToBottom();
        }
      }
    };
    win.addEventListener?.('pointerup', endDrag, { passive: true });
    win.addEventListener?.('pointercancel', endDrag, { passive: true });
    el.addEventListener('selectstart', (e) => {
      const t = e.target;
      if (t?.closest?.('input, textarea, button, a')) {
        return;
      }
      this.cancelBottomSettle();
      this.applyAction({ type: 'select-text' });
    });
    this.doc.addEventListener?.('keydown', (e) => {
      if (e.target?.closest?.('input, textarea, select, [contenteditable="true"]')) {
        return;
      }
      const down =
        e.key === 'ArrowDown' ||
        e.key === 'PageDown' ||
        e.key === 'End' ||
        (e.key === ' ' && !e.shiftKey);
      const up =
        e.key === 'ArrowUp' ||
        e.key === 'PageUp' ||
        e.key === 'Home' ||
        (e.key === ' ' && e.shiftKey);
      if (!down && !up) {
        return;
      }
      this._clearProgrammatic();
      if (down) {
        this.applyAction({ type: 'wheel-down', dist: this.distanceFromBottom() });
      } else {
        this.applyAction({ type: 'wheel-up', canScrollUp: el.scrollTop > 1 });
      }
    });
  }

  _clearProgrammatic() {
    this.cancelBottomSettle();
    this._programmatic = false;
    this._smoothTarget = false;
    this._progQueue.length = 0;
  }

  observeContent(inner) {
    if (!this._resizeObs || !inner || inner === this._observedInner) {
      return;
    }
    if (this._observedInner) {
      this._resizeObs.unobserve?.(this._observedInner);
    }
    this._observedInner = inner;
    this._resizeObs.observe(inner);
  }

  cancelBottomSettle() {
    this._settle = { active: false };
    if (this._settleRaf) {
      const win = this.doc.defaultView || globalThis;
      (win.cancelAnimationFrame || globalThis.cancelAnimationFrame)?.(
        this._settleRaf,
      );
      this._settleRaf = 0;
    }
  }

  startBottomSettle() {
    this.cancelBottomSettle();
    const win = this.doc.defaultView || globalThis;
    const raf = win?.requestAnimationFrame || globalThis.requestAnimationFrame;
    if (typeof raf !== 'function' || !this.feedEl.isConnected) {
      return;
    }
    const now = () =>
      typeof win.performance?.now === 'function'
        ? win.performance.now()
        : Date.now();
    this._settle = initialBottomSettle(now());
    this._programmatic = true;
    const tick = () => {
      this._settleRaf = 0;
      const el = this.feedEl;
      const step = stepBottomSettle(this._settle, {
        now: now(),
        height: el.scrollHeight,
        distance: this.distanceFromBottom(),
        following: shouldFollow(this.state),
      });
      this._settle = step;
      if (step.follow) {
        this.runProgrammatic(() => {
          el.scrollTop = el.scrollHeight;
        });
        this._programmatic = true;
      }
      if (step.done || !this._settle.active) {
        this._settle = { active: false };
        this._programmatic = false;
        this._smoothTarget = false;
        return;
      }
      this._settleRaf = raf(tick);
    };
    this._settleRaf = raf(tick);
  }

  applyAction(action) {
    const prev = this.state;
    this.state = transitionScroll(prev, action);
    if (this.state !== prev) {
      this.syncPill();
    }
  }

  syncPill() {
    this.pill.className = this.state.pillVisible
      ? PILL_BASE_CLASS
      : PILL_BASE_CLASS + ' hidden';
  }

  distanceFromBottom() {
    const el = this.feedEl;
    return Math.max(0, el.scrollHeight - el.scrollTop - el.clientHeight);
  }

  onViewportResize() {
    const inner = this.feedEl.querySelector?.('.feed-inner');
    if (inner && inner !== this._observedInner) {
      this.observeContent(inner);
    }
    const ch = this.feedEl.clientHeight || 0;
    const viewportChanged = ch !== this._lastClientHeight;
    this._lastClientHeight = ch;
    // Content growth (async highlight, images, fonts, content-visibility
    // materialization, batched turns) also fires this observer via .feed-inner.
    if (
      (viewportChanged || this.distanceFromBottom() > 2) &&
      shouldFollow(this.state) &&
      !this._settle.active
    ) {
      this.scrollToBottom();
    }
    // READING / DRAGGING: feed top edge is unchanged when bottom chrome grows,
    // so keeping scrollTop untouched preserves the visual anchor (drift = 0).
  }

  onScroll() {
    const top = this.feedEl.scrollTop;
    const deltaTop = top - this.lastTop;
    this.lastTop = top;
    const qIdx = this._progQueue.findIndex((t) => Math.abs(top - t) <= 1);
    if (qIdx >= 0) {
      this._progQueue.splice(0, qIdx + 1);
    }
    if (this._programmatic) {
      if (this._smoothTarget && this.distanceFromBottom() <= 2) {
        this._smoothTarget = false;
        this._programmatic = false;
      }
      if (qIdx < 0) {
        this._progQueue.length = 0;
      }
      return;
    }
    if (qIdx < 0 && deltaTop < -1) {
      this.cancelBottomSettle();
    }
    this.applyAction({
      type: qIdx >= 0 ? 'program-scroll' : 'scroll',
      dist: this.distanceFromBottom(),
      deltaTop,
    });
  }

  follow() {
    if (!this._programmatic && Math.abs(this.feedEl.scrollTop - this.lastTop) > 1) {
      this.onScroll();
    }
    if (!shouldFollow(this.state)) {
      this.syncPill();
      return;
    }
    this.scrollToBottom();
  }

  runProgrammatic(fn) {
    const prevTop = this.feedEl.scrollTop;
    this._programmatic = true;
    try {
      fn();
      const nextTop = this.feedEl.scrollTop;
      this.lastTop = nextTop;
      if (Math.abs(nextTop - prevTop) > 0.5) {
        this._progQueue.push(nextTop);
        if (this._progQueue.length > 8) {
          this._progQueue.shift();
        }
      }
    } finally {
      const win = this.doc.defaultView || globalThis;
      const raf = win.requestAnimationFrame || globalThis.requestAnimationFrame;
      if (this._progRaf) {
        (win.cancelAnimationFrame || globalThis.cancelAnimationFrame)?.(this._progRaf);
      }
      if (this._progTimer !== null) {
        clearTimeout(this._progTimer);
      }
      if (typeof raf === 'function') {
        this._progRaf = raf(() => {
          this._programmatic = false;
          this._progRaf = 0;
        });
      } else {
        this._programmatic = false;
      }
      this._progTimer = setTimeout(() => {
        this._programmatic = false;
        this._progTimer = null;
      }, 80);
    }
  }

  scrollToBottom(smooth = false, { settle = false } = {}) {
    if (!settle) {
      this.cancelBottomSettle();
    }
    this.cancelAnchorSettle();
    this.applyAction({ type: 'pin' });
    const el = this.feedEl;
    const inner = el.querySelector?.('.feed-inner');
    if (inner && inner !== this._observedInner) {
      this.observeContent(inner);
    }
    const win = this.doc.defaultView || globalThis;
    const reducedMotion = Boolean(
      win?.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches,
    );
    // Long jumps through content-visibility:auto placeholders materialize
    // dozens of offscreen turns mid-glide; jump straight to the tail instead.
    // Keep distanceFromBottom behind smooth so the streaming hot path does no
    // extra scrollHeight layout reads.
    const useSmooth = Boolean(
      smooth &&
        !reducedMotion &&
        typeof el.scrollTo === 'function' &&
        el.isConnected &&
        this.distanceFromBottom() <=
          Math.max(SMOOTH_JUMP_MAX_PX, (el.clientHeight || 0) * 1.5),
    );
    this._smoothTarget = useSmooth;
    this.runProgrammatic(() => {
      const target = Math.max(0, el.scrollHeight - el.clientHeight);
      if (useSmooth) {
        el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
        return;
      }
      el.scrollTop = el.scrollHeight;
      if (!Number.isFinite(el.scrollTop) || el.scrollTop < target) {
        el.scrollTop = target;
      }
    });
    if (useSmooth) {
      if (this._progTimer !== null) {
        clearTimeout(this._progTimer);
      }
      this._progTimer = setTimeout(() => {
        this._smoothTarget = false;
        if (!this._settle.active) {
          this._programmatic = false;
        }
        this._progTimer = null;
      }, 600);
    }
    if (settle) {
      this.startBottomSettle();
    }
    this.hidePill();
  }

  restore(savedTop) {
    this.applyAction({ type: 'restore', mode: READING });
    this.runProgrammatic(() => {
      this.feedEl.scrollTop = Math.max(0, Number(savedTop) || 0);
    });
    this.syncPill();
  }

  compensateDelta(dh) {
    if (!Number.isFinite(dh) || Math.abs(dh) < 0.5) {
      return;
    }
    if (this.pinned) {
      this.scrollToBottom();
      return;
    }
    this.runProgrammatic(() => {
      this.feedEl.scrollTop += dh;
    });
  }

  captureAnchor() {
    const el = this.feedEl;
    if (typeof el.getBoundingClientRect !== 'function' || !el.isConnected) {
      return null;
    }
    const root = el.querySelector?.('.feed-inner') || el;
    const feedTop = el.getBoundingClientRect().top;
    const turns = root.querySelectorAll?.('.turn') || [];
    for (const turn of turns) {
      if (turn.classList?.contains('hidden')) {
        continue;
      }
      const tr = turn.getBoundingClientRect();
      if (tr.bottom > feedTop + 4) {
        const blocks = turn.querySelectorAll?.(
          '.user-line, .dispatch-card, .steps-box, .agent-head, .md-block, .long-reply-toggle, .att-out',
        ) || [];
        for (const block of blocks) {
          if (block.classList?.contains('hidden')) {
            continue;
          }
          const br = block.getBoundingClientRect();
          if (br.bottom > feedTop + 4) {
            const body = block.closest?.('.agent-body');
            const head = body
              ? turn.querySelector?.('.agent-head') || turn
              : null;
            return {
              el: block,
              top: br.top,
              fallbackEl: head,
              fallbackTop: head ? head.getBoundingClientRect().top : tr.top,
            };
          }
        }
        return { el: turn, top: tr.top };
      }
    }
    return null;
  }

  restoreAnchor(snap, { settle = true } = {}) {
    if (!snap?.el?.isConnected || typeof snap.el.getBoundingClientRect !== 'function') {
      return;
    }
    const clipped = snap.el.closest?.('.agent-body.is-collapsed');
    const target =
      clipped && snap.fallbackEl?.isConnected ? snap.fallbackEl : snap.el;
    const prevTop =
      target === snap.fallbackEl ? snap.fallbackTop : snap.top;
    const dh = target.getBoundingClientRect().top - prevTop;
    this.compensateDelta(dh);
    if (settle) {
      this.scheduleAnchorSettle(target, prevTop);
    }
  }

  cancelAnchorSettle() {
    if (this._anchorSettleRaf) {
      const win = this.doc.defaultView || globalThis;
      (win.cancelAnimationFrame || globalThis.cancelAnimationFrame)?.(
        this._anchorSettleRaf,
      );
      this._anchorSettleRaf = 0;
    }
  }

  scheduleAnchorSettle(target, prevTop) {
    this.cancelAnchorSettle();
    const win = this.doc.defaultView || globalThis;
    if (typeof win.requestAnimationFrame !== 'function' || this.pinned) {
      return;
    }
    // Offscreen content-visibility:auto placeholders materialize and native
    // scroll anchoring settles during the first paint after prepend; verify
    // the anchor once more on the following frame after that paint.
    this._anchorSettleRaf = win.requestAnimationFrame(() => {
      this._anchorSettleRaf = win.requestAnimationFrame(() => {
        this._anchorSettleRaf = 0;
        if (this.pinned || this.state.mode === DRAGGING || !target.isConnected) {
          return;
        }
        const residual = target.getBoundingClientRect().top - prevTop;
        if (Math.abs(residual) > 0.5) {
          this.compensateDelta(residual);
        }
      });
    });
  }

  prepareFrame() {
    this._inFrame = true;
    this._frameAnchorDirty = false;
    this._frameAnchor = this.pinned ? null : this.captureAnchor();
  }

  finishFrame({ follow = false } = {}) {
    const snap = this._frameAnchor;
    const dirty = this._frameAnchorDirty;
    this._inFrame = false;
    this._frameAnchor = null;
    this._frameAnchorDirty = false;
    if (snap && dirty) {
      this.restoreAnchor(snap, { settle: false });
    }
    if (follow) {
      this.follow();
    }
  }

  preserveAnchor(fn) {
    if (this.pinned) {
      fn();
      if (!this._inFrame) {
        this.scrollToBottom();
      }
      return;
    }
    if (this._inFrame) {
      fn();
      if (this._frameAnchor) {
        this._frameAnchorDirty = true;
      }
      return;
    }
    const snap = this.captureAnchor();
    try {
      fn();
    } finally {
      this.restoreAnchor(snap, { settle: false });
    }
  }

  reset() {
    this.cancelAnchorSettle();
    this.cancelBottomSettle();
    this._inFrame = false;
    this._frameAnchor = null;
    this._frameAnchorDirty = false;
    this.applyAction({ type: 'reset' });
    this.runProgrammatic(() => {
      this.feedEl.scrollTop = 0;
      this.lastTop = 0;
    });
    this.hidePill();
  }

  hidePill() {
    this.pill.className = PILL_BASE_CLASS + ' hidden';
  }
}
