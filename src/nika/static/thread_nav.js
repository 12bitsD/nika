import { byId, setRunningUi } from './controls.js';
import { setIconText } from './icons.js';
import { syncSourceTabs } from './sidebar.js';
import { IDS, STORAGE_KEYS, threadApiUrl, writeText } from './store.js';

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

  threadsUrl(term) {
    const { model } = this.deps;
    const qs = new URLSearchParams();
    if (model.sourceFilter) {
      qs.set('source', model.sourceFilter);
    }
    if (model.showArchived) {
      qs.set('include_archived', '1');
    }
    if (term) {
      qs.set('q', term);
    }
    return '/api/threads?' + qs;
  }

  async refresh(query) {
    const { model, api, palette } = this.deps;
    const seq = ++this.refreshSeq;
    const term = String(query ?? this.currentSearchQuery()).trim();
    try {
      const r = await api(this.threadsUrl(term));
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
    const { api, palette } = this.deps;
    const seq = ++this.paletteSeq;
    const term = String(query || '').trim();
    try {
      const r = await api(this.threadsUrl(term));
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

  syncRunningUi(running, label) {
    const { doc, model, feed } = this.deps;
    const row = model.byKey.get(this.curThread);
    const activeId = row?.active_task_id || '';
    const settled = Boolean(feed.turns.get(activeId)?.terminal);
    const pending = Boolean(activeId) && !settled && !feed.approvalId;
    if (running || pending) {
      const fallback = (row?.last_specialist || 'main') + ' · active';
      setRunningUi(doc, true, label || fallback);
    } else if (!feed.approvalId) {
      setRunningUi(doc, false, '');
    }
  }

  syncTitlebar() {
    const { doc, model, feed } = this.deps;
    const title = model.titleFor(this.curThread);
    byId(doc, IDS.threadTitleBtn).textContent = title;
    const archived = Boolean(model.byKey.get(this.curThread)?.archived_at);
    const archBtn = byId(doc, 'archBtn');
    if (archBtn) {
      const label = archived ? '取消归档' : '归档';
      setIconText(archBtn, 'archive', label, doc);
      archBtn.title = archived ? '取消归档当前会话' : '归档当前会话';
    }
    this.syncRunningUi(feed.activeTasks.size > 0, '');
    this.renderLists();
  }

  async renameThread(tk, title) {
    const { api, model, feed } = this.deps;
    const r = await api(threadApiUrl(tk, '/title'), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      feed?.appendSystem(
        '重命名失败: ' + (data.error || String(r.status)),
      );
      return;
    }
    model.setCustomTitle(tk, data.custom_title || '');
    if (data.title) {
      const row = model.byKey.get(tk);
      if (row) {
        row.title = data.title;
      }
    }
    this.syncTitlebar();
  }

  renderLists() {
    const { doc, sidebar, isMobile } = this.deps;
    const mobile = Boolean(isMobile?.());
    const searchId = mobile ? IDS.mSearch : IDS.sideSearch;
    const listId = mobile ? IDS.mThreadList : IDS.threadList;
    sidebar.renderContainer(
      byId(doc, listId),
      byId(doc, searchId)?.value || '',
      (tk) => this.select(tk),
      { onRename: (tk, title) => this.renameThread(tk, title) },
    );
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

  async loadEarlier(beforeTurn) {
    const { api, feed } = this.deps;
    const tk = this.curThread;
    const url =
      threadApiUrl(tk, '/history?turn_limit=0&before_turn=') +
      encodeURIComponent(beforeTurn);
    const r = await api(url);
    if (!r.ok || tk !== this.curThread) {
      return;
    }
    const data = await r.json();
    const feedEl = byId(this.deps.doc, 'feed');
    const prevHeight = feedEl ? feedEl.scrollHeight : 0;
    const prevTop = feedEl ? feedEl.scrollTop : 0;
    feed.applyHistory(data.turns || [], data.events || [], {
      hasMoreTurns: Boolean(data.has_more_turns),
      onLoadEarlier: (tid) => this.loadEarlier(tid),
      preserveScroll: true,
    });
    if (feedEl) {
      feedEl.scrollTop = prevTop + (feedEl.scrollHeight - prevHeight);
    }
  }

  sessionHandlers() {
    const { doc, feed, session, agentBar } = this.deps;
    return {
      onHistory: (data) => {
        feed.setConnectionNotice?.('');
        feed.reset();
        if (agentBar) {
          agentBar.load(data);
        }
        session.noteSeq(data.latest_seq || 0);
        for (const ev of data.events || []) {
          session.noteSeq(ev.seq);
        }
        feed.applyHistory(data.turns, data.events, {
          hasMoreTurns: Boolean(data.has_more_turns),
          onLoadEarlier: (tid) => this.loadEarlier(tid),
        });
      },
      onEvent: (ev) => {
        if (ev.kind === 'title_updated') {
          const tk = ev.thread_key || this.curThread;
          const row = this.deps.model.byKey.get(tk);
          this.deps.model.setCustomTitle(
            tk,
            ev.payload?.custom_title || '',
          );
          if (row && ev.payload?.title) {
            row.title = ev.payload.title;
          }
          this.syncTitlebar();
          return;
        }
        if (agentBar) {
          agentBar.applyEvent(ev);
        }
        feed.applyEvent(ev);
      },
      onConnState: (text) => {
        byId(doc, IDS.connState).textContent = text;
        const mobile = byId(doc, 'mConnState');
        if (mobile) {
          mobile.textContent = text;
        }
      },
      onError: (msg) => feed.setConnectionNotice?.(msg),
    };
  }

  open(tk) {
    const { feed, session, composer, model, agentBar } = this.deps;
    this.curThread = tk;
    writeText(STORAGE_KEYS.lastThread, tk);
    model.select(tk);
    const targetHash = '#' + encodeURIComponent(tk);
    if (location.hash !== targetHash) {
      history.replaceState(null, '', targetHash);
    }
    feed.reset();
    if (agentBar) {
      agentBar.reset(tk);
    }
    this.syncTitlebar();
    composer.activateThread(tk);
    void session.open(tk, this.sessionHandlers());
  }

  newSession() {
    this.deps.palette.close();
    this.deps.setMobilePage('chat');
    this.navigate('web:' + String(Date.now()));
    this.deps.composer.focus();
  }
}
