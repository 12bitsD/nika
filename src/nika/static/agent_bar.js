import { postControl } from './controls.js';

const CLOSED_STATES = new Set(['stopped', 'interrupted', 'archived']);
const SETTLED_KINDS = new Set(['final', 'agent_report', 'error']);
const DISPATCH_ORCHESTRATE = 'orchestrate';

export class AgentBar {
  constructor(doc, el, hooks) {
    this.doc = doc;
    this.el = el;
    this.hooks = hooks;
    this.agents = new Map();
    this.sessions = new Map();
    this.focus = 'main';
    this.dispatchMode = 'handoff';
    this.threadKey = '';
  }

  reset(threadKey) {
    this.threadKey = threadKey;
    this.agents = new Map();
    this.sessions = new Map();
    this.focus = 'main';
    this.dispatchMode = 'handoff';
    this.render();
  }

  activeSessionId() {
    if (this.dispatchMode !== DISPATCH_ORCHESTRATE) {
      return '';
    }
    return this.sessions.get(this.focus) || '';
  }

  load(data) {
    this.dispatchMode = data.dispatch_mode || 'handoff';
    this.focus = data.focus_specialist || 'main';
    this.agents = new Map();
    this.sessions = new Map();
    for (const a of data.agents || []) {
      this.agents.set(a.specialist, a.status || 'idle');
      if (a.session_id) {
        this.sessions.set(a.specialist, a.session_id);
      }
    }
    this.agents.set(this.focus, this.agents.get(this.focus) || 'idle');
    this.render();
    this.hooks.onFocus(this.focus);
  }

  applyEvent(ev) {
    if (ev.specialist && ev.session_id) {
      const isNew = this.sessions.get(ev.specialist) !== ev.session_id;
      this.sessions.set(ev.specialist, ev.session_id);
      if (isNew) {
        this.hooks.onSession?.(ev.specialist, ev.session_id);
      }
    }
    if (ev.kind === 'state_sync') {
      this.applySync(ev.payload || {});
    } else if (ev.specialist) {
      let next = 'running';
      if (SETTLED_KINDS.has(ev.kind)) {
        next = ev.kind === 'error' ? 'failed' : 'done';
      }
      this.agents.set(ev.specialist, next);
    }
    this.render();
  }

  applySync(payload) {
    if (payload.state === 'switched' && payload.specialist) {
      this.focus = payload.specialist;
      this.agents.set(this.focus, this.agents.get(this.focus) || 'idle');
      this.hooks.onFocus(this.focus);
    }
    if (CLOSED_STATES.has(payload.state)) {
      for (const [k, v] of this.agents) {
        if (v === 'running') {
          this.agents.set(k, 'done');
        }
      }
    }
  }

  async switchTo(spec) {
    const target = spec || 'main';
    if (this.dispatchMode !== DISPATCH_ORCHESTRATE || !this.threadKey) {
      return;
    }
    this.focus = target;
    this.agents.set(target, this.agents.get(target) || 'idle');
    this.render();
    this.hooks.onFocus(this.focus);
    await postControl(this.threadKey, { action: 'switch', target });
  }

  render() {
    const isOrch = this.dispatchMode === DISPATCH_ORCHESTRATE;
    const show = isOrch && this.agents.size > 0;
    this.el.classList.toggle('hidden', !show);
    if (!show) {
      this.el.replaceChildren();
      return;
    }
    const buttons = [];
    for (const [spec, status] of this.agents) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      const active = spec === this.focus;
      btn.className = 'agent-tab' + (active ? ' active' : '');
      btn.setAttribute('role', 'tab');
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.dataset.agent = spec;
      const dot = status === 'running' ? ' ●' : '';
      btn.textContent = '[' + spec + dot + ']';
      btn.onclick = () => {
        void this.switchTo(spec);
      };
      buttons.push(btn);
    }
    this.el.replaceChildren(...buttons);
  }
}
