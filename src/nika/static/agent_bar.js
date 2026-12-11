import { postControl } from './controls.js';

const HIDDEN_AGENTS = new Set(['wish']);

const CLOSED_STATES = new Set(['stopped', 'interrupted', 'archived']);
const SETTLED_KINDS = new Set(['final', 'agent_report', 'error']);

const STATUS_MARKS = Object.freeze({ running: ' ●', waiting: ' !' });

export class AgentBar {
  constructor(doc, el, hooks) {
    this.doc = doc;
    this.el = el;
    this.hooks = hooks;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    this.focus = 'main';
    this.threadKey = '';
    this.switchSeq = 0;
    this.renderedSig = null;
    this.buttons = new Map();
  }

  reset(threadKey) {
    this.threadKey = threadKey;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    this.consultSessions = new Set();
    this.focus = 'main';
    this.switchSeq = 0;
    this.buttons.clear();
    this.render();
  }

  activeSessionId() {
    return this.sessions.get(this.focus) || '';
  }

  load(data) {
    const rawFocus = data.focus_specialist || 'main';
    this.focus = HIDDEN_AGENTS.has(rawFocus) ? 'main' : rawFocus;
    this.agents = new Map();
    this.sessions = new Map();
    this.consultSessions = new Set();
    for (const t of data.turns || []) {
      if (t.kind === 'consult' && t.session_id) {
        this.consultSessions.add(t.session_id);
      }
    }
    for (const a of data.agents || []) {
      if (HIDDEN_AGENTS.has(a.specialist)) {
        continue;
      }
      this.agents.set(a.specialist, a.status || 'idle');
      if (a.session_id) {
        this.sessions.set(a.specialist, a.session_id);
      }
    }
    this.agents.set(this.focus, this.agents.get(this.focus) || 'idle');
    this.render();
    this.hooks.onFocus(this.focus);
  }

  trackSession(ev) {
    if (!ev.specialist || !ev.session_id) {
      return;
    }
    if (ev.kind === 'task_started' && ev.payload?.kind === 'consult') {
      this.consultSessions.add(ev.session_id);
      return;
    }
    if (this.consultSessions.has(ev.session_id)) {
      return;
    }
    const isNew = this.sessions.get(ev.specialist) !== ev.session_id;
    this.sessions.set(ev.specialist, ev.session_id);
    if (isNew) {
      this.hooks.onSession?.(ev.specialist, ev.session_id);
    }
  }

  statusForEvent(ev) {
    if (ev.kind === 'need_decision') {
      return 'waiting';
    }
    if (!SETTLED_KINDS.has(ev.kind)) {
      return 'running';
    }
    return ev.kind === 'error' ? 'failed' : 'done';
  }

  applyEvent(ev) {
    if (HIDDEN_AGENTS.has(ev?.specialist)) {
      return;
    }
    this.trackSession(ev);
    if (ev.kind === 'state_sync') {
      this.applySync(ev.payload || {});
    } else if (ev.specialist) {
      const known = this.agents.has(ev.specialist);
      if (ev.kind !== 'text_delta' || !known) {
        this.agents.set(ev.specialist, this.statusForEvent(ev));
      }
    }
    this.render();
  }

  applySwitchSync(payload) {
    if (
      payload.state !== 'switched' ||
      !payload.specialist ||
      HIDDEN_AGENTS.has(payload.specialist)
    ) {
      return;
    }
    const known = this.agents.get(payload.specialist);
    this.agents.set(payload.specialist, known || 'idle');
    if (payload.source !== 'web') {
      return;
    }
    if (this.switchSeq > 0 && payload.specialist !== this.focus) {
      return;
    }
    if (this.focus === payload.specialist) {
      return;
    }
    this.focus = payload.specialist;
    this.hooks.onFocus(this.focus);
  }

  applySync(payload) {
    this.applySwitchSync(payload);
    if (CLOSED_STATES.has(payload.state)) {
      for (const [k, v] of this.agents) {
        if (v === 'running') {
          this.agents.set(k, 'done');
        }
      }
    }
  }

  async switchTo(spec) {
    const target = !spec || HIDDEN_AGENTS.has(spec) ? 'main' : spec;
    if (!this.threadKey || (target === this.focus && this.agents.has(target))) {
      return;
    }
    this.switchSeq += 1;
    this.focus = target;
    this.agents.set(target, this.agents.get(target) || 'idle');
    this.render();
    this.hooks.onFocus(this.focus);
    try {
      await postControl(this.threadKey, { action: 'switch', target });
    } finally {
      this.switchSeq = Math.max(0, this.switchSeq - 1);
    }
  }

  render() {
    const show = this.agents.size > 0;
    const specs = show ? [...this.agents.keys()] : [];
    const entries = specs.map((k) => k + ':' + this.agents.get(k)).join(',');
    const sig = show ? this.focus + '|' + entries : '';
    if (sig === this.renderedSig) {
      return;
    }
    this.renderedSig = sig;
    this.el.classList.toggle('hidden', !show);
    if (!show) {
      this.buttons.clear();
      this.el.replaceChildren();
      return;
    }
    const desired = [];
    specs.forEach((spec, idx) => {
      const status = this.agents.get(spec);
      const active = spec === this.focus;
      let btn = this.buttons.get(spec);
      if (!btn) {
        btn = this.doc.createElement('button');
        btn.type = 'button';
        btn.setAttribute('role', 'tab');
        btn.dataset.agent = spec;
        btn.onclick = () => {
          void this.switchTo(spec);
        };
        btn.onkeydown = (e) => {
          if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') {
            return;
          }
          e.preventDefault();
          const order = [...this.agents.keys()];
          const cur = order.indexOf(spec);
          const step = e.key === 'ArrowRight' ? 1 : -1;
          const next = order[(cur + step + order.length) % order.length];
          void this.switchTo(next);
          this.buttons.get(next)?.focus?.({ preventScroll: true });
        };
        this.buttons.set(spec, btn);
      }
      const cls = 'agent-tab' + (active ? ' active' : '');
      if (btn.className !== cls) {
        btn.className = cls;
      }
      const sel = active ? 'true' : 'false';
      if (btn.getAttribute('aria-selected') !== sel) {
        btn.setAttribute('aria-selected', sel);
      }
      const tabIdx = active ? 0 : -1;
      if (btn.tabIndex !== tabIdx) {
        btn.tabIndex = tabIdx;
      }
      const label = spec + (STATUS_MARKS[status] || '');
      if (btn.textContent !== label) {
        btn.textContent = label;
      }
      desired.push(btn);
      if (this.el.children[idx] !== btn) {
        this.el.insertBefore(btn, this.el.children[idx] || null);
      }
    });
    for (const [spec, btn] of this.buttons) {
      if (!this.agents.has(spec)) {
        this.buttons.delete(spec);
        if (btn.parentNode === this.el) {
          this.el.removeChild(btn);
        }
      }
    }
  }
}
