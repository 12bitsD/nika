import { isImeComposing } from './controls.js';
import { AGENTS, SOURCES, THEMES } from './store.js';

const PLACEHOLDERS = {
  sessions: 'search sessions…',
  theme: 'choose a theme…',
  agent: 'choose a specialist…',
  source: 'filter session source…',
  root: 'search sessions, prompts or commands…',
};

export class CommandPalette {
  constructor(doc, els, actions) {
    this.doc = doc;
    this.els = els;
    this.actions = actions;
    this.mode = 'root';
    this.items = [];
    this.index = 0;
    this.slashMatches = [];
    this.slashIndex = 0;
    this.builders = {
      theme: () => this.themeItems(),
      agent: () => this.agentItems(),
      source: () => this.sourceItems(),
      sessions: () => this.actions.sessionItems(),
      root: () => this.rootItems(),
    };
  }

  isOpen() {
    return !this.els.overlay.classList.contains('hidden');
  }

  open(mode = 'root') {
    this.mode = mode;
    this.index = 0;
    this.els.overlay.classList.remove('hidden');
    this.els.input.value = '';
    this.els.input.placeholder = PLACEHOLDERS[mode] || PLACEHOLDERS.root;
    this.render();
    this.els.input.focus();
    if (mode === 'root' || mode === 'sessions') {
      this.actions.refreshThreads();
    }
  }

  close() {
    if (!this.isOpen()) {
      return;
    }
    this.els.overlay.classList.add('hidden');
    this.actions.focusComposer();
  }

  rootItems() {
    return [
      ...this.actions.commands(),
      ...this.actions.starterItems(),
      ...this.actions.sessionItems(),
    ];
  }

  themeItems() {
    const current = this.actions.getContext().theme;
    return THEMES.map((t) => ({
      label: (t.id === current ? '● ' : '○ ') + t.id + ' — ' + t.label,
      hint: t.hint,
      run: () => {
        this.actions.applyTheme(t.id);
        this.close();
      },
    }));
  }

  agentItems() {
    const current = this.actions.getContext().specialist || 'main';
    return AGENTS.map((agent) => ({
      label: '[' + agent + ']' + (current === agent ? ' · current' : ''),
      hint: 'specialist',
      run: () => {
        this.actions.setSpecialist(agent);
        this.close();
      },
    }));
  }

  sourceItems() {
    return SOURCES.map((s) => ({
      label: s.label,
      hint: s.id || 'all',
      run: () => {
        this.actions.selectSource(s.id);
        this.open('sessions');
      },
    }));
  }

  collectItems() {
    const builder = this.builders[this.mode] || this.builders.root;
    const query = this.els.input.value.trim().toLowerCase();
    const all = builder();
    if (!query) {
      return all;
    }
    return all.filter((it) => {
      if (it.serverQuery && it.serverQuery === query) {
        return true;
      }
      return (it.label + ' ' + it.hint).toLowerCase().includes(query);
    });
  }

  render() {
    this.items = this.collectItems();
    const maxIdx = Math.max(0, this.items.length - 1);
    this.index = Math.max(0, Math.min(this.index, maxIdx));
    const list = this.els.list;
    list.innerHTML = '';
    if (!this.items.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'palette-section';
      empty.textContent = 'no matches';
      list.appendChild(empty);
      return;
    }
    let lastSection = '';
    this.items.forEach((item, i) => {
      const showSection =
        item.section && item.section !== lastSection && this.mode === 'root';
      if (showSection) {
        lastSection = item.section;
        const sec = this.doc.createElement('div');
        sec.className = 'palette-section';
        sec.textContent = item.section;
        list.appendChild(sec);
      }
      list.appendChild(this.buildRow(item, i, list));
    });
    const active = list.querySelector('.palette-item.active');
    if (active && active.scrollIntoView) {
      active.scrollIntoView({ block: 'nearest' });
    }
  }

  buildRow(item, i, list) {
    const row = this.doc.createElement('div');
    row.className = 'palette-item' + (i === this.index ? ' active' : '');
    row.setAttribute('role', 'option');
    const main = this.doc.createElement('span');
    main.className = 'item-main';
    main.textContent = item.label;
    const hint = this.doc.createElement('span');
    hint.className = 'item-hint';
    hint.textContent = item.hint || '';
    row.append(main, hint);
    row.onmouseenter = () => {
      this.index = i;
      list.querySelectorAll('.palette-item').forEach((el, j) => {
        el.classList.toggle('active', j === i);
      });
    };
    row.onclick = () => {
      item.run();
    };
    return row;
  }

  handleKey(event) {
    if (isImeComposing(event)) {
      return;
    }
    const key = event.key;
    if (key === 'ArrowDown') {
      event.preventDefault();
      this.index = Math.min(this.index + 1, this.items.length - 1);
      this.render();
    } else if (key === 'ArrowUp') {
      event.preventDefault();
      this.index = Math.max(this.index - 1, 0);
      this.render();
    } else if (key === 'Enter') {
      event.preventDefault();
      this.items[this.index]?.run();
    } else if (key === 'Escape') {
      event.preventDefault();
      event.stopPropagation?.();
      this.backOrClose();
    }
  }

  backOrClose() {
    if (this.mode !== 'root') {
      this.open('root');
      return;
    }
    this.close();
  }

  updateSlash(value) {
    const isCommand =
      value.startsWith('/') && !value.includes('\n') && !value.includes(' ');
    if (!isCommand) {
      this.hideSlash();
      return;
    }
    const prefix = value.trim();
    this.slashMatches = this.actions
      .slashCommands()
      .filter((c) => c.cmd.trim().startsWith(prefix));
    this.slashIndex = 0;
    this.renderSlash();
  }

  renderSlash() {
    const menu = this.els.slashMenu;
    if (!this.slashMatches.length) {
      this.hideSlash();
      return;
    }
    menu.innerHTML = '';
    this.slashMatches.forEach((c, i) => {
      const row = this.doc.createElement('div');
      row.className = 'slash-item' + (i === this.slashIndex ? ' active' : '');
      const cmd = this.doc.createElement('span');
      cmd.className = 'cmd';
      cmd.textContent = c.cmd.trim();
      const desc = this.doc.createElement('span');
      desc.className = 'muted';
      desc.textContent = c.desc;
      row.append(cmd, desc);
      row.onmousedown = (e) => {
        e.preventDefault();
        this.pickSlash(i);
      };
      menu.appendChild(row);
    });
    menu.classList.remove('hidden');
  }

  hideSlash() {
    this.slashMatches = [];
    this.els.slashMenu.classList.add('hidden');
  }

  pickSlash(i) {
    const command = this.slashMatches[i];
    if (!command) {
      return;
    }
    this.actions.clearComposer();
    command.run();
  }

  moveSlash(delta) {
    const count = this.slashMatches.length;
    this.slashIndex = (this.slashIndex + delta + count) % count;
    this.renderSlash();
  }

  handleSlashKey(event) {
    if (!this.slashMatches.length) {
      return false;
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      this.moveSlash(1);
      return true;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      this.moveSlash(-1);
      return true;
    }
    if (event.key === 'Tab') {
      event.preventDefault();
      this.pickSlash(this.slashIndex);
      return true;
    }
    if (event.key === 'Enter' && !event.shiftKey && !isImeComposing(event)) {
      event.preventDefault();
      this.pickSlash(this.slashIndex);
      return true;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation?.();
      this.hideSlash();
      return true;
    }
    return false;
  }
}
