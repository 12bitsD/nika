import { describeSendUi } from './composer_state.js';
import { resolveThreadLocation } from './connection_state.js';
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

export function threadFromHash(knownThreads = null, lastThread = '') {
  const loc = resolveThreadLocation({
    hash: globalThis.location?.hash || '',
    search: globalThis.location?.search || '',
    lastThread: lastThread || readText(STORAGE_KEYS.lastThread, '') || DEFAULT_THREAD,
    knownThreads,
  });
  globalThis.__lastRouteNotice = loc.notice;
  globalThis.__lastRouteFound = loc.found;
  return loc.openThread;
}

function safeDecodeHash(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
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

function localizeRunLabel(label) {
  return String(label || '')
    .replace(/· running\b/g, '· 运行中')
    .replace(/· active\b/g, '· 处理中')
    .replace(/· queued\b/g, '· 排队中')
    .replace(/· waiting approval\b/g, '· 等待拍板');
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

const BUSY_TARGET_STATUSES = new Set(['running', 'queued', 'ttft', 'tool']);

export function resolveTargetSendContext(doc, ctx = {}, specialist = '') {
  const spec = String(
    specialist || ctx.targetSpecialist || doc?.getElementById?.(IDS.specSel)?.value || 'main',
  );
  const agentStatus = ctx.agentStatus || doc?.__sendUiCtx?.agentStatus || null;
  let targetStatus;
  let targetRunning;
  if (agentStatus && typeof agentStatus === 'object') {
    targetStatus = String(agentStatus[spec] || 'idle');
    targetRunning = BUSY_TARGET_STATUSES.has(targetStatus);
  } else if (ctx.targetStatus) {
    targetStatus = String(ctx.targetStatus);
    targetRunning = BUSY_TARGET_STATUSES.has(targetStatus);
  } else {
    const stopEl = doc?.getElementById?.(IDS.stopBtn);
    const running = Boolean(stopEl && !stopEl.classList.contains('hidden'));
    targetStatus = running ? 'running' : 'idle';
    targetRunning = running;
  }
  return { targetSpecialist: spec, targetStatus, isRunning: targetRunning, agentStatus };
}

function applySendAffordance(doc, ui) {
  const send = doc.getElementById(IDS.sendBtn);
  setClassIfChanged(send, 'hidden', false);
  if (send.title !== ui.sendTitle) {
    send.title = ui.sendTitle;
  }
  if (send.getAttribute('aria-label') !== ui.sendAriaLabel) {
    send.setAttribute('aria-label', ui.sendAriaLabel);
  }
  const modeToggle = doc.getElementById('sendModeToggle');
  if (modeToggle) {
    if (modeToggle.textContent !== ui.modeLabel) {
      modeToggle.textContent = ui.modeLabel;
    }
    if (modeToggle.title !== ui.modeTitle) {
      modeToggle.title = ui.modeTitle;
    }
    if (modeToggle.getAttribute('aria-pressed') !== ui.modeAriaPressed) {
      modeToggle.setAttribute('aria-pressed', ui.modeAriaPressed);
    }
    if (modeToggle.dataset) {
      modeToggle.dataset.mode = ui.sendMode;
    }
    modeToggle.classList.toggle('is-queue', ui.isQueue);
  }
  const hint = doc.getElementById('sendStatusHint');
  if (hint) {
    if (hint.textContent !== ui.statusHint) {
      hint.textContent = ui.statusHint;
    }
    setClassIfChanged(hint, 'hidden', !ui.statusHint);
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
  const modeToggle = doc.getElementById('sendModeToggle');
  const sendMode =
    ctx.sendMode || modeToggle?.dataset?.mode || readSendMode();
  const target = resolveTargetSendContext(doc, ctx);
  doc.__sendUiCtx = target;
  const sendUi = describeSendUi({
    sendMode,
    isRunning: target.isRunning,
    targetSpecialist: target.targetSpecialist,
    targetStatus: target.targetStatus,
  });
  applySendAffordance(doc, sendUi);
  const state = doc.getElementById(IDS.runState);
  const localized = running ? localizeRunLabel(label || '运行中') : '';
  const next = localized + (running ? String(ctx.runningSuffix || '') : '');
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

function resolveApprovalQueueState(doc, approval) {
  const prev = doc.__decisionState || createDecisionState();
  if (!approval) {
    doc.__decisionState = createDecisionState();
    return doc.__decisionState;
  }
  if (approval.queue && Array.isArray(approval.queue.items)) {
    doc.__decisionState = approval.queue;
    return approval.queue;
  }
  if (approval.state && Array.isArray(approval.state.items)) {
    doc.__decisionState = approval.state;
    return approval.state;
  }
  if (approval.cleared) {
    const next = approval.taskId
      ? stepDecision(prev, { type: 'clear_task', taskId: approval.taskId })
      : createDecisionState();
    doc.__decisionState = next;
    return next;
  }
  if (approval.id || approval.text) {
    const next = stepDecision(prev, {
      type: 'raise',
      id: approval.id,
      taskId: approval.taskId || approval.task_id || approval.id,
      specialist: approval.specialist || 'main',
      text: approval.text,
      brief: approval.brief,
      seq: approval.seq || 0,
      focus: true,
    });
    doc.__decisionState = next;
    return next;
  }
  return prev;
}

export function showApprovalUi(doc, approval) {
  const bar = doc.getElementById(IDS.decisionBar);
  if (!bar) {
    return;
  }
  const briefEl = doc.getElementById(IDS.decisionBrief);
  const noteEl = doc.getElementById(IDS.decisionNote);
  const notes = approval?.notes || doc.__decisionNotes || (doc.__decisionNotes = {});
  const state = resolveApprovalQueueState(doc, approval);
  for (const [id, delta] of [['decisionPrevBtn', -1], ['decisionNextBtn', 1]]) {
    const navBtn = doc.getElementById(id);
    if (navBtn && !navBtn.onclick) {
      navBtn.onclick = () => {
        const next = stepDecision(doc.__decisionState || state, { type: 'cycle', delta });
        showApprovalUi(doc, { state: next, notes });
      };
    }
  }
  const view = state ? describeDecisionQueue(state) : null;
  if (!view || !view.visible || !view.current) {
    if (!bar.classList.contains('hidden')) bar.classList.add('hidden');
    if (bar.dataset.approvalId) bar.dataset.approvalId = '';
    if (noteEl && noteEl.value) {
      noteEl.value = '';
    }
    return;
  }
  const cur = view.current;
  const prevId = bar.dataset.approvalId || '';
  if (prevId !== cur.id && noteEl) {
    if (prevId) {
      notes[prevId] = noteEl.value || '';
    }
    noteEl.value = notes[cur.id] || '';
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
    if (appView().classList.contains('hidden')) {
      return;
    }
    const known = handlers.getKnownThreads ? handlers.getKnownThreads() : null;
    const last = handlers.getLastThread ? handlers.getLastThread() : '';
    const tk = threadFromHash(known, last);
    handlers.onHashThread(tk, {
      notice: globalThis.__lastRouteNotice || '',
      found: globalThis.__lastRouteFound !== false,
    });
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
