import { headingSlug } from './escape.js';
import { renderPlanCard } from './plan_card.js';
import {
  DEFAULT_THREAD,
  IDS,
  STORAGE_KEYS,
  readText,
  threadApiUrl,
} from './store.js';

export function isImeComposing(event) {
  return Boolean(event.isComposing || event.keyCode === 229);
}

export function byId(doc, id) {
  return doc.getElementById(id);
}

export function threadFromHash() {
  let fromHash = '';
  try {
    fromHash = decodeURIComponent(location.hash.slice(1));
  } catch (err) {
    fromHash = '';
  }
  if (fromHash) {
    return fromHash;
  }
  return readText(STORAGE_KEYS.lastThread, '') || DEFAULT_THREAD;
}

export function postControl(threadKey, payload, api = fetch) {
  return api(threadApiUrl(threadKey, '/control'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export function announceStatus(doc, text) {
  const live = doc.getElementById('srStatus');
  if (live && text) {
    live.textContent = text;
  }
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
  send.setAttribute('aria-label', running ? '向运行中的任务插话' : '发送消息');
  const state = doc.getElementById(IDS.runState);
  const next = running ? label || 'running' : '';
  if (state.textContent !== next) {
    state.textContent = next;
  }
  state.classList.toggle('running', running);
}

function renderApprovalBrief(briefEl, brief) {
  if (!briefEl) {
    return;
  }
  const data = brief || {};
  const parts = [];
  if (data.scope) {
    parts.push('范围：' + data.scope);
  }
  for (const item of data.items || []) {
    parts.push(item);
  }
  if (data.command) {
    parts.push('待执行命令（逐字）：\n' + data.command);
    if (data.cwd) {
      parts.push('工作目录：' + data.cwd);
    }
    if (data.device && data.device !== 'local') {
      parts.push('远端设备：' + data.device);
    }
  }
  briefEl.textContent = parts.join('\n');
  briefEl.classList.toggle('hidden', parts.length === 0);
}

export function setModeChip(doc, mode) {
  const isPlan = mode === 'plan';
  const btn = doc.getElementById('modeBtn');
  if (!btn) {
    return;
  }
  btn.textContent = isPlan ? 'Plan · 只读' : 'Normal';
  btn.dataset.mode = isPlan ? 'plan' : 'normal';
  btn.classList.toggle('plan-active', isPlan);
  btn.setAttribute('aria-pressed', isPlan ? 'true' : 'false');
}

function mountPlanCard(doc, approval, onDecide) {
  const mount = doc.getElementById('planCardMount');
  const prompt = doc.getElementById(IDS.decisionPrompt);
  const actions = doc.querySelector?.('#decisionBar .decision-actions');
  const isPlan = Boolean(approval && approval.brief?.scope === 'plan_execute');
  if (!mount) {
    return;
  }
  if (isPlan) {
    renderPlanCard(doc, mount, approval, onDecide);
    mount.classList.remove('hidden');
  } else {
    mount.replaceChildren();
    mount.classList.add('hidden');
  }
  prompt?.classList.toggle('hidden', isPlan);
  actions?.classList.toggle('hidden', isPlan);
}

export function showApprovalUi(doc, approval, onDecide) {
  const bar = doc.getElementById(IDS.decisionBar);
  const briefEl = doc.getElementById(IDS.decisionBrief);
  const noteEl = doc.getElementById(IDS.decisionNote);
  if (!approval) {
    bar.classList.add('hidden');
    mountPlanCard(doc, null, onDecide);
    if (noteEl) {
      noteEl.value = '';
    }
    return;
  }
  if (bar.dataset.approvalId !== String(approval.id || '') && noteEl) {
    noteEl.value = '';
  }
  bar.dataset.approvalId = String(approval.id || '');
  doc.getElementById(IDS.decisionPrompt).textContent = approval.text;
  mountPlanCard(doc, approval, onDecide);
  renderApprovalBrief(briefEl, approval.brief);
  bar.classList.remove('hidden');
  announceStatus(doc, '需要人工拍板：' + approval.text);
}

function bindLoginForm(doc, onSuccess) {
  let pending = false;
  doc.getElementById('loginForm').onsubmit = async (e) => {
    e.preventDefault();
    if (pending) {
      return;
    }
    pending = true;
    const btn = doc.getElementById('loginBtn');
    const errEl = doc.getElementById('loginErr');
    const pwd = doc.getElementById('pwd');
    if (btn) {
      btn.disabled = true;
    }
    errEl.textContent = '';
    try {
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
        r.status === 429 ? '失败次数过多，请稍后再试' : '密码错误，请重试';
      pwd.focus();
    } catch {
      errEl.textContent = '网络错误，请稍后重试';
    } finally {
      pending = false;
      if (btn) {
        btn.disabled = false;
      }
    }
  };
}

function isPaletteShortcut(event) {
  return (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k';
}

function isApproveShortcut(event) {
  return (event.metaKey || event.ctrlKey) && event.key === 'Enter';
}

function bindDropZone(doc, appView, onDropFiles) {
  const overlay = doc.getElementById('dropOverlay');
  let depth = 0;
  const hasFiles = (e) => Boolean(e.dataTransfer?.types?.includes('Files'));
  doc.addEventListener('dragenter', (e) => {
    if (hasFiles(e) && !appView().classList.contains('hidden')) {
      depth += 1;
      overlay?.classList.remove('hidden');
    }
  });
  doc.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1);
    if (depth === 0) {
      overlay?.classList.add('hidden');
    }
  });
  doc.addEventListener('dragover', (e) => {
    if (hasFiles(e)) {
      e.preventDefault();
    }
  });
  doc.addEventListener('drop', (e) => {
    depth = 0;
    overlay?.classList.add('hidden');
    const files = e.dataTransfer?.files;
    if (!files?.length || appView().classList.contains('hidden')) {
      return;
    }
    e.preventDefault();
    onDropFiles(files);
  });
}

export function bindGlobalUi(doc, win, handlers) {
  bindLoginForm(doc, handlers.onLogin);
  const appView = () => doc.getElementById(IDS.appView);
  bindDropZone(doc, appView, handlers.onDropFiles);
  doc.addEventListener('keydown', (e) => {
    const appVisible = !appView().classList.contains('hidden');
    if (!appVisible) {
      return;
    }
    if (isPaletteShortcut(e)) {
      e.preventDefault();
      handlers.onTogglePalette();
    } else if (e.key === 'Escape') {
      handlers.onEscape();
    } else if (e.key === 'Tab' && e.shiftKey && !e.defaultPrevented) {
      e.preventDefault();
      handlers.onToggleMode?.();
    } else if (isApproveShortcut(e)) {
      const bar = doc.getElementById(IDS.decisionBar);
      if (bar && !bar.classList.contains('hidden')) {
        e.preventDefault();
        handlers.onDecide?.('approve');
      }
    }
  });
  win.addEventListener('hashchange', () => {
    const tk = threadFromHash();
    if (!appView().classList.contains('hidden')) {
      handlers.onHashThread(tk);
    }
  });
}
