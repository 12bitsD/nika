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
    this.refreshSeq = 0;
    this.paletteSeq = 0;
    this.paletteRows = [];
    this.paletteQuery = '';
    this.deps.model.select(initialThread);
  }

  currentSearchQuery() {
    const { doc } = this.deps;
    const desktop = byId(doc, IDS.sideSearch)?.value || '';
    const mobile = byId(doc, IDS.mSearch)?.value || '';
    return desktop || mobile;
  }

  async refresh(query) {
    const { model, api, palette } = this.deps;
    const seq = ++this.refreshSeq;
    const qs = new URLSearchParams();
    if (model.sourceFilter) {
      qs.set('source', model.sourceFilter);
    }
    if (model.showArchived) {
      qs.set('include_archived', '1');
    }
    const term = String(query ?? this.currentSearchQuery()).trim();
    if (term) {
      qs.set('q', term);
    }
    try {
      const r = await api('/api/threads?' + qs);
      if (!r.ok || seq !== this.refreshSeq) {
        return;
      }
      const d = await r.json();
      if (seq !== this.refreshSeq) {
        return;
      }
      model.setThreads(d.threads || [], term);
      this.syncTitlebar();
      if (palette.isOpen()) {
        palette.render();
      }
    } catch {
      return;
    }
  }

  async refreshPalette(query = '') {
    const { model, api, palette } = this.deps;
    const seq = ++this.paletteSeq;
    const qs = new URLSearchParams();
    if (model.sourceFilter) {
      qs.set('source', model.sourceFilter);
    }
    if (model.showArchived) {
      qs.set('include_archived', '1');
    }
    const term = String(query || '').trim();
    if (term) {
      qs.set('q', term);
    }
    try {
      const r = await api('/api/threads?' + qs);
      const d = r.ok ? await r.json() : {};
      if (seq !== this.paletteSeq) {
        return;
      }
      this.paletteRows = d.threads || [];
      this.paletteQuery = term.toLowerCase();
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
    const row = model.byKey.get(this.curThread);
    const seenAny = feed.turns.size > 0 || feed.activeTasks.size > 0;
    const pendingQueued = !seenAny && Boolean(row?.active_task_id);
    if (feed.activeTasks.size > 0 || pendingQueued) {
      const label = (row?.last_specialist || 'main') + ' · active';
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
    this.deps.model.setSource(src);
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
    const { doc, feed, session } = this.deps;
    return {
      onHistory: (data) => {
        feed.loadTurns(data.turns);
        for (const ev of data.events || []) {
          session.noteSeq(ev.seq);
          feed.applyEvent(ev);
        }
        feed.finishHistory();
      },
      onEvent: (ev) => feed.applyEvent(ev),
      onConnState: (text) => {
        byId(doc, IDS.connState).textContent = text;
      },
      onError: (msg) => feed.appendSystem(msg),
    };
  }

  open(tk) {
    const { feed, session, composer, model } = this.deps;
    this.curThread = tk;
    model.select(tk);
    const targetHash = '#' + encodeURIComponent(tk);
    if (location.hash !== targetHash) {
      history.replaceState(null, '', targetHash);
    }
    feed.reset();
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
