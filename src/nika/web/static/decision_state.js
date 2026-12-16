// Pure cross-specialist pending-decision queue FSM + keyboard routing gates.
// Shared by FeedView / controls / ThreadActions and formal BFS proofs.
// Zero DOM / network dependencies.

const HIGH_RISK_SCOPES = new Set([
  'dangerous_bash',
  'git_host_push',
  'lark_high_risk',
  'wiki_curate',
  'host_exec',
]);

export function createDecisionState() {
  return {
    items: [],
    activeId: '',
    activeTab: 'main',
    focusZone: 'composer',
    resolved: [],
  };
}

function classifyApprovalRisk(approval) {
  const scope = String(approval?.brief?.scope || '').toLowerCase();
  if (HIGH_RISK_SCOPES.has(scope)) {
    return 'high';
  }
  const text = String(approval?.text || '');
  if (/\b(rm\s+-rf|git\s+push|drop\s+table|truncate)\b/i.test(text)) {
    return 'high';
  }
  return 'normal';
}

function normalizeApproval(ev) {
  const id = String(ev.id || '').trim();
  if (!id) {
    return null;
  }
  const taskId = String(ev.taskId || ev.task_id || id);
  const specialist = String(ev.specialist || 'main').trim() || 'main';
  return {
    id,
    taskId,
    specialist,
    text: String(ev.text || '').trim(),
    brief: ev.brief || null,
    risk: classifyApprovalRisk(ev),
    seq: Number(ev.seq) || 0,
  };
}

function upsertItem(items, nextItem, singleton) {
  const byId = items.findIndex((it) => it.id === nextItem.id);
  if (byId >= 0) {
    const copy = items.slice();
    copy[byId] = { ...copy[byId], ...nextItem };
    return copy;
  }
  const byTask = items.findIndex(
    (it) => it.taskId && it.taskId === nextItem.taskId,
  );
  if (byTask >= 0) {
    const copy = items.slice();
    copy[byTask] = nextItem;
    return copy;
  }
  if (singleton) {
    return [nextItem];
  }
  return [...items, nextItem];
}

function removeAt(items, id) {
  const idx = items.findIndex((it) => it.id === id);
  if (idx < 0) {
    return { items, removed: null, nextActiveId: '' };
  }
  const removed = items[idx];
  const rest = items.filter((_, i) => i !== idx);
  const next = rest[Math.min(idx, rest.length - 1)] || null;
  return { items: rest, removed, nextActiveId: next ? next.id : '' };
}

export function describeDecisionQueue(state, opts = {}) {
  const items = state.items;
  const visible = opts.tabScoped
    ? items.some((it) => it.specialist === state.activeTab)
    : items.length > 0;
  let idx = items.findIndex((it) => it.id === state.activeId);
  if (idx < 0) {
    idx = 0;
  }
  const current = items[idx] || null;
  return {
    visible,
    total: items.length,
    index: current ? idx + 1 : 0,
    positionText: current ? `待拍板 ${idx + 1}/${items.length}` : '',
    current,
    badgeText: current ? `[${current.specialist}]` : '',
    summaryText: current ? current.text : '',
    canCycle: items.length > 1,
    isPlan: current?.brief?.kind === 'plan',
    focusNoteByDefault: Boolean(current && current.risk === 'high'),
  };
}

function applyDecision(state, targetId, decision, opts) {
  const id = targetId || state.activeId;
  if (!id || !state.items.some((it) => it.id === id)) {
    return state;
  }
  const wasActive = id === state.activeId;
  const { items, removed, nextActiveId } = removeAt(state.items, id);
  return {
    ...state,
    items,
    activeId: wasActive ? nextActiveId : state.activeId,
    resolved: [
      ...state.resolved,
      { id: removed.id, taskId: removed.taskId, decision },
    ],
  };
}

export function stepDecision(state, event, opts = {}) {
  if (!event || typeof event !== 'object') {
    return state;
  }
  switch (event.type) {
    case 'raise': {
      const item = normalizeApproval(event);
      if (!item) {
        return state;
      }
      const items = upsertItem(state.items, item, Boolean(opts.singleton));
      const activeId =
        !state.activeId || !items.some((it) => it.id === state.activeId)
          ? items[0].id
          : state.activeId;
      return { ...state, items, activeId };
    }
    case 'decide':
      return applyDecision(
        state,
        String(event.id || ''),
        String(event.decision || 'approve'),
        opts,
      );
    case 'shortcut': {
      if (
        event.key !== 'Enter' ||
        !(event.metaKey || event.ctrlKey) ||
        event.altKey
      ) {
        return state;
      }
      const zone = event.zone || state.focusZone;
      if (!opts.globalShortcut && zone !== 'decision') {
        return state;
      }
      return applyDecision(state, state.activeId, 'approve', opts);
    }
    case 'switch_tab':
      return { ...state, activeTab: String(event.specialist || 'main') };
    case 'focus':
      return { ...state, focusZone: String(event.zone || 'other') };
    case 'cycle': {
      if (state.items.length <= 1) {
        return state;
      }
      const delta = Number(event.delta) < 0 ? -1 : 1;
      const idx = Math.max(
        0,
        state.items.findIndex((it) => it.id === state.activeId),
      );
      const nextIdx =
        (idx + delta + state.items.length) % state.items.length;
      return { ...state, activeId: state.items[nextIdx].id };
    }
    case 'select': {
      const id = String(event.id || '');
      return state.items.some((it) => it.id === id)
        ? { ...state, activeId: id }
        : state;
    }
    case 'clear_task': {
      const taskId = String(event.taskId || '');
      if (!taskId) {
        return state;
      }
      const hit = state.items.find((it) => it.taskId === taskId);
      if (!hit) {
        return state;
      }
      if (hit.id !== state.activeId) {
        return {
          ...state,
          items: state.items.filter((it) => it.taskId !== taskId),
        };
      }
      const { items, nextActiveId } = removeAt(state.items, hit.id);
      return { ...state, items, activeId: nextActiveId };
    }
    default:
      return state;
  }
}

function isDecisionShortcut(ev) {
  return Boolean(
    ev &&
      ev.key === 'Enter' &&
      (ev.metaKey || ev.ctrlKey) &&
      !ev.altKey &&
      !ev.isComposing &&
      ev.keyCode !== 229,
  );
}

function isWithin(node, ancestor) {
  let cur = node;
  while (cur) {
    if (cur === ancestor) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

// Only allow Cmd/Ctrl+Enter to approve when keyboard focus is actually inside
// the decision bar (and never inside the chat composer or queue editor).
export function shouldRouteDecisionShortcut(ev, barEl, doc) {
  if (!isDecisionShortcut(ev) || !barEl) {
    return false;
  }
  if (barEl.classList?.contains('hidden')) {
    return false;
  }
  const target = ev.target || doc?.activeElement || null;
  if (!target || !isWithin(target, barEl)) {
    return false;
  }
  const tag = String(target.tagName || '').toUpperCase();
  if (target.id === 'msgInput' || target.id === 'queueEditInput') {
    return false;
  }
  return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'BUTTON' || tag === 'DIV';
}
