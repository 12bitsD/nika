import { headingSlug } from './escape.js';
import { DEFAULT_THREAD, IDS, threadApiUrl } from './store.js';

export function isImeComposing(event) {
  return Boolean(event.isComposing || event.keyCode === 229);
}

export function byId(doc, id) {
  return doc.getElementById(id);
}

export function threadFromHash() {
  try {
    return decodeURIComponent(location.hash.slice(1)) || DEFAULT_THREAD;
  } catch (err) {
    return DEFAULT_THREAD;
  }
}

export function postControl(threadKey, payload, api = fetch) {
  return api(threadApiUrl(threadKey, '/control'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

function safeDecodeHash(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function findScopedAnchor(turn, ids) {
  const escapeSel = globalThis.CSS?.escape || ((v) => v);
  for (const id of ids) {
    const hit = turn?.querySelector?.('#' + escapeSel(id));
    if (hit) {
      return hit;
    }
  }
  return null;
}

export function bindInternalAnchors(root, doc) {
  root.addEventListener('click', (ev) => {
    const link = ev.target?.closest?.('a');
    const href = link?.getAttribute?.('href') || '';
    if (!link || !href.startsWith('#')) {
      return;
    }
    ev.preventDefault();
    const id = safeDecodeHash(href.slice(1));
    if (!id) {
      return;
    }
    const ids = ['md-' + headingSlug(id), 'md-' + id, id];
    const scoped = findScopedAnchor(link.closest?.('.turn'), ids);
    const target =
      scoped || ids.map((key) => doc.getElementById(key)).find(Boolean);
    target?.scrollIntoView?.({ behavior: 'smooth' });
  });
}

export function setRunningUi(doc, running, label) {
  doc.getElementById(IDS.stopBtn).classList.toggle('hidden', !running);
  const send = doc.getElementById(IDS.sendBtn);
  send.classList.remove('hidden');
  send.title = running ? '插话 (Enter)' : '发送 (Enter)';
  const state = doc.getElementById(IDS.runState);
  const next = running ? label || 'running' : '';
  if (state.textContent !== next) {
    state.textContent = next;
  }
  state.classList.toggle('running', running);
}

export function showApprovalUi(doc, approval) {
  const bar = doc.getElementById(IDS.decisionBar);
  if (!approval) {
    bar.classList.add('hidden');
    return;
  }
  doc.getElementById(IDS.decisionPrompt).textContent = approval.text;
  bar.classList.remove('hidden');
}

function bindLoginForm(doc, onSuccess) {
  doc.getElementById('loginForm').onsubmit = async (e) => {
    e.preventDefault();
    const errEl = doc.getElementById('loginErr');
    const pwd = doc.getElementById('pwd');
    errEl.textContent = '';
    const r = await fetch('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: pwd.value }),
    });
    if (r.ok) {
      pwd.value = '';
      onSuccess();
      return;
    }
    errEl.textContent =
      r.status === 429 ? '失败次数过多，请稍后再试' : '密码错误';
  };
}

function isPaletteShortcut(event) {
  return (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k';
}

export function bindGlobalUi(doc, win, handlers) {
  bindLoginForm(doc, handlers.onLogin);
  const appView = () => doc.getElementById(IDS.appView);
  doc.addEventListener('dragover', (e) => {
    if (e.dataTransfer?.types.includes('Files')) {
      e.preventDefault();
    }
  });
  doc.addEventListener('drop', (e) => {
    const files = e.dataTransfer?.files;
    const appHidden = appView().classList.contains('hidden');
    if (!files?.length || appHidden) {
      return;
    }
    e.preventDefault();
    handlers.onDropFiles(files);
  });
  doc.addEventListener('keydown', (e) => {
    const appVisible = !appView().classList.contains('hidden');
    if (isPaletteShortcut(e) && appVisible) {
      e.preventDefault();
      handlers.onTogglePalette();
    } else if (e.key === 'Escape') {
      handlers.onEscape();
    }
  });
  win.addEventListener('hashchange', () => {
    const tk = threadFromHash();
    if (!appView().classList.contains('hidden')) {
      handlers.onHashThread(tk);
    }
  });
}
