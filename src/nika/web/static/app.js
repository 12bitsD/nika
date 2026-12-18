import { AgentBar } from './agent_bar.js';
import {
  bindComposerEvents,
  bindConfigEvents,
  bindNavEvents,
} from './bindings.js';
import { BtwPanel } from './btw_panel.js';
import { ComposerController } from './composer.js';
import { ContextHudController } from './context_hud.js';
import {
  bindGlobalUi,
  byId,
  postControl,
  showApprovalUi,
  showStopConfirmUi,
  threadFromHash, copyText,
} from './controls.js';
import { FindBar } from './find_bar.js';
import { hydrateIcons, setIconText } from './icons.js';
import { ModelSettingsController, switchSettingsTab } from './model_settings.js';
import { NotificationController } from './notifications.js';
import { buildStopTaskControlBody } from './task_stop_state.js';
import { PluginSettingsController } from './plugin_settings.js';
import { threadStore } from './thread_store.js';
import { UnreadController } from './unread.js';
import { SkillSettingsController } from './skill_settings.js';
import { SlashSkillCatalog, isSlashQuery } from './slash_skills.js';
import { CommandPalette } from './palette.js';
import { bindWorkspacePathLinks } from './path_links.js';
import { PromptNavigator, shouldStepPromptNav } from './prompt_nav.js';
import { QueueBar } from './queue_bar.js';
import {
  buildModelPaletteItems,
  buildSearchPaletteItems,
  buildSlashDefinitions,
} from './palette_items.js';
import { ThreadSession } from './session.js';
import { SessionSnapshotCache } from './session_cache.js';
import {
  SidebarView,
  ThreadListModel,
  renderAgentOptions,
  renderSourceTabs,
  renderThemeControls,
  syncThemeControls,
} from './sidebar.js';
import {
  createConnectionState,
  describeConnectionUi,
  formatHealthTooltip,
  resolveThreadLocation,
  stepConnection,
} from './connection_state.js';
import {
  DEFAULT_THREAD,
  IDS,
  STORAGE_KEYS,
  THEMES,
  applyThemeName,
  readText,
  threadApiUrl,
  writeText,
} from './store.js';
import { ThreadActions } from './thread_actions.js';
import { ThreadNavigator } from './thread_nav.js';
import { GroupMenuController } from './group_menu.js';
import { DashboardController } from './dashboard.js';
import { FeedView } from './turns.js';
import { viewScrollKey } from './scroll_state.js';
import { WorkspaceApiClient } from './workspace_api.js';
import { WorkspaceDrawerController } from './workspace_drawer.js';
import { createComposerHooks, createPaletteActions } from './wiring.js';

const MOBILE_MAX_WIDTH = 760;

class NikaApp {
  constructor(doc, win) {
    this.doc = doc;
    this.win = win;
    this.curTheme = 'amber';
    this.executionMode = 'normal';
    this.connState = createConnectionState();
    this.connTimer = null;
    this.runLabel = '';
    win.__nikaApp = this;
    this.api = this.api.bind(this);
    this.wsApi = new WorkspaceApiClient(this.api);
    this.initModules();
  }

