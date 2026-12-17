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

function nodeWithin(root, node) {
  let cur = node;
  while (cur) {
    if (cur === root) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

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
    this._touchStartY = null;
    this._touchX = null;
    this._touchStartX = null;
    this._settle = { active: false };
    this._observedChildren = new Set();
    this.pill = doc.createElement('button');
    this.pill.type = 'button';
    this.pill.className = PILL_BASE_CLASS + ' hidden';
    this.pill.textContent = '↓ 新消息';
    this.pill.addEventListener('click', () =>
      this.scrollToBottom({ settle: true }),
    );
    this.feedEl.parentNode?.appendChild(this.pill);
    this.feedEl.addEventListener('scroll', () => this.onScroll());
    this.bindGestures();
    this._lastClientHeight = feedEl.clientHeight || 0;
    this._lastScrollHeight = feedEl.scrollHeight || 0;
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
      this.unpin();
      return;
    }
    this.state = transitionScroll(this.state, {
      type: 'restore',
      mode: PINNED,
    });
    this.syncPill();
  }

  unpin() {
    this.cancelAnchorSettle();
    this.cancelBottomSettle();
    this.applyAction({ type: 'unpin' });
  }

  get mode() {
    return this.state.mode;
  }

  bindGestures() {
    const el = this.feedEl;
    const win = this.doc.defaultView || globalThis;
    const endDrag = () => {
      if (this.state.mode === DRAGGING) {
        this.applyAction({ type: 'drag-end', dist: this.distanceFromBottom() });
        if (this.pinned) {
          this.scrollToBottom();
        }
      }
    };
    el.addEventListener(
      'wheel',
      (e) => {
        // Horizontal trackpad swipes across code blocks/tables often carry
        // sub-pixel vertical jitter; never treat them as vertical gestures.
        if (Math.abs(e.deltaX) >= Math.abs(e.deltaY)) {
          return;
        }
        endDrag();
        this.cancelAnchorSettle();
        if (e.deltaY < 0) {
          this._clearProgrammatic();
          this.applyAction({
            type: 'wheel-up',
            canScrollUp: el.scrollTop > 1,
          });
        } else if (e.deltaY > 0) {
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
        endDrag();
        const touch = e.touches?.[0];
        const y = touch?.clientY ?? null;
        const x = touch?.clientX ?? null;
        this._touchY = y;
        this._touchStartY = y;
        this._touchX = x;
        this._touchStartX = x;
      },
      { passive: true },
    );
    el.addEventListener(
      'touchmove',
      (e) => {
        const touch = e.touches?.[0];
        const y = touch?.clientY;
        const x = touch?.clientX;
        if (y === undefined || this._touchY === null) {
          return;
        }
        const dy = y - this._touchY;
        const dx =
          x !== undefined && this._touchX !== null ? x - this._touchX : 0;
        this._touchY = y;
        if (x !== undefined) {
          this._touchX = x;
        }
        // Require deliberate downward finger travel (>6px cumulative) so tap
        // micro-jitter plus layout/scroll-anchoring shifts never unpin.
        const totalUp =
          this._touchStartY === null ? 0 : y - this._touchStartY;
        const totalX =
          x !== undefined && this._touchStartX !== null
            ? x - this._touchStartX
            : 0;
        if (
          Math.abs(dx) >= Math.abs(dy) ||
          Math.abs(totalX) >= Math.abs(totalUp)
        ) {
          return;
        }
        if (dy > 0 && totalUp > 6) {
          this.cancelAnchorSettle();
          this._clearProgrammatic();
          this.applyAction({ type: 'wheel-up', canScrollUp: el.scrollTop > 1 });
        } else if (dy < -3) {
          this.cancelAnchorSettle();
          this._clearProgrammatic();
          this.applyAction({ type: 'wheel-down', dist: this.distanceFromBottom() });
        }
      },
      { passive: true },
    );
    const endTouch = () => {
      this._touchY = null;
      this._touchStartY = null;
      this._touchX = null;
      this._touchStartX = null;
    };
    el.addEventListener('touchend', endTouch, { passive: true });
    el.addEventListener('touchcancel', endTouch, { passive: true });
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
        const onTrack =
          rect &&
          typeof e.clientX === 'number' &&
          e.clientX >= rect.right - SCROLLBAR_TRACK_PX;
        if (!onTrack) {
          endDrag();
          return;
        }
        if (el.scrollHeight - el.clientHeight <= 1) {
          return;
        }
        this.cancelAnchorSettle();
        this._clearProgrammatic();
        this.applyAction({ type: 'drag-start' });
      },
      { passive: true },
    );
    win.addEventListener?.('pointerup', endDrag, { passive: true });
    win.addEventListener?.('pointercancel', endDrag, { passive: true });
    win.addEventListener?.('pointermove', (e) => {
      if (this.state.mode === DRAGGING && e.buttons === 0) {
        endDrag();
      }
    }, { passive: true });
    win.addEventListener?.('blur', endDrag);
    this.doc.addEventListener?.('pointerup', endDrag, { passive: true });
    el.addEventListener('lostpointercapture', endDrag);
    el.addEventListener('selectstart', (e) => {
      const t = e.target;
      if (t?.closest?.('input, textarea, button, a')) {
        return;
      }
      this.cancelBottomSettle();
      this.applyAction({ type: 'select-text' });
    });
    this.doc.addEventListener?.('keydown', (e) => {
      if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) {
        return;
      }
      const target = e.target;
      if (
        target?.closest?.(
          'input, textarea, select, [contenteditable="true"], button, a, summary, [role="button"], [role="treeitem"], [role="tab"], [role="menuitem"]',
        )
      ) {
        return;
      }
      if (
        target &&
        target !== this.doc.body &&
        target !== this.doc.documentElement &&
        !nodeWithin(el, target)
      ) {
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
  }

  observeContent() {
    if (!this._resizeObs) {
      return;
    }
    const next = new Set(
      Array.from(this.feedEl.children || []).filter(
        (child) => !child.classList?.contains?.('dispatch-board'),
      ),
    );
    for (const el of this._observedChildren) {
      if (!next.has(el)) {
        this._resizeObs.unobserve?.(el);
      }
    }
    for (const el of next) {
      if (!this._observedChildren.has(el)) {
        this._resizeObs.observe(el);
      }
    }
    this._observedChildren = next;
  }

  cancelBottomSettle() {
    this._settle = { active: false };
    this._programmatic = false;
    this._progQueue.length = 0;
    const win = this.doc.defaultView || globalThis;
    if (this._settleTimer) {
      (win.clearTimeout || globalThis.clearTimeout)?.(this._settleTimer);
      this._settleTimer = 0;
    }
  }

  _settleNow() {
    const win = this.doc.defaultView || globalThis;
    return typeof win.performance?.now === 'function'
      ? win.performance.now()
      : Date.now();
  }

  _stepBottomSettle() {
    if (!this._settle?.active) {
      return;
    }
    const el = this.feedEl;
    const next = stepBottomSettle(this._settle, {
      now: this._settleNow(),
      height: el.scrollHeight,
      distance: this.distanceFromBottom(),
      following: shouldFollow(this.state),
    });
    this._settle = next || { active: false };
    if (next?.follow) {
      this.runProgrammatic(() => {
        el.scrollTop = el.scrollHeight;
      });
    }
    if (!next?.active) {
      this._programmatic = false;
      return;
    }
    // Programmatic guard stays active across async layout shifts (fonts,
    // highlight, content-visibility) until the ResizeObserver quiet timer ends.
    this._programmatic = true;
  }

  _armSettleQuietTimer(ms) {
    const win = this.doc.defaultView || globalThis;
    const setT = win.setTimeout || globalThis.setTimeout;
    if (typeof setT !== 'function') {
      return;
    }
    if (this._settleTimer) {
      (win.clearTimeout || globalThis.clearTimeout)?.(this._settleTimer);
    }
    this._settleTimer = setT(() => {
      this._settleTimer = 0;
      this._stepBottomSettle();
    }, ms);
    this._settleTimer?.unref?.();
  }

  startBottomSettle() {
    this.cancelBottomSettle();
    if (!this.feedEl.isConnected) {
      return;
    }
    this._settle = initialBottomSettle(this._settleNow());
    this._programmatic = true;
    // Content growth (images, highlight, content-visibility, hydrated turns)
    // arrives via ResizeObserver -> onViewportResize -> _stepBottomSettle;
    // the quiet timer retires programmatic protection once layout settles.
    this._stepBottomSettle();
    this._armSettleQuietTimer(1500);
  }

  applyAction(action) {
    const prev = this.state;
    this.state = transitionScroll(prev, action);
    if (this.state !== prev) {
      this.syncPill();
    }
  }

  beginCatchUpHold() {
    this.applyAction({ type: 'catch-up-hold' });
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
    const ch = this.feedEl.clientHeight || 0;
    const sh = this.feedEl.scrollHeight || 0;
    const changed =
      ch !== this._lastClientHeight || sh !== this._lastScrollHeight;
    this._lastClientHeight = ch;
    this._lastScrollHeight = sh;
    if (changed && this._settle?.active) {
      this._stepBottomSettle();
      this._armSettleQuietTimer(150);
    }
    // Observed children (.feed-inner, .dispatch-board) fire here when async
    // highlight, images, fonts, batched turns, or board rows change height.
    if (
      (changed || this.distanceFromBottom() > 2) &&
      shouldFollow(this.state)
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
    if (this._settle.active) {
      return;
    }
    const qIdx = this._progQueue.findIndex((t) => Math.abs(top - t) <= 1);
    if (qIdx >= 0) {
      this._progQueue.splice(0, qIdx + 1);
    }
    if (this._programmatic) {
      if (qIdx < 0) {
        this._progQueue.length = 0;
      }
      return;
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
          if (!this._settle.active) {
            this._programmatic = false;
          }
          this._progRaf = 0;
        });
      } else if (!this._settle.active) {
        this._programmatic = false;
      }
      this._progTimer = setTimeout(() => {
        if (!this._settle.active) {
          this._programmatic = false;
        }
        this._progTimer = null;
      }, 80);
    }
  }

  scrollToBottom({ settle = false } = {}) {
    // Automatic follow while already PINNED (streaming frames, image loads,
    // viewport/content resize) must not interrupt an active click-settle.
    this.cancelAnchorSettle();
    this.applyAction({ type: 'pin' });
    const el = this.feedEl;
    this.runProgrammatic(() => {
      const target = Math.max(0, el.scrollHeight - el.clientHeight);
      el.scrollTop = el.scrollHeight;
      if (!Number.isFinite(el.scrollTop) || el.scrollTop < target) {
        el.scrollTop = target;
      }
    });
    if (settle) {
      this.startBottomSettle();
    }
    this.hidePill();
  }

  restore(savedTop) {
    this.unpin();
    this.runProgrammatic(() => {
      this.feedEl.scrollTop = Math.max(0, Number(savedTop) || 0);
    });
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
    if (this._preservingAnchor) {
      fn();
      return;
    }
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
    this._preservingAnchor = true;
    try {
      fn();
    } finally {
      this._preservingAnchor = false;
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
