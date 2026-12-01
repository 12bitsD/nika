import { byId } from './controls.js';
import { IDS } from './store.js';

function collectPastedFiles(clipboardData) {
  const files = [];
  for (const it of clipboardData?.items || []) {
    if (it.kind === 'file') {
      const f = it.getAsFile();
      if (f) {
        files.push(f);
      }
    }
  }
  return files;
}

export function bindComposerEvents(doc, composer, palette, handlers) {
  const input = composer.input;
  input.addEventListener('input', () => composer.updateChrome());
  input.addEventListener('focus', () => composer.updateChrome());
  input.addEventListener('blur', () => {
    setTimeout(() => composer.updateChrome(), 120);
  });
  input.addEventListener('keydown', (e) => {
    if (palette.handleSlashKey(e)) {
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      byId('composeForm').requestSubmit();
    }
  });
  input.addEventListener('paste', (e) => {
    const files = collectPastedFiles(e.clipboardData);
    composer.uploadFiles(files, handlers.currentThread());
  });
  byId('composeForm').onsubmit = (e) => {
    e.preventDefault();
    const tk = handlers.currentThread();
    const gen = handlers.generation();
    const isCurrent = () => {
      return handlers.currentThread() === tk && handlers.generation() === gen;
    };
    composer.submit(tk, isCurrent);
  };
  byId('pickFileBtn').onclick = () => composer.fileInput.click();
  composer.fileInput.onchange = async (e) => {
    await composer.uploadFiles(e.target.files, handlers.currentThread());
    e.target.value = '';
  };
  byId(IDS.stopBtn).onclick = handlers.stopCurrent;
  byId('approveBtn').onclick = () => handlers.decide('approve');
  byId('rejectBtn').onclick = () => handlers.decide('reject');
}

export function bindNavEvents(doc, actions) {
  for (const id of ['newBtn', 'mobileNewBtn', 'mNewBtn']) {
    byId(id).onclick = actions.newSession;
  }
  byId('mobileNavBtn').onclick = () => actions.setMobilePage('sessions');
  doc.querySelectorAll('[data-m-back]').forEach((btn) => {
    btn.onclick = () => {
      const target = btn.closest('#mobileGuide') ? 'sessions' : 'chat';
      actions.setMobilePage(target);
    };
  });
  byId('mOpenGuide').onclick = () => actions.setMobilePage('guide');
  byId('collapseSideBtn').onclick = () => {
    doc.querySelector('.workbench').classList.toggle('side-collapsed');
  };
  byId('archBtn').onclick = actions.archiveCurrent;
  byId('logoutBtn').onclick = actions.doLogout;
  byId(IDS.archToggleBtn).onclick = actions.toggleArchived;
  byId('guideFocusBtn').onclick = () => {
    doc.querySelector('.workbench').classList.remove('side-collapsed');
    byId(IDS.sideSearch).focus();
  };
  doc.querySelectorAll('.src-tab').forEach((btn) => {
    btn.onclick = () => actions.selectSource(btn.dataset.src || '');
  });
}

function bindSearchInput(id, actions) {
  const el = byId(id);
  el.addEventListener('input', actions.renderThreadLists);
  el.addEventListener('keydown', (e) => {
    const first = actions.firstMatch(el.value);
    if (e.key === 'Enter' && first) {
      actions.selectThread(first.thread_key);
    }
  });
}

export function bindConfigEvents(composer, palette, actions) {
  bindSearchInput(IDS.sideSearch, actions);
  bindSearchInput(IDS.mSearch, actions);
  byId('paletteBtn').onclick = () => palette.open('root');
  byId(IDS.threadTitleBtn).onclick = actions.openSessions;
  byId(IDS.themeBtn).onclick = () => palette.open('theme');
  byId('wsBtn').onclick = actions.focusWorkspace;
  composer.wsInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === 'Escape') {
      e.preventDefault();
      composer.commitWorkspace();
      composer.focus();
    }
  });
  composer.wsInput.addEventListener('blur', () => {
    composer.commitWorkspace();
  });
  composer.specSel.addEventListener('change', () => {
    composer.setSpecialist(composer.specSel.value);
    actions.switchAgent?.(composer.specSel.value);
  });
  composer.mSpecSel.addEventListener('change', () => {
    composer.setSpecialist(composer.mSpecSel.value);
    actions.switchAgent?.(composer.mSpecSel.value);
  });
  composer.mWsInput.addEventListener('change', () => {
    composer.setWorkspace(composer.mWsInput.value.trim());
  });
  palette.els.input.addEventListener('input', () => {
    palette.index = 0;
    palette.render();
  });
  palette.els.input.addEventListener('keydown', (e) => {
    palette.handleKey(e);
  });
  palette.els.overlay.addEventListener('mousedown', (e) => {
    if (e.target === palette.els.overlay) {
      palette.close();
    }
  });
}
