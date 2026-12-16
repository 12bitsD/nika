// Pure cross-specialist pending-decision queue FSM + keyboard routing gates.
// Shared by FeedView / controls / ThreadActions and formal BFS proofs.
// Zero DOM / network dependencies.

const MAX_PENDING_APPROVALS = 32;
const MAX_RESOLVED_APPROVALS = 128;

const APPROVE_ON_SHORTCUT_IDS = new Set([
  'approveBtn',
  'decisionPrevBtn',
  'decisionNextBtn',
  'decisionBar',
  'decisionPrompt',
]);
const NON_APPROVE_IDS = new Set(['decisionNote', 'rejectBtn', 'reviseBtn']);

export function createDecisionState() {
  return {
    items: [],
    activeId: '',
    activeTab: 'main',
    focusZone: 'composer',
    resolved: [],
    resolvedSeq: {},
    resolvedOrder: [],
    revision: 0,
  };
}

function rememberResolved(state, entry) {
  const resolved = [...state.resolved, entry].slice(-MAX_RESOLVED_APPROVALS);
  const resolvedSeq = { ...state.resolvedSeq };
  let resolvedOrder = [...state.resolvedOrder];
  if (!Object.prototype.hasOwnProperty.call(resolvedSeq, entry.id)) {
    resolvedOrder.push(entry.id);
  }
  resolvedSeq[entry.id] = Math.max(resolvedSeq[entry.id] || 0, entry.seq || 1);
  if (resolvedOrder.length > MAX_RESOLVED_APPROVALS) {
    const evicted = resolvedOrder.slice(0, resolvedOrder.length - MAX_RESOLVED_APPROVALS);
    resolvedOrder = resolvedOrder.slice(-MAX_RESOLVED_APPROVALS);
    for (const id of evicted) {
      delete resolvedSeq[id];
    }
  }
  return { resolved, resolvedSeq, resolvedOrder };
}

function forgetResolved(state, id) {
  if (!Object.prototype.hasOwnProperty.call(state.resolvedSeq, id)) {
    return state;
  }
  const resolvedSeq = { ...state.resolvedSeq };
  delete resolvedSeq[id];
  return {
    ...state,
    resolvedSeq,
    resolvedOrder: state.resolvedOrder.filter((k) => k !== id),
    resolved: state.resolved.filter((r) => r.id !== id),
  };
}

function normalizeItem(ev) {
  const id = String(ev.id || ev.taskId || 'default').trim() || 'default';
  const rawBrief = ev.brief && typeof ev.brief === 'object' ? ev.brief : null;
  const brief = rawBrief
    ? {
        scope: String(rawBrief.scope || '').trim(),
        command: String(rawBrief.command || '').trim(),
        paths: Array.isArray(rawBrief.paths) ? rawBrief.paths.slice(0, 8).map(String) : [],
        items: Array.isArray(rawBrief.items)
          ? rawBrief.items.slice(0, 8).map(String)
          : Array.isArray(rawBrief.paths)
            ? rawBrief.paths.slice(0, 8).map(String)
            : [],
        impact: String(rawBrief.impact || '').trim(),
        reversible: Boolean(rawBrief.reversible),
      }
    : null;
  return {
    id,
    taskId: String(ev.taskId || id).trim(),
    specialist: String(ev.specialist || 'main').trim() || 'main',
    text: String(ev.text || '需要拍板').trim() || '需要拍板',
    brief,
    raisedAt: String(ev.raisedAt || '').trim(),
    seq: Number(ev.seq) || 0,
    status: 'pending',
  };
}

function upsertItem(items, nextItem, opts = {}) {
  const idx = items.findIndex(
    (it) => it.id === nextItem.id || (opts.dedupByTask && it.taskId && it.taskId === nextItem.taskId),
  );
  if (idx >= 0) {
    const prev = items[idx];
    if (nextItem.seq > 0 && prev.seq > 0 && nextItem.seq < prev.seq) {
      return items;
    }
    const copy = items.slice();
    copy[idx] = { ...prev, ...nextItem, raisedAt: nextItem.raisedAt || prev.raisedAt };
    return copy;
  }
  if (items.length >= MAX_PENDING_APPROVALS) {
    return [...items.slice(1), nextItem];
  }
  return [...items, nextItem];
}

function activeDecisionItem(state) {
  return state.items.find((it) => it.id === state.activeId) || state.items[0] || null;
}

