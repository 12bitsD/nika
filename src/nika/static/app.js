import { AgentBar } from './agent_bar.js';
import {
  bindComposerEvents,
  bindConfigEvents,
  bindNavEvents,
} from './bindings.js';
import { ComposerController } from './composer.js';
import {
  bindGlobalUi,
  byId,
  postControl,
  setRunningUi,
  showApprovalUi,
  threadFromHash,
} from './controls.js';
import { CommandPalette } from './palette.js';
import { buildSlashDefinitions } from './palette_items.js';
import { ThreadSession } from './session.js';
import {
  SidebarView,
  ThreadListModel,
  buildStarterButton,
  rememberThreadTitle,
  renderAgentOptions,
  renderSourceTabs,
  renderStarterLists,
  renderThemeControls,
  syncThemeControls,
} from './sidebar.js';
import {
  IDS,
  STARTERS,
  STORAGE_KEYS,
  THEMES,
  readText,
  writeText,
} from './store.js';
import { ThreadActions } from './thread_actions.js';
import { ThreadNavigator } from './thread_nav.js';
import { FeedView } from './turns.js';
import { createComposerHooks, createPaletteActions } from './wiring.js';

const MOBILE_MAX_WIDTH = 760;

class NikaApp {
  constructor(doc, win) {
    this.doc = doc;
    this.win = win;
    this.curTheme = 'amber';
    this.initModules();
  }

  initModules() {
    const doc = this.doc;
    this.model = new ThreadListModel();
    this.sidebar = new SidebarView(doc, this.model);
    this.session = new ThreadSession({
      fetchImpl: (url, opt) => this.api(url, opt),
      eventSourceFactory: (url) => new EventSource(url),
    });
    this.feed = new FeedView(doc, byId('feed'), {
      bootStarters: () => this.bootStarters(),
      onUserPrompt: (text) => {
        rememberThreadTitle(this.nav.curThread, text);
        this.nav.syncTitlebar();
      },
      onRunning: (running, label) => setRunningUi(doc, running, label),
      onApproval: (approval) => showApprovalUi(doc, approval),
      onSettled: () => this.nav.refresh(),
      activeSession: () => this.agentBar.activeSessionId(),
    });
    this.composer = new ComposerController(doc, createComposerHooks(this));
    this.agentBar = new AgentBar(doc, byId('agentBar'), {
      onFocus: (spec) => {
        this.composer.setSpecialist(spec);
        const input = byId('msgInput');
        if (input) {
          input.placeholder = 'message ' + spec + '… (/ for commands)';
        }
        this.feed.applyFilter();
      },
      onSession: () => this.feed.applyFilter(),
    });
    this.palette = new CommandPalette(
      doc,
      {
        overlay: byId('paletteOverlay'),
        input: byId('paletteInput'),
        list: byId('paletteList'),
        slashMenu: byId('slashMenu'),
      },
      createPaletteActions(this),
    );
    this.initActions();
  }

  initActions() {
    this.nav = new ThreadNavigator(threadFromHash(), {
      doc: this.doc,
      model: this.model,
      sidebar: this.sidebar,
      feed: this.feed,
      session: this.session,
      composer: this.composer,
      palette: this.palette,
      agentBar: this.agentBar,
      api: (url, opt) => this.api(url, opt),
      setMobilePage: (page) => this.setMobilePage(page),
    });
    this.actions = new ThreadActions(this.doc, {
      api: (url, opt) => this.api(url, opt),
      feed: this.feed,
      session: this.session,
      model: this.model,
      currentThread: () => this.nav.curThread,
      notify: (msg) => this.feed.appendSystem(msg),
      closePalette: () => this.palette.close(),
      refreshThreads: () => this.nav.refresh(),
      showLogin: () => this.showLogin(),
    });
    this.slashDefs = buildSlashDefinitions({
      newSession: () => this.nav.newSession(),
      openSessions: () => this.openSessions(),
      openPalette: (mode) => this.palette.open(mode),
      focusWorkspace: () => this.focusWorkspace(),
      archiveCurrent: () => this.actions.archiveCurrent(),
      stopCurrent: () => byId(IDS.stopBtn).click(),
      showHelp: () => this.showHelp(),
    });
  }

  isMobile() {
    return this.win.innerWidth <= MOBILE_MAX_WIDTH;
  }

  setMobilePage(page) {
    byId(IDS.appView).dataset.mobilePage = page;
  }

  openSessions() {
    if (this.isMobile()) {
      this.setMobilePage('sessions');
    } else {
      this.palette.open('sessions');
    }
  }

