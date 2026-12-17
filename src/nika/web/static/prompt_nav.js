// Dedicated highlight class so PromptNavigator and FindBar timers never clear
// each other's highlight on the same node.
const ANCHOR_TARGET_CLASS = 'is-prompt-anchor-target';

function compactSnippet(text, max = 56) {
  const flat = String(text || '').replace(/\s+/g, ' ').trim();
  return flat.length > max ? flat.slice(0, max - 1) + '…' : flat;
}

function orderedVisibleTurns(feed) {
  const unique = [...new Set(feed.turns.values())].filter((view) =>
    feed.isTurnVisible(view),
  );
  return unique.sort((a, b) => a.firstSeq - b.firstSeq);
}

function entrySourceRole(view, input) {
  const role = input?.source?.role || view?.source?.role || 'user';
  return role === 'peer' ? 'peer' : 'user';
}

// Prefer the input's own rect so multiple inputs/steers within one tall turn
// resolve individually; fall back to the sized .turn container only when the
// child sits inside a content-visibility:auto skipped subtree (empty 0x0 rect).
function entryRectTop(entry) {
  const flashEl = entry?.flashEl;
  if (flashEl && typeof flashEl.getBoundingClientRect === 'function') {
    const rect = flashEl.getBoundingClientRect();
    const skipped =
      !rect ||
      (typeof flashEl.getClientRects === 'function'
        ? flashEl.getClientRects().length === 0
        : !(rect.width > 0 || rect.height > 0));
    if (!skipped) {
      return rect.top;
    }
  }
  const root = entry?.view?.root;
  if (typeof root?.getBoundingClientRect === 'function') {
    return root.getBoundingClientRect().top;
  }
  return null;
}

