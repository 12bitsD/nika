import { setRunningUi } from './controls.js';
import {
  buildRootCommands,
  buildSessionPaletteItems,
  buildStarterPaletteItems,
} from './palette_items.js';

function handleSent(app, label, steered, taskId) {
  const id = taskId || app.feed.lastTaskId;
  const sessionId = app.agentBar.activeSessionId();
  app.feed.appendUserMessage(label, id, {
    isSteer: steered,
    specialist: app.composer.specialist,
    sessionId,
  });
  if (steered) {
    app.feed.appendSystem('已注入当前运行中的任务', sessionId);
    return;
  }
  const labelText = app.composer.specialist + ' · queued';
  setRunningUi(app.doc, true, labelText);
}

export function createComposerHooks(app) {
  return {
    api: (url, opt) => app.api(url, opt),
    currentThread: () => app.nav.curThread,
    notify: (msg) => app.feed.appendSystem(msg),
    closePalette: () => app.palette.close(),
    openPalette: (mode) => app.palette.open(mode),
    setMobilePage: (page) => app.setMobilePage(page),
    isMobile: () => app.isMobile(),
    hasTurns: () => app.feed.hasTurns(),
    newSession: () => app.nav.newSession(),
    applyTheme: (id) => app.applyTheme(id),
    slashCommands: () => app.slashDefs,
    onSlashInput: (val) => app.palette.updateSlash(val),
    onSettled: () => app.nav.refresh(),
    switchAgent: (spec) => {
      void app.agentBar.switchTo(spec);
    },
    onSent: (label, steered, taskId) => {
      handleSent(app, label, steered, taskId);
    },
  };
}

function rootCommands(app) {
  return buildRootCommands(() => createPaletteActions(app).getContext(), {
    newSession: () => app.nav.newSession(),
    openPalette: (mode) => app.palette.open(mode),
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
    starterItems: () => buildStarterPaletteItems((s) => {
      app.composer.applyStarter(s);
    }),
    sessionItems: () => buildSessionPaletteItems(app.model, (tk) => {
      app.palette.close();
      app.nav.select(tk);
    }),
    slashCommands: () => app.slashDefs,
    applyTheme: (id) => app.applyTheme(id),
    setSpecialist: (spec) => {
      app.composer.setSpecialist(spec);
      void app.agentBar.switchTo(spec);
    },
    selectSource: (src) => app.nav.selectSource(src),
    refreshThreads: () => app.nav.refresh(),
    focusComposer: () => app.composer.focus(),
    clearComposer: () => app.composer.clear(),
  };
}
