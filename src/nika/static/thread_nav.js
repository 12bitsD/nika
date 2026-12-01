import { setRunningUi } from './controls.js';
import { syncSourceTabs } from './sidebar.js';
import { IDS } from './store.js';

function byId(doc, id) {
  return doc.getElementById(id);
}

export class ThreadNavigator {
  constructor(initialThread, deps) {
    this.curThread = initialThread;
    this.deps = deps;
    this.deps.model.curThread = initialThread;
  }

  async refresh() {
    const { model, api, palette } = this.deps;
    const qs = new URLSearchParams();
    if (model.sourceFilter) {
      qs.set('source', model.sourceFilter);
    }
    if (model.showArchived) {
      qs.set('include_archived', '1');
    }
    try {
      const r = await api('/api/threads?' + qs);
      if (!r.ok) {
        return;
      }
      const d = await r.json();
      model.threads = d.threads || [];
      this.syncTitlebar();
      if (palette.isOpen()) {
        palette.render();
      }
    } catch {
      return;
    }
  }

  syncTitlebar() {
    const { doc, model, feed } = this.deps;
    const title = model.titleFor(this.curThread);
    byId(doc, IDS.threadTitleBtn).textContent = '~/' + title;
    const row = model.threads.find((t) => t.thread_key === this.curThread);
    if (row && row.active_task_id) {
      const label = (row.last_specialist || 'main') + ' · active';
      setRunningUi(doc, true, label);
    } else if (!feed.approvalId) {
      setRunningUi(doc, false, '');
    }
    this.renderLists();
  }

  renderLists() {
    const { doc, sidebar } = this.deps;
    const onSelect = (tk) => this.select(tk);
    const desktopQuery = byId(doc, IDS.sideSearch).value;
    const mobileQuery = byId(doc, IDS.mSearch).value;
    const desktopBox = byId(doc, IDS.threadList);
    const mobileBox = byId(doc, IDS.mThreadList);
    sidebar.renderContainer(desktopBox, desktopQuery, onSelect);
    sidebar.renderContainer(mobileBox, mobileQuery, onSelect);
  }

  select(tk) {
    this.navigate(tk);
    this.deps.setMobilePage('chat');
    this.deps.composer.focus();
  }

  selectSource(src) {
    this.deps.model.sourceFilter = src;
    syncSourceTabs(this.deps.doc, src);
    void this.refresh();
  }

  navigate(tk) {
    const target = '#' + encodeURIComponent(tk);
    if (location.hash === target) {
      this.open(tk);
      return;
    }
    location.hash = target;
  }

  sessionHandlers() {
    const { doc, feed, session, agentBar } = this.deps;
    return {
      onHistory: (data) => {
        agentBar.load(data);
        feed.loadTurns(data.turns);
        for (const ev of data.events || []) {
          session.noteSeq(ev.seq);
          feed.applyEvent(ev);
        }
      },
      onEvent: (ev) => {
        agentBar.applyEvent(ev);
        feed.applyEvent(ev);
      },
      onConnState: (text) => {
        byId(doc, IDS.connState).textContent = text;
      },
      onError: (msg) => feed.appendSystem(msg),
    };
  }

  open(tk) {
    const { feed, session, composer, agentBar } = this.deps;
    this.curThread = tk;
    this.deps.model.curThread = tk;
    const targetHash = '#' + encodeURIComponent(tk);
    if (location.hash !== targetHash) {
      history.replaceState(null, '', targetHash);
    }
    feed.reset();
    agentBar.reset(tk);
    this.syncTitlebar();
    composer.renderAtts(tk);
    void session.open(tk, this.sessionHandlers());
  }

  newSession() {
    this.deps.palette.close();
    this.deps.setMobilePage('chat');
    this.navigate('web:' + String(Date.now()));
    this.deps.composer.focus();
  }
}
