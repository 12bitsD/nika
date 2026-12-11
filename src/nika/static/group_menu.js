function makeItem(doc, label, onPick, opts = {}) {
  const btn = doc.createElement('button');
  btn.type = 'button';
  btn.className = 'th-menu-item' + (opts.danger ? ' danger' : '');
  btn.setAttribute('role', 'menuitem');
  const text = doc.createElement('span');
  text.textContent = label;
  btn.appendChild(text);
  if (opts.subtext) {
    const sub = doc.createElement('span');
    sub.className = 'th-menu-sub';
    sub.textContent = opts.subtext;
    btn.appendChild(sub);
  }
  if (opts.title) {
    btn.title = opts.title;
  }
  if (opts.current) {
    btn.setAttribute('aria-current', 'true');
    btn.classList.add('current');
  }
  btn.onclick = (e) => {
    e.stopPropagation();
    onPick();
  };
  return btn;
}

function makeDivider(doc) {
  const div = doc.createElement('div');
  div.className = 'th-menu-sep';
  div.setAttribute('role', 'separator');
  return div;
}

function makeLabel(doc, text) {
  const el = doc.createElement('div');
  el.className = 'th-menu-label';
  el.setAttribute('role', 'presentation');
  el.textContent = text;
  return el;
}

function menuButtonFor(anchor) {
  if (!anchor) {
    return null;
  }
  if (
    anchor.classList?.contains('th-menu-btn') ||
    anchor.classList?.contains('th-group-menu-btn')
  ) {
    return anchor;
  }
  return (
    anchor.querySelector?.('.th-menu-btn') ||
    anchor.querySelector?.('.th-group-menu-btn') ||
    null
  );
}

