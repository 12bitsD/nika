import { isImeComposing } from './controls.js';
import { bindSettingsTabs } from './model_settings.js';
import { IDS, STORAGE_KEYS, writeText } from './store.js';

const SEARCH_DEBOUNCE_MS = 150;
const GLOBAL_SEARCH_DEBOUNCE_MS = 200;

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

function submitComposer(composer, handlers, modeOverride = '') {
  const tk = handlers.currentThread();
  const gen = handlers.generation();
  const isCurrent = () => {
    return handlers.currentThread() === tk && handlers.generation() === gen;
  };
  void composer.submit(tk, isCurrent, modeOverride);
}

export function bindComposerEvents(doc, composer, palette, handlers) {
  const input = composer.input;
  const modeBtn = doc.getElementById('sendModeToggle');
  if (modeBtn) {
    modeBtn.onclick = () => composer.toggleSendMode();
  }
  input.addEventListener('input', () => {
    composer.mention?.noteInput();
    composer.updateChrome();
  });
  input.addEventListener('focus', () => composer.updateChrome());
  input.addEventListener('blur', () => {
    setTimeout(() => composer.updateChrome(), 120);
  });
  input.addEventListener('keydown', (e) => {
    if (composer.mention?.handleKey(e)) {
      return;
    }
    if (palette.handleSlashKey(e)) {
      return;
    }
    if (e.key === 'Tab' && e.shiftKey && !isImeComposing(e)) {
      e.preventDefault();
      handlers.togglePlanMode?.();
      return;
    }
    const isIme = isImeComposing(e);
    if (e.key !== 'Enter' || e.shiftKey || isIme) {
      return;
    }
    if (e.metaKey || e.ctrlKey) {
      e.preventDefault();
      submitComposer(composer, handlers, composer.oppositeSendMode());
      return;
    }
    e.preventDefault();
    submitComposer(composer, handlers, '');
  });
  input.addEventListener('keyup', (e) => {
    const navKeys = [
      'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown',
      'Home', 'End', 'PageUp', 'PageDown',
    ];
    if (navKeys.includes(e.key)) {
      composer.mention?.onCaretMove();
    }
  });
  input.addEventListener('click', () => composer.mention?.onCaretMove());
  input.addEventListener('compositionstart', () => {
    composer.mention?.setComposing(true);
  });
  input.addEventListener('compositionend', () => {
    composer.mention?.setComposing(false);
  });
  input.addEventListener('paste', (e) => {
    const files = collectPastedFiles(e.clipboardData);
    composer.uploadFiles(files, handlers.currentThread());
  });
  doc.getElementById('composeForm').onsubmit = (e) => {
    e.preventDefault();
    submitComposer(composer, handlers, '');
  };
  doc.getElementById('pickFileBtn').onclick = () => composer.fileInput.click();
  composer.fileInput.onchange = async (e) => {
    await composer.uploadFiles(e.target.files, handlers.currentThread());
    e.target.value = '';
  };
  doc.getElementById(IDS.stopBtn).onclick = handlers.stopCurrent;
  doc.getElementById('approveBtn').onclick = () => handlers.decide('approve');
  doc.getElementById('rejectBtn').onclick = () => handlers.decide('reject');
  const prevDecision = doc.getElementById('decisionPrevBtn');
  if (prevDecision) {
    prevDecision.onclick = () => handlers.cycleDecision?.(-1);
  }
  const nextDecision = doc.getElementById('decisionNextBtn');
  if (nextDecision) {
    nextDecision.onclick = () => handlers.cycleDecision?.(1);
  }
  const stopOk = doc.getElementById('stopConfirmOk');
  if (stopOk) {
    stopOk.onclick = () => handlers.confirmStopAll?.();
  }
  const stopCancel = doc.getElementById('stopConfirmCancel');
  if (stopCancel) {
    stopCancel.onclick = () => handlers.cancelStopAll?.();
  }
}

