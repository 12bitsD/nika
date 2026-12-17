import { setRunningUi } from './controls.js';
import { threadStore } from './thread_store.js';
import {
  buildRootCommands,
  buildSessionPaletteItems,
} from './palette_items.js';

const rewindNotices = new Map();
const rewindWiredFeeds = new WeakSet();

function queueRewindNotice(tk, text, gen = 0) {
  if (!tk || !text) return;
  const list = rewindNotices.get(tk) || [];
  list.push({ text, gen: Number(gen) || 0, rendered: false });
  rewindNotices.set(tk, list);
}

function markRewindNoticesRendered(app) {
  const tk = app.nav?.curThread || '';
  const list = tk ? rewindNotices.get(tk) : null;
  if (!list || !list.length) return;
  const curGen = Number(app.session?.generation) || 0;
  for (const entry of list) {
    if (entry.gen <= curGen) entry.rendered = true;
  }
}

function flushRewindNotices(app) {
  const tk = app.nav?.curThread || '';
  const list = tk ? rewindNotices.get(tk) : null;
  if (!list || !list.length) return;
  const curGen = Number(app.session?.generation) || 0;
  const ready = [];
  const rest = [];
  for (const entry of list) {
    if (entry.rendered && entry.gen <= curGen) ready.push(entry);
    else rest.push(entry);
  }
  if (rest.length) rewindNotices.set(tk, rest);
  else rewindNotices.delete(tk);
  for (const entry of ready) {
    app.feed?.appendSystem?.(
      entry.text,
      app.agentBar?.activeSessionId?.() || '',
      'main',
    );
  }
}

function handleSent(app, label, steered, taskId, meta = {}) {
  threadStore.bumpLocal(app.nav?.curThread || '');
  const id = taskId || app.feed.lastTaskId;
  const resumed = steered && Boolean(app.feed.approvalId);
  const agent = app.composer.specialist || app.agentBar?.focus || 'main';
  const sessionId = app.agentBar?.activeSessionId() || '';
  app.feed.appendUserMessage(label, id, {
    isSteer: steered,
    specialist: steered ? '' : agent,
    sessionId,
    attachments: Array.isArray(meta.attachments) ? meta.attachments : [],
  });
  if (steered) {
    const note = resumed ? '已恢复等待中的任务' : '已注入当前运行中的任务';
    app.feed.appendSystem(note, sessionId, agent);
    return;
  }
  if (meta.queued) {
    app.feed.appendSystem('已加入待发队列，等当前任务收尾后按序执行', sessionId, agent);
    void app.queueBar?.refresh();
    return;
  }
  if (app.feed.turns.get(id)?.terminal) {
    app.feed.syncRunning();
    return;
  }
  const labelText = app.composer.specialist + ' · queued';
  setRunningUi(app.doc, true, labelText);
}

export function createComposerHooks(app) {
  return {
    api: (url, opt) => app.api(url, opt),
    currentThread: () => app.nav.curThread,
    togglePlanMode: () => app.togglePlanMode(),
    openDashboard: () => app.dashboard?.open(),
    compactContext: () => app.compactContext(),
    clearContext: (arg) => app.clearContext(arg),
    notify: (msg) => app.feed.appendSystem(
      msg,
      app.agentBar?.activeSessionId() || '',
    ),
    closePalette: () => app.palette.close(),
    openPalette: (mode, opts) => {
      app.composer.mention?.hide();
      app.palette.open(mode, opts);
    },
    bindWorkspace: (path) => app.bindWorkspace(path),
    tryBindWorkspace: (arg) => app.tryBindWorkspace(arg),
    setMobilePage: (page) => app.setMobilePage(page),
    isMobile: () => app.isMobile(),
    hasTurns: () => app.feed.turns.size > 0,
    threadRow: (tk) => app.model.byKey.get(tk) || null,
    newSession: () => app.nav.newSession(),
    applyTheme: (id) => app.applyTheme(id),
    slashCommands: () => app.slashDefs,
    slashSkills: () => app.slashSkills?.list() || [],
    workspaceApi: () => app.wsDrawer?.api,
    onWorkspaceChange: () => app.wsDrawer?.onWorkspaceChanged?.(),
    slashSkillsReady: () => app.slashSkills?.ready(),
    slashSkillsEnsure: (name) => app.slashSkills?.ensureSkill(name),
    slashSkillsUnavailable: () => app.slashSkills?.isUnavailable() || false,
    onBtw: (question) => app.btwPanel?.ask(
      question,
      app.nav.curThread || 'web:draft',
    ),
    switchModel: (alias) => app.switchModel(alias),
    switchAgent: (spec) => {
      app.composer.setSpecialist(spec);
      if (app.agentBar) {
        void app.agentBar.switchTo(spec);
      }
    },
    hideSlash: () => app.palette.hideSlash(),
    threads: () => app.model?.threads || [],
    onSlashInput: (val) => app.palette.updateSlash(val),
    onSettled: (tk) => {
      if (tk) {
        void app.nav.flushPendingGroup(tk);
      }
      void app.nav.refresh();
    },
    onSent: (label, steered, taskId, meta) => {
      handleSent(app, label, steered, taskId, meta);
    },
    onSendStart: ({ clientRequestId }) => {
      app.feed?.noteLocalSend?.(clientRequestId);
    },
    hasRunningTurn: () => {
      const feed = app.feed;
      if (!feed) return false;
      return [...new Set(feed.turns.values())].some((v) => !v.terminal);
    },
    onDuplicate: ({ text, steered = false, queued = false }) => {
      // The retried send already landed server-side (first attempt timed out);
      // surface it without rendering a second user line or a ghost turn.
      const sessionId = app.agentBar?.activeSessionId?.() || '';
      const agent = app.composer?.specialist || app.agentBar?.focus || 'main';
      app.feed?.appendSystem?.(
        steered
          ? '已送达（首次提交已注入运行中的任务，无需重试）'
          : queued
            ? '已送达（首次提交已入队，无需重试）'
            : '已送达（首次提交已生效，无需重试）',
        sessionId,
        agent,
      );
      if (queued) {
        // The first attempt's queue entry exists server-side: refresh the bar
        // instead of leaving it stale until the next poll.
        void app.queueBar?.refresh?.();
      }
      app.feed?.hooks?.onPromptIndex?.();
    },
    onSendFailed: ({ clientRequestId }) => {
      app.feed?.clearLocalSend?.(clientRequestId);
    },
    onSendSettled: ({ clientRequestId }) => {
      // The request is done server-side with no further echo expected to claim
      // it, so its pending id and any echo shadow leave the feed's registries.
      app.feed?.clearLocalSend?.(clientRequestId);
    },
    onRewind: ({ threadKey, text, active = true }) => {
      const tk = threadKey || app.nav?.curThread || '';
      if (tk) app.session?.cache?.invalidate?.(tk);
      if (app.feed && !rewindWiredFeeds.has(app.feed)) {
        rewindWiredFeeds.add(app.feed);
        const hooks = app.feed.hooks || (app.feed.hooks = {});
        const prev = hooks.onHistoryRendered;
        hooks.onHistoryRendered = (info = {}) => {
          prev?.(info);
          // prepend distinguishes loadEarlier pages from in-place refreshes
          // (which also pass preserveScroll=true). Only a completed render
          // marks receipts ready; a reload that merely scheduled a retry does
          // not flush prematurely.
          if (!info || (!info.prepend && !info.missing)) {
            markRewindNoticesRendered(app);
            flushRewindNotices(app);
          }
        };
      }
      if (active && tk && tk === app.nav?.curThread) {
        void app.nav?.reloadCurrent?.();
      }
      const gen = Number(app.session?.generation) || 0;
      if (tk && text) queueRewindNotice(tk, text, gen);
    },
  };
}