export class GroupMenuController {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.overlay = doc.getElementById('groupMenuOverlay');
    this.card = doc.getElementById('groupMenuCard');
    this.items = [];
    this.index = 0;
    this.trigger = null;
    this.triggerBtn = null;
    this.bound = false;
  }

  bind() {
    if (this.bound || !this.overlay) {
      return;
    }
    this.bound = true;
    this.overlay.addEventListener('mousedown', (e) => {
      if (e.target === this.overlay) {
        this.close();
      }
    });
    this.overlay.addEventListener('click', (e) => {
      if (e.target === this.overlay) {
        this.close();
      }
    });
    this.overlay.addEventListener('keydown', (e) => {
      this.handleKey(e);
    });
    this.overlay.addEventListener('contextmenu', (e) => {
      e.preventDefault();
    });
    const dismiss = () => {
      if (this.isOpen()) {
        this.close({ restoreFocus: false });
      }
    };
    for (const el of [
      this.doc.getElementById('threadList'),
      this.doc.getElementById('mThreadList'),
      this.doc.querySelector?.('.side-scroll'),
    ]) {
      el?.addEventListener?.('scroll', dismiss, { passive: true });
    }
    globalThis.addEventListener?.('resize', dismiss);
  }

  isOpen() {
    return Boolean(
      this.overlay && !this.overlay.classList.contains('hidden'),
    );
  }

  open(items, anchor, coords) {
    if (!this.overlay || !this.card) {
      return;
    }
    this.bind();
    if (anchor) {
      this.trigger = anchor;
    } else if (!this.trigger || !this.isOpen()) {
      this.trigger = this.doc.activeElement || null;
    }
    const nextBtn = menuButtonFor(anchor);
    if (this.triggerBtn && this.triggerBtn !== nextBtn) {
      this.triggerBtn.setAttribute('aria-expanded', 'false');
    }
    this.triggerBtn = nextBtn;
    this.triggerBtn?.setAttribute('aria-expanded', 'true');
    this.card.replaceChildren();
    this.items = [];
    for (const entry of items) {
      if (entry.type === 'sep') {
        this.card.appendChild(makeDivider(this.doc));
      } else if (entry.type === 'label') {
        this.card.appendChild(makeLabel(this.doc, entry.label));
      } else {
        const btn = makeItem(
          this.doc,
          entry.label,
          () => {
            this.close({ restoreFocus: entry.keepFocus !== true });
            entry.run();
          },
          entry,
        );
        this.items.push(btn);
        this.card.appendChild(btn);
      }
    }
    this.overlay.classList.remove('hidden');
    this.overlay.classList.toggle(
      'is-sheet',
      Boolean(this.hooks.isMobile?.()),
    );
    this.position(anchor, coords);
    this.highlight(0);
    this.items[0]?.focus();
  }

  position(anchor, coords) {
    if (!this.card) {
      return;
    }
    if (this.hooks.isMobile?.()) {
      this.card.style.left = '';
      this.card.style.top = '';
      return;
    }
    const winW = globalThis.innerWidth || 1024;
    const winH = globalThis.innerHeight || 768;
    let x = coords?.x;
    let y = coords?.y;
    if (typeof x !== 'number' || typeof y !== 'number') {
      const rect = anchor?.getBoundingClientRect?.();
      x = rect ? rect.right - 180 : 24;
      y = rect ? rect.bottom + 4 : 48;
    }
    const menuW = 210;
    const menuH = Math.max(120, this.items.length * 34 + 20);
    this.card.style.left = Math.max(8, Math.min(x, winW - menuW - 8)) + 'px';
    this.card.style.top = Math.max(8, Math.min(y, winH - menuH - 8)) + 'px';
  }

  highlight(next) {
    if (!this.items.length) {
      return;
    }
    const count = this.items.length;
    this.index = ((next % count) + count) % count;
    this.items.forEach((el, i) => {
      el.classList.toggle('active', i === this.index);
    });
  }

  handleKey(e) {
    if (!this.isOpen()) {
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation?.();
      this.close();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      this.highlight(this.index + 1);
      this.items[this.index]?.focus();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      this.highlight(this.index - 1);
      this.items[this.index]?.focus();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const item = this.items[this.index];
      item?.onclick?.({ stopPropagation() {} });
    } else if (e.key === 'Tab') {
      e.preventDefault();
    }
  }

  close({ restoreFocus = true } = {}) {
    if (!this.isOpen()) {
      return;
    }
    this.overlay.classList.add('hidden');
    const prev = this.trigger;
    this.trigger = null;
    if (this.triggerBtn) {
      this.triggerBtn.setAttribute('aria-expanded', 'false');
      this.triggerBtn = null;
    }
    if (
      restoreFocus &&
      prev &&
      typeof prev.focus === 'function' &&
      prev.isConnected !== false
    ) {
      prev.focus();
    }
  }

  openForThread(tk, anchor, coords) {
    const groups = this.hooks.getGroups?.() || [];
    const currentGid = this.hooks.getThreadGroup?.(tk) || '';
    const items = [{ type: 'label', label: '移动到分组' }];
    for (const g of groups) {
      const gid = g.group_id;
      items.push({
        label: (gid === currentGid ? '✓ ' : '') + g.name,
        current: gid === currentGid,
        run: () => {
          if (gid !== currentGid) {
            this.hooks.onMoveThread?.(tk, gid);
          }
        },
      });
    }
    items.push({
      label: '新建分组…',
      run: () => this.hooks.onCreateGroupForThread?.(tk),
    });
    if (currentGid) {
      items.push({
        label: '移出分组',
        run: () => this.hooks.onMoveThread?.(tk, ''),
      });
    }
    items.push({ type: 'sep' });
    items.push({
      label: '重命名会话',
      keepFocus: true,
      run: () => this.hooks.onRenameThread?.(tk),
    });
    items.push({
      label: '分叉会话',
      run: () => this.hooks.onForkThread?.(tk),
    });
    this.open(items, anchor, coords);
  }

  openForGroup(gid, anchor, coords) {
    this.open(
      [
        {
          label: '在该分组新建对话',
          keepFocus: true,
          run: () => this.hooks.onNewInGroup?.(gid),
        },
        {
          label: '重命名分组',
          keepFocus: true,
          run: () => this.hooks.onRenameGroup?.(gid),
        },
        {
          label: '按活跃时间排序',
          run: () => this.hooks.onSortGroup?.(gid),
        },
        { type: 'sep' },
        {
          label: '解散分组',
          danger: true,
          subtext: '仅解散分组，会话移至未分组',
          title: '仅解散分组，会话移至未分组',
          run: () => this.hooks.onDissolveGroup?.(gid),
        },
      ],
      anchor,
      coords,
    );
  }
}