export function bindNavEvents(doc, actions) {
  for (const id of ['newBtn', 'mobileNewBtn', 'mNewBtn']) {
    doc.getElementById(id).onclick = actions.newSession;
  }
  if (actions.newGroup) {
    for (const id of ['newGroupBtn', 'mNewGroupBtn']) {
      const btn = doc.getElementById(id);
      if (btn) {
        btn.onclick = actions.newGroup;
      }
    }
  }
  doc.getElementById('mobileNavBtn').onclick = () => {
    actions.setMobilePage('sessions');
  };
  doc.querySelectorAll('[data-m-back]').forEach((btn) => {
    btn.onclick = () => {
      const target = btn.closest('#mobileGuide, #mobileDashboard') ? 'sessions' : 'chat';
      actions.setMobilePage(target);
    };
  });
  doc.getElementById('mOpenGuide').onclick = () => {
    actions.setMobilePage('guide');
  };
  doc.getElementById('collapseSideBtn').onclick = () => {
    const wb = doc.querySelector('.workbench');
    wb.classList.toggle('side-collapsed');
    const collapsed = wb.classList.contains('side-collapsed');
    writeText(STORAGE_KEYS.sidebar, collapsed ? '1' : '0');
  };
  doc.getElementById('archBtn').onclick = actions.archiveCurrent;
  const forkBtn = doc.getElementById('forkBtn');
  if (forkBtn && actions.forkCurrent) {
    forkBtn.onclick = actions.forkCurrent;
  }
  doc.getElementById('logoutBtn').onclick = actions.doLogout;
  const mLogout = doc.getElementById('mLogoutBtn');
  if (mLogout) {
    mLogout.onclick = actions.doLogout;
  }
  doc.getElementById(IDS.archToggleBtn).onclick = actions.toggleArchived;
  doc.getElementById(IDS.mArchToggleBtn).onclick = actions.toggleArchived;
  doc.querySelectorAll('.src-tab').forEach((btn) => {
    btn.onclick = () => actions.selectSource(btn.dataset.src || '');
  });
}

function bindSearchInput(doc, id, actions) {
  const el = doc.getElementById(id);
  let timer = null;
  el.addEventListener('input', () => {
    const peerId = id === IDS.sideSearch ? IDS.mSearch : IDS.sideSearch;
    doc.getElementById(peerId).value = el.value;
    actions.renderThreadLists();
    if (timer !== null) {
      clearTimeout(timer);
    }
    timer = setTimeout(() => {
      timer = null;
      actions.searchThreads(el.value);
    }, SEARCH_DEBOUNCE_MS);
  });
  el.addEventListener('keydown', (e) => {
    if (isImeComposing(e)) {
      return;
    }
    const first = actions.firstMatch(el.value);
    if (e.key === 'Enter' && first) {
      actions.selectThread(first.thread_key);
    }
  });
}

