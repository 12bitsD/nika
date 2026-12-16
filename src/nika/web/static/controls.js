import { describeSendUi } from './composer_state.js';
import {
  createDecisionState,
  describeDecisionQueue,
  shouldRouteDecisionShortcut,
  stepDecision,
} from './decision_state.js';
import { headingSlug } from './escape.js';
import { describeGlobalStop } from './task_stop_state.js';
import {
  DEFAULT_THREAD,
  IDS,
  STORAGE_KEYS,
  readSendMode,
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

export function bindInternalAnchors(root, doc, onBeforeScroll = null) {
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
    if (!target) {
      return;
    }
    onBeforeScroll?.();
    target.scrollIntoView?.({ behavior: 'smooth' });
  });
}

function setClassIfChanged(el, name, force) {
  if (el.classList.contains(name) !== force) {
    el.classList.toggle(name, force);
  }
}

export function setRunningUi(doc, running, label, ctx = {}) {
  const stop = doc.getElementById(IDS.stopBtn);
  setClassIfChanged(stop, 'hidden', !running);
  const tasks = Array.isArray(ctx.runningTasks)
    ? Object.fromEntries(
        ctx.runningTasks
          .filter((t) => t && t.taskId)
          .map((t) => [t.taskId, t]),
      )
    : null;
  const stopUi = tasks
    ? describeGlobalStop({ tasks, confirmOpen: false })
    : describeGlobalStop({
        tasks: running
          ? {
              __active: {
                taskId: '__active',
                specialist: String(ctx.targetSpecialist || 'main'),
                parentTaskId: '',
                status: 'running',
              },
            }
          : {},
        confirmOpen: false,
      });
  doc.__stopSummary = stopUi;
  if (stop) {
    const multi = stopUi.multi || (running && /\+\d+/.test(String(label || '')));
    const stopLabel = stopUi.multi
      ? stopUi.title
      : multi
        ? '停止当前会话全部运行任务'
        : '停止运行';
    if (stop.title !== stopLabel) {
      stop.title = stopLabel;
    }
    if (stop.getAttribute('aria-label') !== stopLabel) {
      stop.setAttribute('aria-label', stopLabel);
    }
    const stopTextEl = doc.getElementById('stopBtnLabel');
    if (stopTextEl) {
      const nextStopText = running && stopUi.multi ? stopUi.label : '';
      if (stopTextEl.textContent !== nextStopText) {
        stopTextEl.textContent = nextStopText;
      }
      setClassIfChanged(stopTextEl, 'hidden', !nextStopText);
    }
  }
  const send = doc.getElementById(IDS.sendBtn);
  setClassIfChanged(send, 'hidden', false);
  const modeToggle = doc.getElementById('sendModeToggle');
  const sendMode =
    ctx.sendMode || modeToggle?.dataset?.mode || readSendMode();
  const targetSpecialist =
    ctx.targetSpecialist ||
    doc.getElementById(IDS.specSel)?.value ||
    'main';
  const sendUi = describeSendUi({
    sendMode,
    isRunning: running,
    targetSpecialist,
    targetStatus: ctx.targetStatus || '',
  });
  if (send.title !== sendUi.sendTitle) {
    send.title = sendUi.sendTitle;
  }
  if (send.getAttribute('aria-label') !== sendUi.sendAriaLabel) {
    send.setAttribute('aria-label', sendUi.sendAriaLabel);
  }
  const state = doc.getElementById(IDS.runState);
  const next = running ? label || 'running' : '';
  if (state.textContent !== next) {
    state.textContent = next;
  }
  setClassIfChanged(state, 'running', running);
}

export function showStopConfirmUi(doc, summary) {
  const bar = doc.getElementById('stopConfirmBar');
  if (!bar) {
    return false;
  }
  if (!summary || !summary.multi) {
    bar.classList.add('hidden');
    return false;
  }
  const textEl = doc.getElementById('stopConfirmText');
  if (textEl) {
    textEl.textContent = summary.confirmText;
  }
  bar.classList.remove('hidden');
  doc.getElementById('stopConfirmOk')?.focus?.();
  return true;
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
  briefEl.textContent = parts.join('\n');
  briefEl.classList.toggle('hidden', parts.length === 0);
}