  initModules() {
    const doc = this.doc;
    this.model = new ThreadListModel();
    this.sidebar = new SidebarView(doc, this.model);
    this.session = new ThreadSession({
      fetchImpl: this.api,
      eventSourceFactory: (url) => new EventSource(url),
      // Flat per-thread snapshots (memory LRU + IndexedDB) are what make the
      // first-frame render + /history/sync delta path reachable in production;
      // HistoryCache keeps its etag/earlier-page role for the unit paths.
      cache: new SessionSnapshotCache(),
    });
    this.feed = new FeedView(doc, byId(doc, 'feed'), {
      onUserPrompt: (text) => {
        this.model.rememberTitle(this.nav.curThread, text);
        this.nav.syncTitlebar();
      },
      onRunning: (running, label, ctx) => {
        this.runLabel = running ? String(label || '') : '';
        this.connState = stepConnection(this.connState, {
          type: 'running',
          value: running,
        });
        this.nav.syncRunningUi(running, label, ctx);
      },
      onWaitingFirstToken: () => {
        this.feed?.syncRunning();
      },
      onContext: (sid, ctx, opts) => {
        this.ctxHud?.applyLive(sid, ctx, opts);
      },
      onApproval: (approval) => showApprovalUi(doc, approval),
      onStopTask: (taskId) => {
        const body = buildStopTaskControlBody(taskId);
        return body
          ? postControl(this.nav.curThread, body, this.api)
          : undefined;
      },
      onRetry: () => this.actions.runControl({ action: 'retry' }, '重试'),
      onFork: (taskId) => this.nav.forkThread(this.nav.curThread, taskId),
      onRegenerate: (taskId, model) =>
        this.nav.regenerateTurn(this.nav.curThread, taskId, model),
      onFetchTaskPrompt: (taskId) =>
        this.nav.fetchTaskPrompt(this.nav.curThread, taskId),
      onFetchModels: (spec) =>
        this.nav.fetchAvailableModels(this.nav.curThread, spec),
      onResume: () => this.actions.runControl({ action: 'resume' }, '续跑'),
      onSettled: () => {
        this.slashSkills?.invalidate();
        this.nav.refresh();
        this.wsDrawer?.onTurnActivity();
      },
      onTurnSettled: (taskId) => this.wsDrawer?.onTurnSettled?.(taskId),
      onStepTools: (payload, meta) => this.wsDrawer?.onStepTools?.(payload, meta),
      onToolActivity: () => this.wsDrawer?.onTurnActivity(),
      codeActions: {
        onOpenInDrawer: (target) => this.openCodeInDrawer(target),
        onOpenAttachment: (att) => this.wsDrawer?.openAttachment(att),
        onSendToAgent: ({ text }) => this.composer.insertTextAtCursor(text),
      },
      activeAgent: () => this.agentBar.focus,
      activeSession: () => this.agentBar.activeSessionId(),
      onQueueEvent: (ev) => this.queueBar?.onEvent(ev),
      onHistoryRendered: (info = {}) => this.unread?.syncFromHistory(
        this.nav?.curThread || '',
        this.feed.historyMeta || {},
        this.feed,
        { isPrepend: Boolean(info?.prepend) },
      ),
      onRestoreUnreadScroll: () =>
        this.unread?.restoreScrollIfNeeded(this.feed),
      onHistoryPinned: () => this.unread?.maybeAutoRead(this.feed),
      hasUnreadHistory: () =>
        this.unread?.hasUnreadInFeed(this.nav?.curThread || '', this.feed)
        ?? false,
      onFilterChanged: () => this.unread?.syncDivider(this.feed),
      onUserSent: () =>
        this.unread?.onUserSent(this.nav?.curThread || '', this.feed),
      api: (url, opt) => this.api(url, opt),
      currentThread: () => this.nav.curThread,
      onSelectThread: (tk) => this.nav.select(tk),
      onPreviewPath: (path, opt) => this.wsDrawer?.openPreviewPath(path, opt),
      onSwitchSpecialist: (spec) => this.agentBar?.switchTo(spec),
      loadEarlier: (beforeId) => this.nav?.loadEarlier(beforeId),
      onFileChip: (file) => {
        void copyText(this.doc, file);
      },
    });
    this.promptNav = new PromptNavigator(
      doc,
      byId(doc, 'feed'),
      byId(doc, 'promptNav'),
      {
        onToggle: () => this.wsDrawer?.toggle('prompts'),
        onCloseOverlay: () => this.wsDrawer?.closeOverlay(),
        isWide: () => this.wsDrawer?.isWide?.(),
        isOverlayOpen: () =>
          Boolean(
            this.wsDrawer?.isOverlayOpen?.() &&
              !this.wsDrawer?.isSplitOpen?.(),
          ),
      },
    );
    this.feed.hooks.onPromptIndex = () => this.promptNav.sync(this.feed);
    this.composer = new ComposerController(doc, createComposerHooks(this));
    this.wsDrawer = new WorkspaceDrawerController(doc, this.win, {
      api: this.wsApi,
      composer: this.composer,
      onNotify: (msg) => this.feed.appendSystem(msg),
      onOpenSearch: () => this.openFiles(),
      onFocusWorkspace: () => this.focusWorkspace(),
    });
    this.wsDrawer.onTurnArtifacts = (taskId, paths) => {
      const view = this.feed?.turns?.get?.(taskId);
      view?.renderArtifacts?.(paths, {
        onPreview: (p, opts) => this.wsDrawer.openPreviewPath(p, opts),
        onPopout: (p, opts) => this.wsDrawer.preview.openPopoutPath(p, opts),
      });
    };
    this.wsApi.setThread(threadFromHash());
    bindWorkspacePathLinks(byId(doc, 'feed'), {
      onOpenPath: (path, opt) => this.wsDrawer.openFile(path, opt),
      onPreviewPath: (path, opt) => this.wsDrawer.openPreviewPath(path, opt),
    });
    this.queueBar = new QueueBar(doc, {
      api: (url, opt) => this.api(url, opt),
      currentThread: () => this.nav.curThread,
      currentSpecialist: () => this.agentBar?.focus || this.composer.specialist || 'main',
      notify: (msg) => this.feed.appendSystem(
        msg,
        this.agentBar?.activeSessionId() || '',
      ),
    });
    this.agentBar = new AgentBar(doc, byId(doc, 'agentBar'), {
      onFocus: (spec) => {
        this.feed.setViewKey(viewScrollKey(this.nav?.curThread, spec));
        this.composer.setSpecialist(spec);
        this.slashSkills?.list();
        const input = byId(doc, 'msgInput');
        if (input) {
          input.placeholder = '向 ' + spec + ' 发送消息… 输入 / 查看命令';
          if (isSlashQuery(input.value)) {
            this.palette?.updateSlash(input.value);
          } else {
            this.palette?.hideSlash();
          }
        }
        this.feed.applyFilter();
        this.feed.syncRunning();
        this.queueBar?.setContext();
        if (this.feed.domReady) {
          this.feed.restoreViewScroll();
        }
        this.syncContextHud();
      },
      onSession: () => {
        this.feed.applyFilter();
        this.syncContextHud();
      },
    });
    this.ctxHud = new ContextHudController(doc, this.win, {
      api: this.api,
      notify: (msg, sid) => this.feed.appendSystem(msg, sid),
      isReplaying: () => this.feed.replaying,
    });
    this.paletteActions = createPaletteActions(this);
    this.palette = new CommandPalette(
      doc,
      {
        overlay: byId(doc, 'paletteOverlay'),
        input: byId(doc, 'paletteInput'),
        list: byId(doc, 'paletteList'),
        slashMenu: byId(doc, 'slashMenu'),
      },
      this.paletteActions,
    );
    this.groupMenu = new GroupMenuController(doc, {
      isMobile: () => this.isMobile(),
      getGroups: () => this.model.groups,
      getThreadGroup: (tk) => this.model.groupOf(tk),
      onMoveThread: (tk, gid) => this.nav.moveThreadToGroup(tk, gid),
      onCreateGroupForThread: (tk) => {
        this.sidebar.beginNewGroup(this.nav.activeList(), (gid) =>
          this.nav.moveThreadToGroup(tk, gid),
        );
      },
      onRenameThread: (tk) => {
        this.sidebar.beginRename(this.nav.activeList(), tk);
      },
      onForkThread: (tk) => this.nav.forkThread(tk),
      onNewInGroup: (gid) => this.nav.newSessionInGroup(gid),
      onRenameGroup: (gid) => {
        this.sidebar.beginGroupRename(this.nav.activeList(), gid);
      },
      onDissolveGroup: (gid) => this.nav.dissolveGroup(gid),
      onSortGroup: (gid) => this.nav.sortGroupByActivity(gid),
    });
    this.dashboard = new DashboardController(doc, {
      api: this.api,
      notify: (msg) => this.feed.appendSystem(
        msg,
        this.agentBar?.activeSessionId() || '',
      ),
      isMobile: () => this.isMobile(),
      isPaletteOpen: () => this.palette.isOpen(),
      setMobilePage: (page) => this.setMobilePage(page),
      onNavigateThread: (tk, anchor = null) => {
        void this.navigateToThreadAnchor(tk, anchor);
      },
      onOpenSearch: () => {
        this.dashboard.close();
        this.palette.open('search');
        this.syncInert();
      },
      onNewWatch: () => {
        void this.startNewWatchPlan();
      },
      onOpenModelSettings: () => {
        this.dashboard.close();
        void this.modelSettings.open('model');
        this.syncInert();
      },
    });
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
      groupMenu: this.groupMenu,
      agentBar: this.agentBar,
      api: this.api,
      isMobile: () => this.isMobile(),
      setMobilePage: (page) => this.setMobilePage(page),
      onExecutionMode: (mode) => {
        this.executionMode = mode;
        this.syncModeChip();
      },
      onThreadChanged: (tk) => {
        const row = this.model?.byKey?.get?.(tk);
        const bound = typeof row?.workspace === 'string' ? row.workspace : '';
        if (this.composer?.workspace !== bound) {
          this.composer?.setWorkspace?.(bound, { notify: false });
        }
        this.composer?.setFollowedWorkspace?.('');
        this.wsDrawer?.setThread(tk);
      },
      onHistory: (data) => this.queueBar?.applyHistory(data),
      onEvent: (ev) => this.queueBar?.onEvent(ev),
      onThreadWillOpen: (tk) => {
        if (tk !== this._routeNoticeThread) {
          this._routeNoticeThread = '';
          byId(this.doc, 'routeNotice')?.classList.add('hidden');
        }
        this.findBar?.onThreadChange(tk);
      },
      onConnState: (text) => this.handleConnState(text),
      runningSuffix: () => {
        const suffix = describeConnectionUi(this.connState).runningSuffix;
        if (suffix && String(this.runLabel || '').includes('待同步')) {
          return '';
        }
        return suffix;
      },
      onThreadOpen: (tk) => {
        this.ctxHud?.reset(tk);
        this.notifications?.notifyThreadSeen(tk);
      },
      onUnreadEvent: (tk, ev, feed) =>
        this.unread?.onLiveEvent(tk, ev, feed),
    });
    this.notifications = new NotificationController({
      doc: this.doc,
      win: this.win,
      getCurrentThread: () => this.nav?.curThread || '',
      getThreadTitle: (tk) => this.model?.byKey?.get?.(tk)?.custom_title || '',
      onOpenThread: (tk) => this.nav?.navigate(tk),
      onGlobalSnapshot: (snap) => {
        const { epochChanged } = threadStore.applyGlobalSnapshot(snap);
        if (epochChanged) {
          void this.nav?.refresh();
          void this.nav?.reloadCurrent?.();
        }
      },
      onGlobalEvent: (ev) => {
        const tk = ev?.thread_key || '';
        if (tk) {
          threadStore.applySseEvent(tk, ev, {
            row: this.model?.byKey?.get?.(tk),
          });
        }
      },
    });
    this.unread = new UnreadController({
      doc: this.doc,
      win: this.win,
      getCurrentThread: () => this.nav?.curThread || '',
      apiFetch: this.api,
    });
    this.unread.bindFeed(this.feed, {
      onLoadEarlier: () => this.nav.loadEarlier(this.feed.oldestTurnId()),
    });
    this.findBar = new FindBar(
      this.doc,
      {
        root: byId(this.doc, 'findBar'),
        input: byId(this.doc, 'findInput'),
        count: byId(this.doc, 'findCount'),
        status: byId(this.doc, 'findStatus'),
        prev: byId(this.doc, 'findPrevBtn'),
        next: byId(this.doc, 'findNextBtn'),
        caseBtn: byId(this.doc, 'findCaseBtn'),
        closeBtn: byId(this.doc, 'findCloseBtn'),
      },
      {
        api: this.api,
        currentThread: () => this.nav.curThread,
        getFeed: () => this.feed,
        getNav: () => this.nav,
        getAgentBar: () => this.agentBar,
      },
    );
    this.actions = new ThreadActions(this.doc, {
      api: this.api,
      feed: this.feed,
      session: this.session,
      model: this.model,
      currentThread: () => this.nav.curThread,
      isCurrentArchived: () =>
        Boolean(this.model.byKey.get(this.nav.curThread)?.archived_at),
      notify: (msg) => this.feed.appendSystem(
        msg,
        this.agentBar.activeSessionId(),
      ),
      closePalette: () => this.palette.close(),
      refreshThreads: () => this.nav.refresh(),
      showLogin: () => this.showLogin(),
    });
    this.btwPanel = new BtwPanel(this.doc, {
      api: (url, opt) => this.api(url, opt),
      currentThread: () => this.nav.curThread,
    });
    this.slashDefs = buildSlashDefinitions({
      newSession: () => this.nav.newSession(),
      startWish: () => {
        this.composer.setInputValue('/wish ');
        this.composer.focus();
      },
      startBtw: () => {
        this.composer.setInputValue('/btw ');
        this.composer.focus();
      },
      openSessions: () => this.openSessions(),
      openPalette: (mode) => {
        this.composer.mention?.hide();
        this.palette.open(mode);
      },
      openDashboard: () => this.dashboard.open(),
      focusWorkspace: () => this.focusWorkspace(),
      archiveCurrent: () => this.actions.archiveCurrent(),
      stopCurrent: () => byId(this.doc, IDS.stopBtn).click(),
      compactContext: () => this.compactContext(),
      clearContext: (arg) => this.clearContext(arg),
      showHelp: () => this.showHelp(),
    });
    this.slashSkills = new SlashSkillCatalog({
      api: this.api,
      getRole: () => this.composer.specialist || 'main',
      onUpdated: (role) => {
        if (role !== (this.composer?.specialist || 'main')) {
          return;
        }
        const v = this.composer?.input?.value || '';
        if (isSlashQuery(v)) {
          this.palette?.updateSlash(v);
        }
      },
    });
    this.skillSettings = new SkillSettingsController(this.doc, {}, {
      api: this.api,
      onChanged: () => this.slashSkills?.invalidate(),
    });
    this.pluginSettings = new PluginSettingsController(this.doc, {}, {
      api: this.api,
    });
    this.modelSettings = new ModelSettingsController(this.doc, {}, {
      api: this.api,
      onTabChange: (tab) => {
        switchSettingsTab(this.doc, tab);
        this.syncInert();
      },
      onClose: () => {
        this.syncInert();
        void this.pluginSettings?.discardAll?.();
      },
      getSpecialist: () => this.composer.specialist || 'main',
      notify: (msg) => this.feed.appendSystem(
        msg,
        this.agentBar?.activeSessionId() || '',
      ),
      focusComposer: () => this.composer.focus(),
      onChanged: () => {
        if (this.palette) {
          this.palette._modelCache = [];
        }
        void this.syncModelChip();
        this.ctxHud?.scheduleRefresh(0);
      },
    });
  }

  syncContextHud() {
    if (!this.ctxHud || !this.nav) {
      return;
    }
    this.ctxHud.setTarget(
      this.nav.curThread,
      this.agentBar.focus,
      this.agentBar.activeSessionId(),
    );
  }

  compactContext() {
    return this.ctxHud?.compact();
  }

  clearContext(arg = '') {
    return this.ctxHud?.clear(arg);
  }

  isMobile() {
    return this.win.innerWidth <= MOBILE_MAX_WIDTH;
  }

  setMobilePage(page) {
    if (page !== 'chat') {
      this.wsDrawer?.closeOverlay({ restoreFocus: false });
      const feedEl = byId(this.doc, 'feed');
      if (feedEl) {
        feedEl.inert = false;
      }
    }
    byId(this.doc, IDS.appView).dataset.mobilePage = page;
    this.syncInert();
    if (this.connState) {
      this.connState = stepConnection(this.connState, {
        type: 'mobile_nav',
        page,
      });
      this.syncConnectionChrome();
    }
  }

  handleConnState(text) {
    this.connState = stepConnection(this.connState, {
      type: 'sse',
      status: text,
      now: Date.now(),
    });
    this.feed?.setConnectionState(this.connState.status);
    if (this.connState.status === 'live') {
      if (this.connTimer !== null) {
        clearTimeout(this.connTimer);
        this.connTimer = null;
      }
    } else if (
      this.connTimer === null &&
      this.connState.durationBucket !== 'long'
    ) {
      this.scheduleDisconnectTick();
    }
    this.syncConnectionChrome();
  }

  scheduleDisconnectTick() {
    if (this.connTimer !== null) {
      clearTimeout(this.connTimer);
    }
    const t0 = Number(this.connState.disconnectedAt) || Date.now();
    const wait = Math.max(0, 2000 - (Date.now() - t0)) + 20;
    this.connTimer = setTimeout(() => {
      this.connTimer = null;
      if (this.connState.status === 'live' || this.connState.durationBucket === 'long') {
        return;
      }
      this.connState = stepConnection(this.connState, {
        type: 'tick',
        now: Date.now(),
      });
      if (this.connState.durationBucket !== 'long') {
        this.scheduleDisconnectTick();
        return;
      }
      this.syncConnectionChrome();
    }, wait);
    this.connTimer?.unref?.();
  }

  syncConnectionChrome() {
    const ui = describeConnectionUi(this.connState, {
      viewportWidth: this.win.innerWidth || 1440,
    });
    const banner = byId(this.doc, 'connBanner');
    if (banner) {
      banner.classList.toggle('hidden', !ui.bannerVisible);
      if (ui.bannerVisible && banner.textContent !== ui.bannerText) {
        banner.textContent = ui.bannerText;
      }
    }
    for (const id of [IDS.connState, 'mConnState']) {
      const el = byId(this.doc, id);
      if (el && el.textContent !== ui.connStateText) {
        el.textContent = ui.connStateText;
      }
    }
    const dot = byId(this.doc, IDS.healthDot);
    if (dot) {
      const dotText = '● ' + ui.healthText;
      if (dot.textContent !== dotText) dot.textContent = dotText;
      if (dot.title !== ui.healthTitle) dot.title = ui.healthTitle;
    }
    if (this.nav && this.runLabel) {
      this.nav.syncRunningUi(true, this.runLabel);
    }
  }

  showRouteNotice(text, threadKey = '') {
    const notice = byId(this.doc, 'routeNotice');
    if (!notice) return;
    if (text) {
      this._routeNoticeThread = threadKey || this.nav?.curThread || '';
      if (notice.textContent !== text) notice.textContent = text;
      notice.classList.remove('hidden');
    } else {
      notice.classList.add('hidden');
    }
  }

  resolveInitialRoute() {
    const search = this.win.location?.search || '';
    const hash = this.win.location?.hash || '';
    const lastThread = readText(STORAGE_KEYS.lastThread, '') || DEFAULT_THREAD;
    const loc = resolveThreadLocation({ hash, search, lastThread });
    this.pendingRouteRequest = loc.explicit ? { hash, search, lastThread } : null;
    this.routeFallbackThread = lastThread;
    this.nav.curThread = loc.openThread;
  }

  async probeThreadExists(tk) {
    try {
      const r = await this.api(threadApiUrl(tk, '/history?agents_only=1'));
      if (!r || !r.ok) return true;
      const data = await r.json();
      return data.thread_exists !== false;
    } catch {
      return true;
    }
  }

  async finalizeQueryRoute() {
    const pending = this.pendingRouteRequest;
    this.pendingRouteRequest = null;
    if (!pending) {
      return;
    }
    const knownThreads = [...this.model.byKey.keys()];
    const loc = resolveThreadLocation({
      hash: pending.hash,
      search: pending.search,
      lastThread: pending.lastThread,
      knownThreads,
    });
    if (!loc.explicit) {
      return;
    }
    if (!loc.found && loc.requestedKey && (await this.probeThreadExists(loc.requestedKey))) {
      // Live/headless card not yet listed in the sidebar: open it normally.
      if (pending.search) {
        this.win.history?.replaceState?.(null, '', '#' + encodeURIComponent(loc.requestedKey));
      }
      void this.nav.refresh();
      return;
    }
    if (loc.found) {
      if (pending.search || decodeURIComponent((this.win.location?.hash || '').slice(1)) !== loc.openThread) {
        this.win.history?.replaceState?.(
          null,
          '',
          '#' + encodeURIComponent(loc.openThread),
        );
      }
      return;
    }
    const fallback = loc.openThread || this.routeFallbackThread || DEFAULT_THREAD;
    this._routeNoticeThread = fallback;
    if (this.nav.curThread !== fallback) {
      this.nav.navigate(fallback);
    }
    this.win.history?.replaceState?.(
      null,
      '',
      '#' + encodeURIComponent(fallback),
    );
    this.showRouteNotice(loc.notice, fallback);
  }

  async handleHashRoute(tk, routeInfo = {}) {
    if (routeInfo.found === false) {
      let requested = '';
      try {
        requested = decodeURIComponent((this.win.location?.hash || '').slice(1));
      } catch {
        requested = (this.win.location?.hash || '').slice(1);
      }
      if (requested && (await this.probeThreadExists(requested))) {
        this.showRouteNotice('');
        if (requested !== this.nav.curThread) {
          this.nav.open(requested);
        }
        return;
      }
      if (routeInfo.notice) {
        this.showRouteNotice(routeInfo.notice, tk);
      }
      this.win.history?.replaceState?.(null, '', '#' + encodeURIComponent(tk));
    } else if (tk !== this._routeNoticeThread) {
      this.showRouteNotice('');
    }
    if (tk !== this.nav.curThread) {
      this.nav.open(tk);
    }
  }

  syncInert() {
    const cfg = byId(this.doc, 'modelCfgOverlay');
    const overlayOpen =
      this.palette.isOpen() ||
      Boolean(this.wsDrawer?.isRollbackOpen()) ||
      (this.dashboard.isOpen() && !this.isMobile()) ||
      Boolean(cfg && !cfg.classList.contains('hidden'));
    const appEl = byId(this.doc, IDS.appView);
    appEl.inert = overlayOpen;
    const mobileOpen =
      this.isMobile() && appEl.dataset.mobilePage !== 'chat';
    const main = this.doc.querySelector('.studio-main');
    if (main) {
      main.inert = mobileOpen;
    }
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
    hydrateIcons(this.doc);
    renderAgentOptions(this.doc);
    renderSourceTabs(this.doc);
    renderThemeControls(this.doc, (id) => this.applyTheme(id));
    if (readText(STORAGE_KEYS.sidebar, '0') === '1') {
      this.doc.querySelector('.workbench')?.classList.add('side-collapsed');
    }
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
    if (this.session.clearCache) {
      this.session.clearCache();
    } else {
      this.session.close();
    }
    if (this.wsDrawer?.resetForLogout) {
      this.wsDrawer.resetForLogout();
    } else {
      this.wsDrawer?.closeOverlay({ restoreFocus: false });
    }
    this.palette.close();
    this.dashboard.close();
    this.feed.clearApproval();
    this.notifications?.releaseLock();
    byId(this.doc, IDS.loginView).classList.remove('hidden');
    byId(this.doc, IDS.appView).classList.add('hidden');
    byId(this.doc, 'pwd')?.focus();
  }

  showApp() {
    byId(this.doc, IDS.loginView).classList.add('hidden');
    byId(this.doc, IDS.appView).classList.remove('hidden');
    this.resolveInitialRoute();
    void this.nav.refresh().then(() => this.finalizeQueryRoute());
    // Entering the app without a live SSE arms the >2s connecting banner
    // clock here rather than downgrading on every session switch.
    if (this.connState.status !== 'live') {
      this.handleConnState('connecting');
    } else {
      this.syncConnectionChrome();
    }
    void this.loadStatus();
    void this.syncModelChip();
    this.slashSkills?.list();
    this.notifications?.start();
    this.nav.open(this.nav.curThread);
    this.composer.focus();
  }

  async switchModel(alias, specialist = '') {
    const tk = this.nav.curThread;
    const role = specialist || this.composer.specialist || 'main';
    const r = await this.api(
      '/api/threads/' + encodeURIComponent(tk) + '/model',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: alias, specialist: role }),
      },
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.feed.appendSystem(
        '切模型失败: ' + (data.error || String(r.status)),
        this.agentBar?.activeSessionId() || '',
      );
      return;
    }
    this.updateModelChip(data, role);
    this.feed.appendSystem(
      '🧠 ' + role + ' 模型 → ' + data.model + ' (' + data.model_id + ')',
      this.agentBar?.activeSessionId() || '',
    );
  }

  async modelPaletteItems() {
    const tk = this.nav.curThread;
    const role = this.composer.specialist || 'main';
    const r = await this.api(
      '/api/threads/' +
        encodeURIComponent(tk) +
        '/model?specialist=' +
        encodeURIComponent(role),
    );
    if (!r.ok) {
      return [
        {
          label: '模型路由不可用 (' + String(r.status) + ')',
          hint: '',
          run: () => {},
        },
      ];
    }
    const data = await r.json();
    this.updateModelChip(data, role);
    return buildModelPaletteItems(data, role, {
      onSwitch: (alias) => {
        this.palette.close();
        void this.switchModel(alias, role);
      },
      onConfigure: () => {
        this.palette.close();
        void this.modelSettings.open();
      },
    });
  }

  updateModelChip(data, role) {
    const btn = byId(this.doc, 'modelBtn');
    if (!btn || !data) {
      return;
    }
    const active = this.composer.specialist || 'main';
    if (active !== role) {
      return;
    }
    const label = byId(this.doc, 'modelBtnLabel') || btn;
    label.textContent = data.model || '模型';
    btn.title =
      '当前模型: ' + (data.model_id || data.model) + ' · 点击切换或配置 (/model)';
  }

  openSettingsTab(tab) {
    const overlay = this.modelSettings.els.overlay;
    const wasHidden = overlay.classList.contains('hidden');
    if (tab === 'skills') {
      switchSettingsTab(this.doc, 'skills');
      overlay.classList.remove('hidden');
      this.syncInert();
      if (wasHidden) {
        this.doc.getElementById('settingsTabSkills')?.focus?.();
      }
      void this.skillSettings.load();
      return;
    }
    if (tab === 'plugins') {
      switchSettingsTab(this.doc, 'plugins');
      overlay.classList.remove('hidden');
      this.syncInert();
      if (wasHidden) {
        this.doc.getElementById('settingsTabPlugins')?.focus?.();
      }
      void this.pluginSettings.load();
      return;
    }
    if (!wasHidden) {
      switchSettingsTab(this.doc, 'model');
      this.doc.getElementById('settingsTabModel')?.focus?.();
      return;
    }
    void this.modelSettings.open('model');
  }

  async syncModelChip() {
    const role = this.composer.specialist || 'main';
    const r = await this.api(
      '/api/threads/' +
        encodeURIComponent(this.nav.curThread) +
        '/model?specialist=' +
        encodeURIComponent(role),
    ).catch(() => null);
    if (r && r.ok) {
      this.updateModelChip(await r.json(), role);
    }
  }

  applyTheme(name) {
    const id = applyThemeName(name);
    const found = THEMES.find((t) => t.id === id) || THEMES[0];
    this.curTheme = found.id;
    this.doc.documentElement.dataset.theme = found.id;
    const meta = this.doc.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute('content', found.bg);
    }
    setIconText(byId(this.doc, IDS.themeBtn), 'palette', found.id);
    syncThemeControls(this.doc, found.id);
    writeText(STORAGE_KEYS.theme, found.id);
  }

  async loadStatus() {
    const dashBtn = byId(this.doc, 'dashboardBtn');
    if (dashBtn) {
      dashBtn.title = '盯盘与通知投递 · 分身与用量 · 共享记忆';
    }
    try {
      const r = await this.api('/api/status');
      if (!r.ok) {
        return;
      }
      const d = await r.json();
      this.connState = stepConnection(this.connState, {
        type: 'health',
        data: d,
      });
      this.syncConnectionChrome();
    } catch {
      const dot = byId(this.doc, IDS.healthDot);
      if (dot) {
        dot.textContent = '● 离线';
        dot.title = '无法连接服务';
      }
    }
  }

  focusWorkspace(query = '') {
    if (this.isMobile()) {
      this.setMobilePage('chat');
    }
    this.composer?.mention?.hide();
    this.palette?.open('workspace', { query });
    this.syncInert?.();
  }

  async bindWorkspace(path, { silent = false } = {}) {
    const tk = this.nav?.curThread || '';
    if (!tk) {
      if (!silent) {
        this.feed?.appendSystem?.('请先选择或创建一个会话');
      }
      return null;
    }
    this.wsApi.setThread(tk);
    const res = await this.wsApi.setWorkspace(path, { threadKey: tk });
    if ((this.nav?.curThread || '') !== tk) {
      return null;
    }
    if (!res.ok) {
      if (!silent) {
        const reason = res.data?.reason || res.data?.error || String(res.status);
        this.feed?.appendSystem?.('工作区不可用: ' + reason);
      }
      return null;
    }
    const meta = res.data || {};
    const followed = Boolean(meta.followed);
    const bound = followed ? '' : String(meta.workspace ?? path ?? '');
    this.composer.setWorkspace(bound, { notify: false });
    this.composer.setFollowedWorkspace?.(followed ? meta.workspace || '' : '');
    const row = this.model?.byKey?.get?.(tk);
    if (row) {
      row.workspace = bound || null;
    }
    this.wsDrawer?.applyWorkspaceMeta?.(meta, { reload: false });
    this.wsDrawer?.onWorkspaceChanged?.();
    if (!silent) {
      this.feed?.appendSystem?.(bound ? 'ws → ' + bound : 'ws → 自动跟随');
    }
    return { ok: true, workspace: bound, followed };
  }

  async tryBindWorkspace(arg) {
    return this.bindWorkspace(arg, { silent: true });
  }

  showHelp() {
    const cmds = this.slashDefs.map((c) => c.cmd).join(' · ');
    this.feed.appendSystem('commands: ' + cmds + ' · ⌘K palette');
  }

  bindEvents() {
    this.doc.addEventListener?.('visibilitychange', () =>
      this.nav.handleVisibility(),
    );
    this.win.addEventListener?.('focus', () =>
      this.nav.handleVisibility(),
    );
    bindComposerEvents(this.doc, this.composer, this.palette, {
      currentThread: () => this.nav.curThread,
      generation: () => this.session.generation,
      togglePlanMode: () => this.togglePlanMode(),
      stopCurrent: () => {
        const summary = this.doc.__stopSummary;
        if (summary?.multi && showStopConfirmUi(this.doc, summary)) {
          return;
        }
        return postControl(
          this.nav.curThread,
          { action: 'stop' },
          this.api,
        );
      },
      confirmStopAll: () => {
        this.feed?.confirmStopAll?.();
        byId(this.doc, 'stopConfirmBar')?.classList.add('hidden');
        return postControl(
          this.nav.curThread,
          { action: 'stop' },
          this.api,
        );
      },
      cancelStopAll: () => {
        this.feed?.cancelStopConfirm?.();
        byId(this.doc, 'stopConfirmBar')?.classList.add('hidden');
      },
      cycleDecision: (delta) => this.feed.cycleApproval(delta),
      decide: (d) => this.actions.decide(d),
    });
    bindNavEvents(this.doc, {
      newSession: () => this.nav.newSession(),
      newGroup: () => {
        this.sidebar.beginNewGroup(this.nav.activeList());
      },
      openPalette: (mode) => {
        this.composer.mention?.hide();
        this.palette.open(mode);
      },
      setMobilePage: (p) => this.setMobilePage(p),
      archiveCurrent: () => this.actions.archiveCurrent(),
      forkCurrent: () => this.nav.forkThread(this.nav.curThread),
      doLogout: () => this.actions.doLogout(),
      toggleArchived: () => this.actions.toggleArchived(),
      selectSource: (src) => this.nav.selectSource(src),
    });
    bindConfigEvents(this.composer, this.palette, {
      renderThreadLists: () => this.nav.renderLists(),
      searchThreads: (q) => this.nav.refresh(q),
      togglePlanMode: () => this.togglePlanMode(),
      searchPalette: (q) => this.nav.refreshPalette(q),
      firstMatch: (q) => this.model.filtered(q)[0],
      selectThread: (tk) => this.nav.select(tk),
      openSessions: () => this.openSessions(),
      openSettingsTab: (tab) => this.openSettingsTab(tab),
      focusWorkspace: () => this.focusWorkspace(),
      switchAgent: (spec) => {
        void this.agentBar.switchTo(spec || 'main');
      },
    });
    bindGlobalUi(this.doc, this.win, {
      onLogin: () => this.showApp(),
      onDropFiles: (files) => {
        this.composer.uploadFiles(files, this.nav.curThread);
      },
      onTogglePalette: () => this.togglePalette(),
      onOpenFiles: () => this.openFiles(),
      canOpenFiles: () => this.canInterceptFileSearch(),
      onOpenFind: () => this.openFindFromShortcut(),
      onEscape: () => this.handleEscape(),
      onDecide: (d) => this.actions.decide(d),
      getKnownThreads: () => [...this.model.byKey.keys()],
      getLastThread: () => this.routeFallbackThread || readText(STORAGE_KEYS.lastThread, '') || DEFAULT_THREAD,
      onHashThread: (tk, routeInfo = {}) => {
        void this.handleHashRoute(tk, routeInfo);
      },
    });
    byId(this.doc, 'promptNavBtn')?.addEventListener('click', () => {
      this.wsDrawer.toggle('prompts');
    });
    byId(this.doc, 'dashboardBtn')?.addEventListener('click', () => {
      this.dashboard.open();
    });
    byId(this.doc, 'mOpenDashboard')?.addEventListener('click', () => {
      this.dashboard.open();
    });
    byId(this.doc, 'dashboardCloseBtn')?.addEventListener('click', () => {
      this.dashboard.close();
    });
    this.dashboard.overlay()?.addEventListener('mousedown', (ev) => {
      if (ev.target === this.dashboard.overlay()) {
        this.dashboard.close();
      }
    });
    this.dashboard.overlay()?.addEventListener('keydown', (ev) => {
      this.dashboard.handleKey(ev);
    });
    this.doc
      .querySelector('#mobileDashboard [data-m-back]')
      ?.addEventListener('click', () => {
        this.dashboard.close(true);
      });
    this.doc.addEventListener('keydown', (ev) => {
      const cfgOverlay = byId(this.doc, 'modelCfgOverlay');
      if (
        !shouldStepPromptNav(ev, {
          paletteOpen: this.palette.isOpen(),
          dashboardOpen: this.dashboard.isOpen(),
          rollbackOpen: Boolean(this.wsDrawer?.isRollbackOpen()),
          modalOpen: Boolean(
            this.groupMenu?.isOpen?.() ||
              this.modelSettings?.isOpen?.() ||
              (cfgOverlay && !cfgOverlay.classList.contains('hidden')),
          ),
        })
      ) {
        return;
      }
      ev.preventDefault();
      this.promptNav.step(ev.key === 'ArrowUp' ? -1 : 1);
    });
    let wasMobile = this.isMobile();
    this.win.addEventListener('resize', () => {
      const mobile = this.isMobile();
      if (mobile !== wasMobile) {
        wasMobile = mobile;
        this.nav.renderLists();
      }
    });
  }

  syncModeChip() {
    const btn = byId(this.doc, 'modeBtn');
    if (!btn) {
      return;
    }
    const isPlan = this.executionMode === 'plan';
    btn.textContent = isPlan ? '计划模式' : '执行模式';
    btn.classList.toggle('plan-on', isPlan);
    btn.setAttribute('aria-pressed', String(isPlan));
    btn.title = isPlan
      ? '计划模式（只读规划，批准后开始执行）· Shift+Tab 切换'
      : '执行模式 · Shift+Tab 切换到计划模式';
  }

  togglePlanMode() {
    const base = this._planPendingTarget ?? this.executionMode;
    const next = base === 'plan' ? 'normal' : 'plan';
    this._planPendingTarget = next;
    const prev = this._planChain || Promise.resolve();
    const job = prev.catch(() => {}).then(async () => {
      const r = await postControl(
        this.nav.curThread,
        { action: 'plan', target: next },
        this.api,
      );
      const data = await r.json().catch(() => ({}));
      if (!r.ok || data.ok === false) {
        this.feed.appendSystem(
          '切换模式失败: ' + (data.error || String(r.status)),
        );
        return;
      }
      this.executionMode = data.execution_mode || next;
      this.syncModeChip();
    });
    const tracked = job.finally(() => {
      if (this._planChain === tracked) {
        this._planChain = null;
        this._planPendingTarget = null;
      }
    });
    this._planChain = tracked;
    return tracked;
  }

  canInterceptFileSearch() {
    const appEl = byId(this.doc, IDS.appView);
    if (!appEl || appEl.classList.contains('hidden')) {
      return false;
    }
    if (this.dashboard?.isOpen() || this.groupMenu?.isOpen()) {
      return false;
    }
    const cfg = byId(this.doc, 'modelCfgOverlay');
    if (cfg && !cfg.classList.contains('hidden')) {
      return false;
    }
    if (this.wsDrawer?.isRollbackOpen() || this.palette?.isOpen()) {
      return false;
    }
    if (this.isMobile() && appEl.dataset.mobilePage !== 'chat') {
      return false;
    }
    return Boolean(this.wsDrawer?.prepareFileSearch?.());
  }

  openFiles() {
    if (this.wsDrawer && !this.wsDrawer.isOpen() && this.isMobile()) {
      this.setMobilePage('chat');
    }
    this.palette.open('files');
    this.syncInert();
  }

  async wsFilePaletteItems() {
    this.wsApi.setThread(this.nav.curThread);
    const data = await this.wsApi.fileIndex();
    return data?.files || [];
  }

  openCodeInDrawer(target) {
    if (target?.path && target.preferPreview) {
      this.wsDrawer.openPreviewPath(target.path);
    } else if (target?.path) {
      this.wsDrawer.openFile(target.path);
    } else if (target?.snippet) {
      this.wsDrawer.openSnippet(target.snippet);
    }
  }

  canOpenFind() {
    const doc = this.doc;
    if (this.palette.isOpen() || this.dashboard.isOpen()) {
      return false;
    }
    if (this.groupMenu?.isOpen?.() || this.modelSettings?.isOpen?.()) {
      return false;
    }
    const cfgOverlay = byId(doc, 'modelCfgOverlay');
    if (cfgOverlay && !cfgOverlay.classList.contains('hidden')) {
      return false;
    }
    if (!this.nav.curThread) {
      return false;
    }
    if (
      this.isMobile() &&
      byId(doc, IDS.appView).dataset.mobilePage !== 'chat'
    ) {
      return false;
    }
    const active = doc.activeElement;
    if (active) {
      if (this.findBar?.isOpen() && active === this.findBar.els.input) {
        return true;
      }
      const tag = (active.tagName || '').toLowerCase();
      if (
        tag === 'input' ||
        tag === 'textarea' ||
        tag === 'select' ||
        tag === 'iframe' ||
        active.isContentEditable
      ) {
        return false;
      }
      if (active.closest?.('.code-preview-frame, iframe')) {
        return false;
      }
    }
    return true;
  }

  openFindFromShortcut() {
    if (!this.canOpenFind()) {
      return false;
    }
    const selection = String(this.win.getSelection?.()?.toString() || '').trim();
    const singleLine =
      selection && !selection.includes('\n') ? selection.slice(0, 200) : undefined;
    this.findBar.open({ query: singleLine, select: true });
    return true;
  }

  async startNewWatchPlan() {
    this.dashboard?.close();
    this.setMobilePage('chat');
    this.syncInert();
    this.composer.setInputValue('帮我新建一个盯盘，目标：');
    this.composer.focus();
    const input = this.doc.getElementById('msgInput');
    const len = input?.value?.length || 0;
    input?.setSelectionRange?.(len, len);
    if (this.executionMode !== 'plan' && this._planPendingTarget !== 'plan') {
      await this.togglePlanMode();
    }
  }

  async navigateToThreadAnchor(tk, anchor = null, query = '') {
    if (!tk) {
      return;
    }
    this.dashboard?.close();
    this.setMobilePage('chat');
    this.syncInert();
    const spec = anchor?.specialist || 'main';
    if (spec && this.agentBar?.focus && this.agentBar.focus !== spec) {
      await this.agentBar.switchTo(spec);
    }
    if (tk !== this.nav.curThread) {
      await this.nav.open(tk);
    } else {
      this.nav.select(tk);
    }
    if (anchor && (anchor.task_id || anchor.event_seq || anchor.turn)) {
      await this.findBar.revealAnchor({ thread_key: tk, ...anchor }, query);
    }
  }

  async searchMessagesGlobal(query, opt = {}) {
    const category = opt.category || 'all';
    const base = new URLSearchParams({ q: query, limit: '50' });
    if (opt.include_archived) {
      base.set('include_archived', '1');
    }
    const fetchKind = async (kind) => {
      const params = new URLSearchParams(base);
      if (kind) {
        params.set('kind', kind);
      }
      const r = await this.api('/api/search?' + params.toString(), {
        signal: opt.signal,
      });
      if (!r.ok) {
        return { hits: [], partial: false };
      }
      return r.json();
    };
    if (category === 'approval' || category === 'error') {
      return fetchKind(category);
    }
    if (category === 'attachment') {
      const [atts, arts] = await Promise.all([
        fetchKind('attachment'),
        fetchKind('artifact'),
      ]);
      const hits = [...(atts.hits || []), ...(arts.hits || [])].sort(
        (a, b) => String(b.occurred_at || '').localeCompare(String(a.occurred_at || '')),
      );
      return {
        hits: hits.slice(0, 50),
        partial: Boolean(atts.partial || arts.partial),
        reason: arts.reason || atts.reason || '',
        backlog: Math.max(Number(atts.backlog) || 0, Number(arts.backlog) || 0),
        lagging: Boolean(atts.lagging || arts.lagging),
      };
    }
    return fetchKind('');
  }

  buildGlobalSearchItems(hits, query) {
    return buildSearchPaletteItems(hits, query, (hit, q) => {
      void this.openGlobalSearchHit(hit, q);
    });
  }

  async openGlobalSearchHit(hit, query) {
    this.palette.close();
    this.syncInert();
    if (
      hit.kind === 'attachment' &&
      hit.url &&
      !hit.task_id &&
      this.workspaceDrawer?.openAttachment
    ) {
      this.workspaceDrawer.openAttachment({
        url: hit.url,
        name: hit.title || hit.thread_title || 'attachment',
        mime: hit.mime_type || '',
      });
      this.syncInert();
      return;
    }
    const targetTk = hit.thread_key || this.nav.curThread;
    if (targetTk && targetTk !== this.nav.curThread) {
      await this.nav.open(targetTk);
      if (this.nav.curThread !== targetTk) {
        return;
      }
    }
    const spec = hit.specialist || 'main';
    if (this.agentBar.focus && this.agentBar.focus !== spec) {
      await this.agentBar.switchTo(spec);
    }
    if (targetTk && this.nav.curThread !== targetTk) {
      return;
    }
    await this.findBar.reveal(hit, query);
  }

  togglePalette() {
    if (this.palette.isOpen()) {
      this.palette.close();
    } else {
      this.palette.open('root');
    }
    this.syncInert();
  }

  handleEscape() {
    if (this.wsDrawer?.isRollbackOpen()) {
      this.wsDrawer.closeOverlay();
    } else if (this.ctxHud?.popoverOpen) {
      this.ctxHud.closePopover();
    } else if (this.palette.isOpen()) {
      this.palette.backOrClose();
      this.syncInert();
    } else if (this.dashboard.isOpen()) {
      this.dashboard.close();
    } else if (this.groupMenu.isOpen()) {
      this.groupMenu.close();
    } else if (this.wsDrawer?.isPreviewMaximized()) {
      this.wsDrawer.setPreviewMax(false);
    } else if (this.wsDrawer?.isOverlayOpen()) {
      this.wsDrawer.closeOverlay();
    } else if (this.promptNav.root.classList.contains('is-open')) {
      this.promptNav.closeOverlay();
    } else if (this.findBar?.isOpen()) {
      this.findBar.close();
    } else if (this.feed?.board?.open) {
      this.feed.board.closePopover({ restoreFocus: true });
    } else {
      const stopConfirm = byId(this.doc, 'stopConfirmBar');
      if (stopConfirm && !stopConfirm.classList.contains('hidden')) {
        this.feed?.cancelStopConfirm?.();
        stopConfirm.classList.add('hidden');
      } else if (byId(this.doc, IDS.appView).dataset.mobilePage !== 'chat') {
        this.setMobilePage('chat');
      }
    }
  }
}

new NikaApp(document, window).start();