  async api(url, opt) {
    const r = await fetch(url, opt);
    if (r.status === 401) {
      this.showLogin();
      throw new Error('401');
    }
    return r;
  }

  async start() {
    renderAgentOptions(this.doc);
    renderSourceTabs(this.doc);
    renderThemeControls(this.doc, (id) => this.applyTheme(id));
    const onStarter = (s) => this.composer.applyStarter(s);
    renderStarterLists(this.doc, STARTERS, onStarter);
    this.applyTheme(readText(STORAGE_KEYS.theme, 'amber'));
    this.bindEvents();
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => false);
    }
    try {
      const r = await fetch('/auth/me');
      if (r.ok) {
        this.showApp();
        return;
      }
      this.showLogin();
    } catch (err) {
      this.showLogin();
    }
  }

  showLogin() {
    this.session.close();
    this.palette.close();
    this.feed.clearApproval();
    byId(IDS.loginView).classList.remove('hidden');
    byId(IDS.appView).classList.add('hidden');
  }

  showApp() {
    byId(IDS.loginView).classList.add('hidden');
    byId(IDS.appView).classList.remove('hidden');
    void this.nav.refresh();
    void this.loadStatus();
    this.nav.open(this.nav.curThread);
    this.composer.focus();
  }

  applyTheme(name) {
    const found = THEMES.find((t) => t.id === name) || THEMES[0];
    this.curTheme = found.id;
    this.doc.documentElement.dataset.theme = found.id;
    const meta = this.doc.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute('content', found.bg);
    }
    byId(IDS.themeBtn).textContent = 'theme:' + found.id;
    syncThemeControls(this.doc, found.id);
    writeText(STORAGE_KEYS.theme, found.id);
  }

  bootStarters() {
    return STARTERS.slice(0, 3).map((s) => {
      return buildStarterButton(this.doc, s, 'boot-starter', (starter) => {
        this.composer.applyStarter(starter);
      });
    });
  }

  async loadStatus() {
    try {
      const r = await this.api('/api/status');
      if (!r.ok) {
        return;
      }
      const d = await r.json();
      const dot = byId(IDS.healthDot);
      dot.title = JSON.stringify(d);
      dot.textContent = '● ' + (d.execution || d.ws || 'ready');
    } catch (err) {
      byId(IDS.healthDot).textContent = '● offline';
    }
  }

  focusWorkspace() {
    this.composer.focusWorkspace(this.isMobile());
  }

  showHelp() {
    const cmds = this.slashDefs.map((c) => c.cmd.trim()).join(' · ');
    this.feed.appendSystem('commands: ' + cmds + ' · ⌘K palette');
  }

  bindEvents() {
    bindComposerEvents(this.doc, this.composer, this.palette, {
      currentThread: () => this.nav.curThread,
      generation: () => this.session.generation,
      stopCurrent: () => postControl(this.nav.curThread, { action: 'stop' }),
      decide: (d) => this.actions.decide(d),
    });
    bindNavEvents(this.doc, {
      newSession: () => this.nav.newSession(),
      setMobilePage: (p) => this.setMobilePage(p),
      archiveCurrent: () => this.actions.archiveCurrent(),
      doLogout: () => this.actions.doLogout(),
      toggleArchived: () => this.actions.toggleArchived(),
      selectSource: (src) => this.nav.selectSource(src),
    });
    bindConfigEvents(this.composer, this.palette, {
      renderThreadLists: () => this.nav.renderLists(),
      firstMatch: (q) => this.model.filtered(q)[0],
      selectThread: (tk) => this.nav.select(tk),
      openSessions: () => this.openSessions(),
      focusWorkspace: () => this.focusWorkspace(),
      switchAgent: (spec) => {
        void this.agentBar.switchTo(spec);
      },
    });
    bindGlobalUi(this.doc, this.win, {
      onLogin: () => this.showApp(),
      onDropFiles: (files) => {
        this.composer.uploadFiles(files, this.nav.curThread);
      },
      onTogglePalette: () => this.togglePalette(),
      onEscape: () => this.handleEscape(),
      onHashThread: (tk) => {
        if (tk !== this.nav.curThread) {
          this.nav.open(tk);
        }
      },
    });
  }

  togglePalette() {
    if (this.palette.isOpen()) {
      this.palette.close();
      return;
    }
    this.palette.open('root');
  }

  handleEscape() {
    if (this.palette.isOpen()) {
      this.palette.close();
    } else if (byId(IDS.appView).dataset.mobilePage !== 'chat') {
      this.setMobilePage('chat');
    }
  }
}

new NikaApp(document, window).start();