export function stepDecision(state, ev, opts = {}) {
  const type = ev?.type || '';
  const revision = (state.revision || 0) + 1;
  if (type === 'raise') {
    const item = normalizeItem(ev);
    if (opts.singleton) {
      return {
        ...state,
        items: [item],
        activeId: item.id,
        revision,
      };
    }
    const prevResolvedSeq = opts.ignoreReplay ? 0 : (state.resolvedSeq?.[item.id] || 0);
    if (prevResolvedSeq && item.seq <= prevResolvedSeq) {
      return state;
    }
    const base = prevResolvedSeq ? forgetResolved(state, item.id) : state;
    const items = upsertItem(base.items, item, opts);
    const focusRequested = Boolean(ev.focus);
    const activeId =
      focusRequested || !items.some((it) => it.id === base.activeId)
        ? (focusRequested ? item.id : items[0]?.id || '')
        : base.activeId;
    return { ...base, items, activeId, revision };
  }
  if (type === 'decide') {
    if (!state.items.length) return state;
    const targetId = ev.id || state.activeId || state.items[0].id;
    const idx = state.items.findIndex((it) => it.id === targetId);
    if (idx < 0) return state;
    const item = state.items[idx];
    const items = [...state.items.slice(0, idx), ...state.items.slice(idx + 1)];
    const nextActive = items[Math.min(idx, items.length - 1)]?.id || '';
    const remembered = rememberResolved(state, {
      id: item.id,
      taskId: item.taskId,
      decision: String(ev.decision || 'approve'),
      seq: item.seq,
    });
    return {
      ...state,
      ...remembered,
      items,
      activeId: nextActive,
      focusZone: items.length === 0 && state.focusZone === 'decision' ? 'composer' : state.focusZone,
      revision,
    };
  }
  if (type === 'clear_task') {
    const taskId = String(ev.taskId || '').trim();
    if (!taskId) return state;
    const removed = state.items.filter((it) => it.taskId === taskId || it.id === taskId);
    if (!removed.length) return state;
    const removedIds = new Set(removed.map((it) => it.id));
    const items = state.items.filter((it) => !removedIds.has(it.id));
    let cur = state;
    for (const it of removed) {
      cur = { ...cur, ...rememberResolved(cur, { id: it.id, taskId: it.taskId, decision: 'cleared', seq: it.seq }) };
    }
    const activeId = items.some((it) => it.id === cur.activeId) ? cur.activeId : (items[0]?.id || '');
    return {
      ...cur,
      items,
      activeId,
      focusZone: items.length === 0 && cur.focusZone === 'decision' ? 'composer' : cur.focusZone,
      revision,
    };
  }
  if (type === 'cycle') {
    if (state.items.length < 2) return state;
    const idx = Math.max(0, state.items.findIndex((it) => it.id === state.activeId));
    const delta = Number(ev.delta) >= 0 ? 1 : -1;
    const nextIdx = (idx + delta + state.items.length) % state.items.length;
    return { ...state, activeId: state.items[nextIdx].id, focusZone: 'decision', revision };
  }
  if (type === 'switch_tab') {
    return { ...state, activeTab: String(ev.specialist || 'main'), revision };
  }
  if (type === 'focus') {
    return { ...state, focusZone: String(ev.zone || 'composer'), revision };
  }
  if (type === 'shortcut') {
    if ((ev.repeat && !opts.allowRepeat) || (ev.allowApprove === false && !opts.allowNoteApprove)) {
      return state;
    }
    if (ev.key !== 'Enter' || (!ev.metaKey && !ev.ctrlKey)) return state;
    const zone =
      opts.globalShortcut || (opts.allowNoteApprove && ev.allowApprove === false)
        ? 'decision'
        : (ev.zone || state.focusZone);
    if (zone !== 'decision') return state;
    return stepDecision(state, { type: 'decide', decision: 'approve' }, opts);
  }
  return state;
}

function isHighRiskApproval(item) {
  const scope = String(item?.brief?.scope || '').toLowerCase();
  if (['dangerous_bash', 'file_write', 'bash', 'delete', 'drop', 'force_push'].some((k) => scope.includes(k))) {
    return true;
  }
  if (item?.brief && item.brief.reversible === false && scope) {
    return true;
  }
  const text = String(item?.text || '');
  return /rm\s+-rf|DROP\s|TRUNCATE\s|强推|删库|高危/i.test(text);
}

export function describeDecisionQueue(state, opts = {}) {
  const pending = opts.tabScoped
    ? state.items.filter((it) => it.specialist === state.activeTab)
    : state.items;
  const current = activeDecisionItem({ ...state, items: pending });
  const idx = current ? pending.findIndex((it) => it.id === current.id) : -1;
  const total = pending.length;
  const high = isHighRiskApproval(current);
  return {
    visible: total > 0,
    current,
    index: idx >= 0 ? idx + 1 : 0,
    total,
    positionText: total > 0 ? `待拍板 ${idx + 1}/${total}` : '',
    badgeText: current ? `[${current.specialist}]` : '',
    showNoteSuggestion: high,
    focusNoteByDefault: high,
    risk: high ? 'high' : 'normal',
    canCycle: total > 1,
  };
}

function isInside(node, root) {
  let cur = node;
  while (cur) {
    if (cur === root) return true;
    cur = cur.parentNode;
  }
  return false;
}

function isEditableElement(el) {
  if (!el) return false;
  const tag = String(el.tagName || '').toUpperCase();
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (tag === 'INPUT') {
    const type = String(el.type || 'text').toLowerCase();
    return !['button', 'submit', 'checkbox', 'radio'].includes(type);
  }
  return Boolean(el.isContentEditable);
}

function isDecisionShortcut(target) {
  if (!target) return false;
  if (NON_APPROVE_IDS.has(target.id)) return false;
  if (isEditableElement(target)) return false;
  return APPROVE_ON_SHORTCUT_IDS.has(target.id) || target.dataset?.role === 'decision-approve';
}

export function shouldRouteDecisionShortcut(ev, barEl, doc) {
  if (!ev || ev.repeat || ev.defaultPrevented) return false;
  if (ev.key !== 'Enter' || (!ev.metaKey && !ev.ctrlKey)) return false;
  if (barEl?.classList?.contains('hidden')) return false;
  const target = ev.target || doc?.activeElement;
  if (!target) return false;
  const inBar =
    Boolean(barEl && isInside(target, barEl)) ||
    APPROVE_ON_SHORTCUT_IDS.has(target.id) ||
    NON_APPROVE_IDS.has(target.id);
  if (!inBar) return false;
  if (isEditableElement(target) || NON_APPROVE_IDS.has(target.id)) return false;
  if (APPROVE_ON_SHORTCUT_IDS.has(target.id) || target.dataset?.role === 'decision-approve') {
    return true;
  }
  return Boolean(barEl && isInside(target, barEl));
}