function syncPlanDecisionChrome(doc, approval, highRisk) {
  const isPlan = approval.brief?.kind === 'plan';
  const approveBtn = doc.getElementById('approveBtn');
  if (approveBtn) {
    approveBtn.innerHTML = '';
    const text = doc.createElement('span');
    text.textContent = isPlan ? '批准并开始执行 ' : '批准继续 ';
    const kbd = doc.createElement('kbd');
    kbd.textContent = '⌘↵';
    approveBtn.append(text, kbd);
  }
  const reviseBtn = doc.getElementById('reviseBtn');
  if (reviseBtn) {
    reviseBtn.classList.toggle('hidden', !isPlan);
  }
  const noteEl = doc.getElementById(IDS.decisionNote);
  if (noteEl) {
    noteEl.placeholder = highRisk
      ? '高风险操作：请确认影响，可填写拍板意见（可选）'
      : isPlan
        ? '填写修改意见后点击「补充修改意见」'
        : '可选：补充要求或拒绝原因';
  }
  const briefEl = doc.getElementById(IDS.decisionBrief);
  if (briefEl) {
    briefEl.classList.toggle('plan-brief', isPlan);
  }
}

export function showApprovalUi(doc, approval) {
  const bar = doc.getElementById(IDS.decisionBar);
  if (!bar) {
    return;
  }
  const briefEl = doc.getElementById(IDS.decisionBrief);
  const noteEl = doc.getElementById(IDS.decisionNote);
  let state = approval?.queue || null;
  if (!state && approval && approval.id) {
    state = stepDecision(createDecisionState(), {
      type: 'raise',
      id: approval.id,
      taskId: approval.taskId || approval.task_id,
      specialist: approval.specialist,
      text: approval.text,
      brief: approval.brief,
    });
  }
  const view = state ? describeDecisionQueue(state) : null;
  if (!view || !view.visible || !view.current) {
    bar.classList.add('hidden');
    bar.dataset.approvalId = '';
    if (noteEl) {
      noteEl.value = '';
    }
    return;
  }
  const cur = view.current;
  const prevId = bar.dataset.approvalId || '';
  const notes = approval?.notes || null;
  if (prevId !== cur.id && noteEl) {
    if (notes && prevId) {
      notes[prevId] = noteEl.value || '';
    }
    noteEl.value = notes?.[cur.id] || '';
  }
  bar.dataset.approvalId = cur.id;
  bar.dataset.specialist = cur.specialist;
  bar.classList.toggle('is-high-risk', cur.risk === 'high');
  const posEl = doc.getElementById('decisionPos');
  if (posEl) {
    posEl.textContent = view.positionText;
    posEl.classList.toggle('hidden', !view.positionText);
  }
  const agentEl = doc.getElementById('decisionAgent');
  if (agentEl) {
    agentEl.textContent = view.badgeText ? view.badgeText + ' ' : '';
  }
  for (const id of ['decisionPrevBtn', 'decisionNextBtn']) {
    const navBtn = doc.getElementById(id);
    if (navBtn) {
      navBtn.classList.toggle('hidden', !view.canCycle);
    }
  }
  doc.getElementById(IDS.decisionPrompt).textContent = cur.text;
  renderApprovalBrief(briefEl, cur.brief);
  syncPlanDecisionChrome(doc, cur, cur.risk === 'high');
  bar.classList.remove('hidden');
  if (prevId !== cur.id && view.focusNoteByDefault && noteEl) {
    noteEl.focus?.();
  }
  if (prevId !== cur.id) {
    announceStatus(
      doc,
      `${view.positionText} ${view.badgeText} 需要人工拍板：${cur.text}`,
    );
  }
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

function isFilePaletteShortcut(event) {
  return (
    (event.metaKey || event.ctrlKey) &&
    !event.altKey &&
    !event.shiftKey &&
    String(event.key || '').toLowerCase() === 'p'
  );
}

function isPaletteShortcut(event) {
  return (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k';
}

export function isFindShortcut(event) {
  return (
    (event.metaKey || event.ctrlKey) &&
    !event.altKey &&
    event.key.toLowerCase() === 'f'
  );
}

function bindDropZone(doc, appView, onDropFiles, win) {
  const overlay = doc.getElementById('dropOverlay');
  let depth = 0;
  const reset = () => {
    depth = 0;
    overlay?.classList.add('hidden');
  };
  const hasFiles = (e) => Boolean(e.dataTransfer?.types?.includes('Files'));
  doc.addEventListener('dragenter', (e) => {
    if (hasFiles(e) && !appView().classList.contains('hidden')) {
      depth += 1;
      overlay?.classList.remove('hidden');
    }
  });
  doc.addEventListener('dragleave', (e) => {
    if (!e.relatedTarget) {
      reset();
      return;
    }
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
  win?.addEventListener?.('blur', reset);
  doc.addEventListener('drop', (e) => {
    reset();
    const files = e.dataTransfer?.files;
    if (!files?.length || appView().classList.contains('hidden')) {
      return;
    }
    e.preventDefault();
    onDropFiles(files);
  });
  return reset;
}

export function bindGlobalUi(doc, win, handlers) {
  bindLoginForm(doc, handlers.onLogin);
  const appView = () => doc.getElementById(IDS.appView);
  const resetDropOverlay = bindDropZone(doc, appView, handlers.onDropFiles, win);
  doc.addEventListener('keydown', (e) => {
    const appVisible = !appView().classList.contains('hidden');
    if (!appVisible || isImeComposing(e)) {
      return;
    }
    if (isFindShortcut(e) && handlers.onOpenFind?.()) {
      e.preventDefault();
      return;
    }
    if (isFilePaletteShortcut(e)) {
      if (handlers.canOpenFiles && !handlers.canOpenFiles()) {
        return;
      }
      e.preventDefault();
      handlers.onOpenFiles?.();
    } else if (isPaletteShortcut(e)) {
      e.preventDefault();
      handlers.onTogglePalette();
    } else if (e.key === 'Escape') {
      resetDropOverlay?.();
      handlers.onEscape();
    } else if (
      !e.defaultPrevented &&
      shouldRouteDecisionShortcut(e, doc.getElementById(IDS.decisionBar), doc)
    ) {
      e.preventDefault();
      handlers.onDecide?.('approve');
    }
  });
  win.addEventListener('hashchange', () => {
    const tk = threadFromHash();
    if (!appView().classList.contains('hidden')) {
      handlers.onHashThread(tk);
    }
  });
}

const _copyTimers = new WeakMap();

function _fallbackCopy(doc, text) {
  if (typeof doc?.execCommand !== 'function' || !doc?.body) {
    return false;
  }
  const prevFocus = doc.activeElement;
  const area = doc.createElement('textarea');
  area.value = String(text ?? '');
  area.setAttribute('readonly', '');
  if (area.style) {
    area.style.position = 'fixed';
    area.style.opacity = '0';
  }
  doc.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = Boolean(doc.execCommand('copy'));
  } catch {
    ok = false;
  }
  area.remove();
  prevFocus?.focus?.();
  return ok;
}

export async function copyText(doc, text, btn = null) {
  const value = String(text ?? '');
  const clip = globalThis.navigator?.clipboard;
  let ok = false;
  if (clip && typeof clip.writeText === 'function') {
    try {
      await clip.writeText(value);
      ok = true;
    } catch {
      ok = false;
    }
  }
  if (!ok) {
    ok = _fallbackCopy(doc, value);
  }
  if (btn) {
    const prev = btn.dataset.copyLabel ?? btn.textContent;
    btn.dataset.copyLabel = prev;
    btn.textContent = ok ? '已复制' : '复制失败';
    btn.classList.toggle('copied', ok);
    clearTimeout(_copyTimers.get(btn));
    _copyTimers.set(
      btn,
      setTimeout(() => {
        btn.textContent = prev;
        btn.classList.remove('copied');
      }, 1200),
    );
  }
  if (!ok) {
    announceStatus(doc, '复制失败，请手动选择文本复制');
  }
  return ok;
}