function rootCommands(app) {
  return buildRootCommands(() => app.paletteActions.getContext(), {
    newSession: () => app.nav.newSession(),
    togglePlanMode: () => app.togglePlanMode(),
    openDashboard: () => {
      app.palette.close();
      app.dashboard?.open();
    },
    compactContext: () => {
      app.palette.close();
      void app.compactContext();
    },
    clearContext: (arg) => {
      app.palette.close();
      void app.clearContext(arg);
    },
    startWish: () => {
      app.palette.close();
      app.composer.setInputValue('/wish ');
      app.composer.focus();
    },
    openPalette: (mode) => {
      app.composer.mention?.hide();
      app.palette.open(mode);
    },
    focusWorkspace: () => app.focusWorkspace(),
    toggleArchived: () => {
      app.actions.toggleArchived();
      app.palette.open('root');
    },
    archiveCurrent: () => app.actions.archiveCurrent(),
    doLogout: () => app.actions.doLogout(),
  });
}

export function createPaletteActions(app) {
  return {
    getContext: () => ({
      theme: app.curTheme,
      specialist: app.composer.specialist,
      workspace: app.composer.workspace,
      sourceFilter: app.model.sourceFilter,
      showArchived: app.model.showArchived,
    }),
    commands: () => rootCommands(app),
    sessionItems: () => buildSessionPaletteItems(
      app.model,
      app.nav.paletteRows,
      (tk) => {
        app.palette.close();
        app.nav.select(tk);
      },
      app.nav.paletteQuery,
    ),
    slashCommands: () => app.slashDefs,
    applyTheme: (id) => app.applyTheme(id),
    setSpecialist: (spec) => {
      app.composer.setSpecialist(spec);
      if (app.agentBar) {
        void app.agentBar.switchTo(spec);
      }
    },
    selectSource: (src) => app.nav.selectSource(src),
    modelItems: () => app.modelPaletteItems(),
    fileItems: () =>
      app.wsFilePaletteItems ? app.wsFilePaletteItems() : Promise.resolve([]),
    openFile: (path) => app.wsDrawer?.openFile(path),
    quoteFile: (path) => {
      app.composer?.insertTextAtCursor('`' + path + '`');
    },
    refreshThreads: (q) => app.nav.refreshPalette(q),
    searchMessages: (q, opt) => app.searchMessagesGlobal(q, opt),
    searchWorkspaces: (q, opt) => app.wsApi.searchWorkspaces(q, opt),
    bindWorkspace: (path) => app.bindWorkspace(path),
    searchItems: (hits, q) => app.buildGlobalSearchItems(hits, q),
    focusComposer: () => app.composer.focus(),
    onVisibilityChange: () => app.syncInert?.(),
    clearComposer: () => app.composer.clear(),
    slashSkills: () => app.slashSkills?.list() || [],
    fillComposer: (text) => {
      app.composer.setInputValue(text);
      app.composer.focus();
      const end = text.length;
      app.composer.input.setSelectionRange?.(end, end);
    },
  };
}