function syncListActive(list, idx, scrollList) {
  const buttons = list.children || [];
  for (let i = 0; i < buttons.length; i++) {
    buttons[i].classList.toggle('active', i === idx);
  }
  const active = buttons[idx];
  if (scrollList && active && typeof active.scrollIntoView === 'function') {
    active.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
}

export function shouldStepPromptNav(
  ev,
  {
    paletteOpen = false,
    dashboardOpen = false,
    rollbackOpen = false,
    modalOpen = false,
  } = {},
) {
  if (
    !ev?.altKey ||
    ev.metaKey ||
    ev.ctrlKey ||
    paletteOpen ||
    dashboardOpen ||
    rollbackOpen ||
    modalOpen
  ) {
    return false;
  }
  if (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown') {
    return false;
  }
  const target = ev.target;
  if (
    target?.closest?.(
      '#dashboardSheet, #wsRollbackOverlay, #modelCfgOverlay, input, textarea, select, [contenteditable="true"]',
    )
  ) {
    return false;
  }
  // Allow Alt+↑/↓ when focus sits on prompt-nav buttons inside #wsDrawer,
  // while leaving other drawer panes and text inputs untouched.
  if (target?.closest?.('#wsDrawer') && !target?.closest?.('#promptNav')) {
    return false;
  }
  return true;
}

function unpinScroller(scroller) {
  if (!scroller) {
    return;
  }
  if (typeof scroller.unpin === 'function') {
    scroller.unpin();
    return;
  }
  scroller.cancelBottomSettle?.();
  scroller.pinned = false;
  if (scroller.state) {
    scroller.state = { ...scroller.state, lastGesture: 'NONE' };
  }
}

export class PromptNavigator {
  constructor(doc, feedEl, navEl = null, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks || {};
    this.feedEl = feedEl;
    this.feed = null;
    this.items = [];
    this.peerItems = [];
    this.activeIdx = -1;
    this.activePeerIdx = -1;
    this.peerExpanded = false;
    this.sig = '';
    this._jumpAnchor = null;
    this.flashTimer = null;
    this.flashedEl = null;
    this.spyQueued = false;
    this.root = navEl || doc.createElement('aside');
    if (!navEl) {
      this.root.className = 'prompt-nav';
    }
    this.root.setAttribute('aria-label', '我的输入索引');

    const head = doc.createElement('div');
    head.className = 'prompt-nav-head';
    const title = doc.createElement('span');
    title.className = 'prompt-nav-title';
    title.textContent = '我的输入';
    this.count = doc.createElement('span');
    this.count.className = 'prompt-nav-count';
    const prev = doc.createElement('button');
    prev.type = 'button';
    prev.className = 'icon-btn prompt-nav-step';
    prev.textContent = '↑';
    prev.title = '上一条输入 (Alt+↑)';
    prev.setAttribute('aria-label', '上一条输入');
    prev.onclick = () => this.step(-1);
    const next = doc.createElement('button');
    next.type = 'button';
    next.className = 'icon-btn prompt-nav-step';
    next.textContent = '↓';
    next.title = '下一条输入 (Alt+↓)';
    next.setAttribute('aria-label', '下一条输入');
    next.onclick = () => this.step(1);
    head.append(title, this.count, prev, next);

    this.list = doc.createElement('div');
    this.list.className = 'prompt-nav-list';

    this.peerSection = doc.createElement('div');
    this.peerSection.className = 'prompt-nav-peer hidden';
    this.peerToggle = doc.createElement('button');
    this.peerToggle.type = 'button';
    this.peerToggle.className = 'prompt-nav-peer-toggle';
    this.peerToggle.setAttribute('aria-expanded', 'false');
    const peerLabel = doc.createElement('span');
    peerLabel.className = 'prompt-nav-peer-label';
    peerLabel.textContent = '分身回调';
    this.peerChevron = doc.createElement('span');
    this.peerChevron.className = 'prompt-nav-peer-chev';
    this.peerChevron.setAttribute('aria-hidden', 'true');
    this.peerChevron.textContent = '▸';
    this.peerCount = doc.createElement('span');
    this.peerCount.className = 'prompt-nav-peer-count';
    this.peerToggle.append(peerLabel, this.peerChevron, this.peerCount);
    this.peerToggle.onclick = () => this.togglePeer();
    this.peerList = doc.createElement('div');
    this.peerList.className = 'prompt-nav-peer-list hidden';
    this.peerSection.append(this.peerToggle, this.peerList);

    if (!navEl || !this.root.querySelector?.('.prompt-nav-head')) {
      this.root.append(head, this.list, this.peerSection);
    }
    const parent = this.root.parentNode;
    const closed = parent
      ? parent.classList.contains('prompt-nav-closed')
      : Boolean(this.hooks.onToggle);
    this.syncToggleBtn(this.isWide() ? !closed : this.root.classList.contains('is-open'));
    this.feedEl.addEventListener?.('scroll', () => this.scheduleSpy());
  }

  isWide() {
    if (typeof this.hooks.isWide === 'function') {
      return Boolean(this.hooks.isWide());
    }
    const win = this.doc.defaultView || globalThis.window;
    return Boolean(
      win?.matchMedia?.('(min-width: 1680px)')?.matches ??
        (win?.innerWidth || 0) >= 1680,
    );
  }

  syncToggleBtn(expanded) {
    const btn = this.doc.getElementById?.('promptNavBtn');
    btn?.classList.toggle('active', expanded);
    btn?.setAttribute('aria-expanded', String(expanded));
  }

  toggle() {
    if (this.hooks.onToggle) {
      this.hooks.onToggle();
      return;
    }
    const body = this.root.parentNode;
    if (!body) {
      return;
    }
    if (this.isWide()) {
      const closed = body.classList.toggle('prompt-nav-closed');
      this.syncToggleBtn(!closed);
      return;
    }
    const open = body.classList.toggle('prompt-nav-open');
    this.root.classList.toggle('is-open', open);
    this.syncToggleBtn(open);
  }

  closeOverlay() {
    if (this.hooks.onCloseOverlay) {
      this.hooks.onCloseOverlay();
      return;
    }
    this.root.parentNode?.classList.remove('prompt-nav-open');
    this.root.classList.remove('is-open');
    this.syncToggleBtn(false);
  }

  collect(feed) {
    const user = [];
    const peer = [];
    for (const view of orderedVisibleTurns(feed)) {
      const inputs = view.userInputs || [];
      for (const input of inputs) {
        const role = entrySourceRole(view, input);
        const entry = { view, input, flashEl: input.el, role };
        if (role === 'peer') {
          peer.push(entry);
        } else {
          user.push(entry);
        }
      }
      // Structured dispatches render as DispatchCard instead of a user-line.
      // Index peer-originated cards by the card's own source even if the user
      // has steered that task (which adds userInputs to the same turn).
      const card = view.dispatchCard;
      // A rendered DispatchCard is always a peer-originated dispatch, even if
      // a later folded [Decision ...] child changed the view's source metadata.
      const seenPeerTexts = new Set();
      if (card?.root) {
        const text =
          String(card.state?.goal || '').trim() || String(view.promptText || '');
        if (text) seenPeerTexts.add(text);
        peer.push({
          view,
          input: {
            el: card.root,
            text,
            isSteer: false,
            isDispatch: true,
            source: view.source,
          },
          flashEl: card.root,
          role: 'peer',
        });
      }
      // Always scan .peer-input-line in parallel with the DispatchCard: folded
      // children / need_decision / consult prompts can add peer lines to the
      // same view. Skip lines already covered by the card (node/text dup).
      const peerLines = view.root.querySelectorAll?.('.peer-input-line') || [];
      for (const el of Array.from(peerLines)) {
        if (card?.root && (card.root === el || card.root.contains?.(el))) {
          continue;
        }
        const text = String(
          el.querySelector?.('.peer-input-line-text')?.textContent
          || el.textContent
          || view.promptText
          || '',
        );
        if (text && seenPeerTexts.has(text)) continue;
        if (text) seenPeerTexts.add(text);
        peer.push({
          view,
          input: {
            el,
            text,
            isSteer: false,
            source: {
              role: 'peer',
              senderSpecialist: el.dataset?.sender || '分身',
            },
          },
          flashEl: el,
          role: 'peer',
        });
      }
    }
    return { user, peer };
  }

  buildUserItem(entry, idx) {
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = 'prompt-nav-item';
    if (entry.input.isSteer) {
      btn.classList.add('is-steer');
    }
    const num = this.doc.createElement('span');
    num.className = 'prompt-nav-num';
    num.textContent = '#' + String(idx + 1);
    const text = this.doc.createElement('span');
    text.className = 'prompt-nav-text';
    text.textContent = compactSnippet(entry.input.text) || '(空消息)';
    btn.title = entry.input.text;
    btn.append(num, text);
    btn.onclick = () => this.jumpTo(idx);
    return btn;
  }

  buildPeerItem(entry, idx) {
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = 'prompt-nav-item is-peer';
    const from = this.doc.createElement('span');
    from.className = 'prompt-nav-from';
    from.textContent = entry.input.source?.senderSpecialist || '分身';
    const text = this.doc.createElement('span');
    text.className = 'prompt-nav-text';
    text.textContent = compactSnippet(entry.input.text) || '(空回调)';
    btn.title = entry.input.text || from.textContent;
    btn.append(from, text);
    btn.onclick = () => this.jumpToPeer(idx);
    return btn;
  }

  isOverlayMode() {
    if (this.isWide()) {
      return false;
    }
    if (typeof this.hooks.isOverlayOpen === 'function') {
      return Boolean(this.hooks.isOverlayOpen());
    }
    return true;
  }

  syncPeerSection(findEntry = () => -1) {
    const peers = this.peerItems;
    this.peerSection.classList.toggle('hidden', peers.length === 0);
    if (!peers.length) {
      this.peerExpanded = false;
      this.activePeerIdx = -1;
      this.peerCount.textContent = '';
      this.peerChevron.textContent = '▸';
      this.peerToggle.setAttribute('aria-expanded', 'false');
      this.peerList.replaceChildren();
      this.peerList.classList.add('hidden');
      return;
    }
    const prevScroll = this.peerList.scrollTop;
    const peerButtons = Array.from(this.peerList.children || []);
    const focusedIdx = peerButtons.indexOf(this.doc.activeElement);
    const focusedEntry =
      focusedIdx >= 0 ? this._renderedPeerEntries?.[focusedIdx] : null;
    this.peerCount.textContent = String(peers.length);
    this.peerChevron.textContent = this.peerExpanded ? '▾' : '▸';
    this.peerToggle.setAttribute('aria-expanded', String(this.peerExpanded));
    this.peerToggle.title = this.peerExpanded ? '收起分身回调' : '展开分身回调';
    this.peerList.classList.toggle('hidden', !this.peerExpanded);
    this.peerList.replaceChildren();
    this._renderedPeerEntries = [];
    if (this.peerExpanded) {
      peers.forEach((entry, idx) => {
        const btn = this.buildPeerItem(entry, idx);
        btn.classList.toggle('active', idx === this.activePeerIdx);
        this.peerList.appendChild(btn);
        this._renderedPeerEntries.push(entry);
      });
      this.peerList.scrollTop = prevScroll;
      if (focusedEntry) {
        const nextIdx = findEntry(peers, focusedEntry);
        this.peerList.children[nextIdx]?.focus?.({ preventScroll: true });
      }
    }
  }

  togglePeer() {
    if (!this.peerItems.length) {
      return;
    }
    this.peerExpanded = !this.peerExpanded;
    this.syncPeerSection();
  }

  sync(feed) {
    this.feed = feed;
    const { user, peer } = this.collect(feed);
    const entrySig = (e) =>
      e.view.key +
      ':' +
      e.role +
      ':' +
      String(e.input.isSteer) +
      ':' +
      String(e.input.source?.senderSpecialist || '') +
      ':' +
      e.input.text;
    const sig =
      user.map(entrySig).join('|') + '||' + peer.map(entrySig).join('|');
    this.count.textContent = user.length ? String(user.length) : '';
    const inner = feed?.inner || null;
    const prevInner = this._syncedInner;
    const detached =
      this.items.some((e) => e.flashEl && e.flashEl.isConnected === false) ||
      this.peerItems.some((e) => e.flashEl && e.flashEl.isConnected === false);
    if (sig === this.sig && inner === prevInner && !detached) {
      // restoreViewScroll() may leave scrollTop at 0 (emitting no scroll
      // event) when switching back to a thread parked at the top.
      if (feed?.domReady) {
        this.updateSpy();
      }
      return;
    }
    const prevScroll = this.list.scrollTop;
    const listButtons = Array.from(this.list.children || []);
    const focusedIdx = listButtons.indexOf(this.doc.activeElement);
    const focusedEntry = focusedIdx >= 0 ? this.items[focusedIdx] : null;
    const prevUserEntry = this.items[this.activeIdx] || null;
    const prevPeerEntry = this.peerItems[this.activePeerIdx] || null;
    // Prefer live DOM identity so identical steer texts ("继续", "继续")
    // keep the exact occurrence; fall back to content after a full reload.
    const findEntry = (list, prev) => {
      if (!prev) {
        return -1;
      }
      const byEl = list.findIndex((e) => e.input.el === prev.input.el);
      if (byEl >= 0) {
        return byEl;
      }
      return list.findIndex(
        (e) =>
          e.view.key === prev.view.key &&
          e.input.text === prev.input.text &&
          Boolean(e.input.isSteer) === Boolean(prev.input.isSteer),
      );
    };
    if (inner !== prevInner) {
      this._jumpAnchor = null;
    }
    this._syncedInner = inner;
    this.sig = sig;
    this.items = user;
    this.peerItems = peer;
    this.list.replaceChildren();
    user.forEach((entry, idx) => {
      this.list.appendChild(this.buildUserItem(entry, idx));
    });
    this.list.scrollTop = prevScroll;
    if (focusedEntry) {
      const nextIdx = findEntry(user, focusedEntry);
      this.list.children[nextIdx]?.focus?.({ preventScroll: true });
    }
    if (prevPeerEntry) {
      this.activePeerIdx = findEntry(peer, prevPeerEntry);
    }
    this.syncPeerSection(findEntry);
    if (!user.length) {
      this.activeIdx = -1;
    } else if (inner !== prevInner || this.feed?.scroller?.pinned) {
      this.setActive(user.length - 1, { scrollList: false });
    } else {
      const idx = prevUserEntry
        ? findEntry(user, prevUserEntry)
        : this.activeIdx;
      this.setActive(Math.min(idx, user.length - 1), { scrollList: false });
    }
    if (feed?.domReady) {
      this.updateSpy();
    } else {
      this.scheduleSpy();
    }
  }

  flash(el) {
    // Only clear our own previous target; FindBar may be highlighting other
    // nodes with the same class.
    if (this.flashedEl) {
      this.flashedEl.classList.remove(ANCHOR_TARGET_CLASS);
    }
    void el.offsetWidth;
    el.classList.add(ANCHOR_TARGET_CLASS);
    this.flashedEl = el;
    if (this.flashTimer) {
      clearTimeout(this.flashTimer);
    }
    this.flashTimer = setTimeout(() => {
      el.classList.remove(ANCHOR_TARGET_CLASS);
      if (this.flashedEl === el) {
        this.flashedEl = null;
      }
    }, 1600);
    this.flashTimer?.unref?.();
  }

  anchorUserForPeer(entry) {
    if (!this.items.length) {
      return;
    }
    const peerTop = entryRectTop(entry);
    let anchor = -1;
    for (let i = 0; i < this.items.length; i++) {
      const item = this.items[i];
      const itemTop = peerTop !== null ? entryRectTop(item) : null;
      const atOrAbove =
        peerTop !== null && itemTop !== null
          ? itemTop <= peerTop
          : item.view.firstSeq <= entry.view.firstSeq;
      if (atOrAbove) {
        anchor = i;
      } else {
        break;
      }
    }
    this.setActive(anchor);
  }

  scrollToEntry(entry, kind, index, onPlaced = null) {
    if (entry?.view?.deferRender) {
      entry.view.flushDeferredBody?.();
      if (entry.view.root?.style) entry.view.root.style.containIntrinsicSize = '';
    }
    const el = entry.flashEl;
    const scroller = this.feed?.scroller;
    const block = entry.input.isDispatch ? 'center' : 'start';
    const place = () => {
      if (el.isConnected === false) {
        return;
      }
      if (typeof el.scrollIntoView === 'function') {
        el.scrollIntoView({ behavior: 'instant', block });
      } else {
        const top = el.offsetTop ?? el.parentNode?.offsetTop ?? 0;
        this.feedEl.scrollTop = Math.max(0, top - 12);
      }
    };
    const runPlace = () => {
      unpinScroller(scroller);
      if (scroller?.runProgrammatic) {
        scroller.runProgrammatic(place);
      } else {
        place();
      }
      onPlaced?.();
      // Remember the explicit jump target so a short tail (already at max
      // scrollTop, target still below the 96px spy line) keeps its anchor
      // across sync/new callbacks until the user actually scrolls.
      this._jumpAnchor = {
        kind,
        index,
        el,
        scrollTop: this.feedEl?.scrollTop ?? 0,
      };
    };
    runPlace();
    this.flash(el);
    // Offscreen content-visibility:auto turns materialize during the jump;
    // re-align once on the next frame and re-assert the chosen item so
    // scroll-spy cannot overwrite the anchor with pre-materialization rects.
    const raf =
      this.doc.defaultView?.requestAnimationFrame ||
      globalThis.requestAnimationFrame;
    raf?.(runPlace);
    if (this.isOverlayMode()) {
      this.closeOverlay();
    }
  }

  jumpTo(idx) {
    if (!this.items.length) {
      return;
    }
    const clamped = Math.max(0, Math.min(this.items.length - 1, idx));
    this.scrollToEntry(this.items[clamped], 'user', clamped, () =>
      this.setActive(clamped),
    );
  }

  jumpToPeer(idx) {
    if (!this.peerItems.length) {
      return;
    }
    const clamped = Math.max(0, Math.min(this.peerItems.length - 1, idx));
    const entry = this.peerItems[clamped];
    this.scrollToEntry(entry, 'peer', clamped, () => {
      this.setActivePeer(clamped);
      // Keep the user-input anchor aligned with the located callback so a
      // follow-up Alt+↑/↓ steps relative to this spot (-1 = before #1).
      this.anchorUserForPeer(entry);
    });
  }

  step(delta) {
    if (!this.items.length) {
      return;
    }
    let base = this.activeIdx;
    if (base < 0) {
      base = delta > 0 ? -1 : this.items.length;
    }
    this.jumpTo(base + delta);
  }

  setActive(idx, { scrollList = true } = {}) {
    this.activeIdx = idx;
    syncListActive(this.list, idx, scrollList);
  }

  setActivePeer(idx, { scrollList = true } = {}) {
    this.activePeerIdx = idx;
    syncListActive(this.peerList, idx, scrollList);
  }

  scheduleSpy() {
    if (this.spyQueued) {
      return;
    }
    this.spyQueued = true;
    const raf = globalThis.requestAnimationFrame || ((fn) => fn());
    raf(() => {
      this.spyQueued = false;
      this.updateSpy();
    });
  }

  updateSpy() {
    if (!this.items.length && !this.peerItems.length) {
      return;
    }
    // Live follow at the bottom always wins over a remembered jump (e.g. a
    // new message arrives after jumping in a short thread, or the user clicks
    // the "↓ 新消息" pill after locating a callback).
    if (this.feed?.scroller?.pinned) {
      this._jumpAnchor = null;
      if (this.items.length && this.activeIdx !== this.items.length - 1) {
        this.setActive(this.items.length - 1);
      }
      if (this.activePeerIdx !== -1) {
        this.setActivePeer(-1);
      }
      return;
    }
    const jump = this._jumpAnchor;
    if (jump) {
      const moved = Math.abs(
        (this.feedEl?.scrollTop ?? 0) - jump.scrollTop,
      );
      if (jump.el?.isConnected === false || moved > 2) {
        this._jumpAnchor = null;
      } else {
        const list = jump.kind === 'peer' ? this.peerItems : this.items;
        const idx = list.findIndex((e) => e.flashEl === jump.el);
        if (idx >= 0) {
          jump.index = idx;
          if (jump.kind === 'peer') {
            if (idx !== this.activePeerIdx) {
              this.setActivePeer(idx, { scrollList: this.peerExpanded });
            }
            this.anchorUserForPeer(list[idx]);
          } else {
            if (idx !== this.activeIdx) {
              this.setActive(idx);
            }
            if (this.activePeerIdx !== -1) {
              this.setActivePeer(-1);
            }
          }
          return;
        }
        this._jumpAnchor = null;
      }
    }
    if (typeof this.feedEl.getBoundingClientRect !== 'function') {
      return;
    }
    const feedRect = this.feedEl.getBoundingClientRect();
    const line = feedRect.top + 96;
    // Read phase: memoize all entry rects up front so active-class writes
    // below never interleave with layout reads.
    const rectCache = new Map();
    const cachedRectTop = (entry) => {
      if (!rectCache.has(entry)) {
        rectCache.set(entry, entryRectTop(entry));
      }
      return rectCache.get(entry);
    };
    for (const entry of [...this.items, ...this.peerItems]) {
      cachedRectTop(entry);
    }
    const scan = (list) => {
      let idx = -1;
      let top = Number.NEGATIVE_INFINITY;
      for (let i = 0; i < list.length; i++) {
        const rectTop = cachedRectTop(list[i]);
        if (rectTop === null) {
          return { idx: -1, top };
        }
        if (rectTop <= line) {
          idx = i;
          top = rectTop;
        } else {
          break;
        }
      }
      return { idx, top };
    };
    const userHit = scan(this.items);
    const peerHit = scan(this.peerItems);
    // Short tail already at max scroll with every input below the spy line:
    // fall back to the last visible entry rather than leaving no anchor.
    const el = this.feedEl;
    const atBottom =
      el.scrollHeight - el.scrollTop - el.clientHeight <= 2;
    if (atBottom && userHit.idx < 0 && peerHit.idx < 0) {
      const lastUser = this.items[this.items.length - 1];
      const lastPeer = this.peerItems[this.peerItems.length - 1];
      const usePeer =
        lastPeer &&
        (!lastUser ||
          (cachedRectTop(lastPeer) ?? 0) >= (cachedRectTop(lastUser) ?? 0));
      if (usePeer) {
        this.setActivePeer(this.peerItems.length - 1, {
          scrollList: this.peerExpanded,
        });
        this.anchorUserForPeer(lastPeer);
      } else if (lastUser) {
        if (this.activeIdx !== this.items.length - 1) {
          this.setActive(this.items.length - 1);
        }
        if (this.activePeerIdx !== -1) {
          this.setActivePeer(-1);
        }
      }
      return;
    }
    // Always retain the nearest user input above the viewport line as the
    // step() anchor and rail highlight (-1 when above #1).
    const nextUser = userHit.idx;
    if (this.items.length && nextUser !== this.activeIdx) {
      this.setActive(nextUser);
    }
    const nextPeer =
      peerHit.idx >= 0 && peerHit.top >= userHit.top ? peerHit.idx : -1;
    if (nextPeer !== this.activePeerIdx) {
      this.setActivePeer(nextPeer, {
        scrollList: this.peerExpanded && nextPeer >= 0,
      });
    }
  }
}