function bindPaletteInput(palette, actions) {
  let timer = null;
  palette.els.input.addEventListener('input', () => {
    palette.index = 0;
    if (palette.mode === 'search') {
      if (!palette.els.input.value.trim()) {
        palette.resetSearch();
      }
      palette.render();
      if (timer !== null) {
        clearTimeout(timer);
      }
      timer = setTimeout(() => {
        timer = null;
        if (palette.isOpen() && palette.mode === 'search') {
          void palette.searchGlobal(palette.els.input.value);
        }
      }, GLOBAL_SEARCH_DEBOUNCE_MS);
      return;
    }
    palette.render();
    if (palette.mode === 'workspace') {
      if (timer !== null) {
        clearTimeout(timer);
      }
      timer = setTimeout(() => {
        timer = null;
        if (palette.isOpen() && palette.mode === 'workspace') {
          void palette.searchWorkspaces(palette.els.input.value);
        }
      }, SEARCH_DEBOUNCE_MS);
      return;
    }
    if (timer !== null) {
      clearTimeout(timer);
    }
    timer = setTimeout(() => {
      timer = null;
      const searchesSessions =
        palette.mode === 'root' || palette.mode === 'sessions';
      if (palette.isOpen() && searchesSessions) {
        actions.searchPalette(palette.els.input.value);
      }
    }, SEARCH_DEBOUNCE_MS);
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

export function bindConfigEvents(composer, palette, actions) {
  const doc = composer.doc;
  bindSearchInput(doc, IDS.sideSearch, actions);
  bindSearchInput(doc, IDS.mSearch, actions);
  doc.getElementById('paletteBtn').onclick = () => palette.open('root');
  const modelBtn = doc.getElementById('modelBtn');
  if (modelBtn) {
    modelBtn.onclick = () => palette.open('model');
  }
  const modeBtn = doc.getElementById('modeBtn');
  if (modeBtn && actions.togglePlanMode) {
    modeBtn.onclick = () => actions.togglePlanMode();
  }
  const reviseBtn = doc.getElementById('reviseBtn');
  if (reviseBtn) {
    reviseBtn.onclick = () => {
      const note = doc.getElementById(IDS.decisionNote)?.value || '';
      actions.decide('revise', note);
    };
  }
  if (actions.openSettingsTab) {
    bindSettingsTabs(doc, actions.openSettingsTab);
  }
  doc.getElementById(IDS.threadTitleBtn).onclick = actions.openSessions;
  doc.getElementById(IDS.themeBtn).onclick = () => palette.open('theme');
  doc.getElementById('wsBtn').onclick = (e) => {
    e?.stopPropagation?.();
    if (typeof composer.toggleWsMenu === 'function') {
      composer.toggleWsMenu();
    } else {
      actions.focusWorkspace?.();
    }
  };
  if (composer.wsMenu) {
    composer.wsMenu.onclick = (e) => {
      const item = e?.target?.closest?.('[data-ws-value], [data-ws-custom]');
      if (!item) return;
      e.stopPropagation?.();
      if (item.dataset.wsCustom) {
        composer.focusCustomWorkspace(false);
      } else {
        composer.setWorkspace(item.dataset.wsValue || '');
        composer.closeWsMenu();
      }
    };
  }
  doc.addEventListener?.('click', (e) => {
    if (!composer.wsMenu || composer.wsMenu.classList.contains('hidden')) return;
    if (!e?.target?.closest?.('.ws-picker-wrap')) composer.closeWsMenu();
  });
  doc.getElementById('mOpenGuide')?.addEventListener('click', () => {
    void composer.ensureCatalogs?.(false);
  });
  for (const sel of [composer.deviceSel, composer.mDeviceSel, composer.mWsSelect]) {
    sel?.addEventListener('focus', () => { void composer.ensureCatalogs?.(false); });
    sel?.addEventListener('pointerdown', () => { void composer.ensureCatalogs?.(false); });
  }
  composer.deviceSel?.addEventListener('change', () => {
    composer.setDevice(composer.deviceSel.value);
  });
  composer.mDeviceSel?.addEventListener('change', () => {
    composer.setDevice(composer.mDeviceSel.value);
  });
  composer.mWsSelect?.addEventListener('change', () => {
    const val = composer.mWsSelect.value;
    if (val === '__custom__') {
      composer.focusCustomWorkspace(true);
      return;
    }
    composer.setWorkspace(val);
  });
  composer.wsInput.addEventListener('keydown', (e) => {
    if (isImeComposing(e)) return;
    if (e.key === 'Enter') {
      e.preventDefault();
      composer.commitWorkspace();
      composer.focus();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation?.();
      composer.cancelWorkspace();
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
  composer.mWsInput.addEventListener('focus', () => {
    composer.mWsInput.blur?.();
    actions.focusWorkspace?.();
  });
  bindPaletteInput(palette, actions);
}
