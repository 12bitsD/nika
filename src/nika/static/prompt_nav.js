const ANCHOR_TARGET_CLASS = 'is-anchor-target';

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

export class PromptNavigator {
  constructor(doc, feedEl, navEl = null, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks || {};
    this.feedEl = feedEl;
    this.feed = null;
    this.items = [];
    this.activeIdx = -1;
    this.sig = '';
    this.flashTimer = null;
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
    if (!navEl || !this.root.querySelector?.('.prompt-nav-head')) {
      this.root.append(head, this.list);
    }
    const parent = this.root.parentNode;
    const closed = parent
      ? parent.classList.contains('prompt-nav-closed')
      : Boolean(this.hooks.onToggle);
    this.syncToggleBtn(this.isWide() ? !closed : this.root.classList.contains('is-open'));
    this.feedEl.addEventListener?.('scroll', () => this.scheduleSpy());
  }

  isWide() {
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
    const out = [];
    for (const view of orderedVisibleTurns(feed)) {
      for (const input of view.userInputs || []) {
        out.push({ view, input });
      }
    }
    return out;
  }

  buildItem(entry, idx) {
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

  sync(feed) {
    this.feed = feed;
    const entries = this.collect(feed);
    const sig = entries
      .map(
        (e) =>
          e.view.key + ':' + String(e.input.isSteer) + ':' + e.input.text,
      )
      .join('|');
    this.count.textContent = entries.length ? String(entries.length) : '';
    if (sig === this.sig) {
      return;
    }
    this.sig = sig;
    this.items = entries;
    this.list.innerHTML = '';
    entries.forEach((entry, idx) => {
      this.list.appendChild(this.buildItem(entry, idx));
    });
    if (entries.length) {
      this.setActive(entries.length - 1, { scrollList: false });
    } else {
      this.activeIdx = -1;
    }
  }

  flash(el) {
    for (const item of this.items) {
      item.input.el.classList.remove(ANCHOR_TARGET_CLASS);
    }
    void el.offsetWidth;
    el.classList.add(ANCHOR_TARGET_CLASS);
    if (this.flashTimer) {
      clearTimeout(this.flashTimer);
    }
    this.flashTimer = setTimeout(() => {
      el.classList.remove(ANCHOR_TARGET_CLASS);
    }, 1600);
  }

  jumpTo(idx) {
    if (!this.items.length) {
      return;
    }
    const clamped = Math.max(0, Math.min(this.items.length - 1, idx));
    const { input } = this.items[clamped];
    if (this.feed?.scroller) {
      this.feed.scroller.pinned = false;
    }
    if (typeof input.el.scrollIntoView === 'function') {
      input.el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } else {
      const top = input.el.offsetTop ?? input.el.parentNode?.offsetTop ?? 0;
      const apply = () => {
        this.feedEl.scrollTop = Math.max(0, top - 12);
      };
      if (this.feed?.scroller?.runProgrammatic) {
        this.feed.scroller.runProgrammatic(apply);
      } else {
        apply();
      }
    }
    this.flash(input.el);
    this.setActive(clamped);
    if (!this.isWide()) {
      this.closeOverlay();
    }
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
    const buttons = this.list.children || [];
    for (let i = 0; i < buttons.length; i++) {
      buttons[i].classList.toggle('active', i === idx);
    }
    const active = buttons[idx];
    if (scrollList && active && typeof active.scrollIntoView === 'function') {
      active.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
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
    if (!this.items.length) {
      return;
    }
    if (this.feed?.scroller?.pinned) {
      this.setActive(this.items.length - 1);
      return;
    }
    if (typeof this.feedEl.getBoundingClientRect !== 'function') {
      return;
    }
    const feedRect = this.feedEl.getBoundingClientRect();
    const line = feedRect.top + 96;
    let current = 0;
    for (let i = 0; i < this.items.length; i++) {
      const el = this.items[i].input.el;
      if (typeof el.getBoundingClientRect !== 'function') {
        return;
      }
      if (el.getBoundingClientRect().top <= line) {
        current = i;
      } else {
        break;
      }
    }
    if (current !== this.activeIdx) {
      this.setActive(current);
    }
  }
}
