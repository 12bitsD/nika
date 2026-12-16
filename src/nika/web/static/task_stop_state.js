// Pure task-stop scope & confirmation FSM (N2).
// Distinguishes single-task subtree cancellation from card-wide stop.

const STOPPABLE = new Set(['running', 'queued']);

export function canStopTask(status) {
  return STOPPABLE.has(String(status || '').trim());
}

export function createTaskStopState() {
  return {
    tasks: {},
    confirmOpen: false,
    lastIntent: null,
    revision: 0,
  };
}

export function collectSubtreeIds(tasks, rootId) {
  const root = String(rootId || '').trim();
  if (!root) return [];
  const children = new Map();
  for (const t of Object.values(tasks || {})) {
    const pid = String(t?.parentTaskId || '').trim();
    if (!pid) continue;
    let list = children.get(pid);
    if (!list) {
      list = [];
      children.set(pid, list);
    }
    list.push(t.taskId);
  }
  const out = [];
  const seen = new Set([root]);
  const queue = [root];
  for (let i = 0; i < queue.length; i++) {
    const kids = children.get(queue[i]);
    if (!kids) continue;
    for (const child of kids) {
      if (seen.has(child)) continue;
      seen.add(child);
      queue.push(child);
      out.push(child);
    }
  }
  return out;
}

function stoppableTasks(state, opts = {}) {
  return Object.values(state.tasks || {}).filter((t) =>
    opts.runningOnlyScope ? t.status === 'running' : canStopTask(t.status),
  );
}

export function describeGlobalStop(state, opts = {}) {
  const targets = stoppableTasks(state, opts);
  const count = targets.length;
  const runningCount = targets.filter((t) => t.status === 'running').length;
  const queuedCount = count - runningCount;
  const multi = count > 1;
  const names = [...new Set(targets.map((t) => t.specialist || 'main'))].slice(0, 4).join('、');
  const breakdown =
    runningCount > 0 && queuedCount > 0
      ? `${runningCount} 运行 + ${queuedCount} 排队`
      : runningCount > 0
        ? `${runningCount} 运行`
        : `${queuedCount} 排队`;
  const confirmText = multi
    ? `将停止本卡 ${count} 个任务（${breakdown}：${names}）。已写入的文件改动不丢失。`
    : '';
  return {
    visible: count > 0,
    count,
    runningCount,
    queuedCount,
    multi,
    label: multi ? `停止全部 (${count})` : '停止',
    title: multi ? `停止本卡全部 ${count} 个运行/排队任务` : '停止当前运行任务',
    confirmOpen: Boolean(state?.confirmOpen),
    requiresConfirm: multi,
    needsConfirm: multi,
    confirmText,
    targetIds: targets.map((t) => t.taskId),
  };
}

export function stepTaskStop(state, ev, opts = {}) {
  const type = ev?.type || '';
  const revision = (state.revision || 0) + 1;
  if (type === 'sync') {
    const id = String(ev.taskId || '').trim();
    if (!id) return state;
    const prev = state.tasks[id];
    const nextStatus = String(ev.status || 'running');
    if (prev?.status === 'done' && nextStatus !== 'done' && !ev.restart && !opts.overwriteDone) {
      return state;
    }
    if (prev?.status === 'stopping' && STOPPABLE.has(nextStatus)) {
      return state;
    }
    const next = {
      taskId: id,
      specialist: String(ev.specialist || prev?.specialist || 'main'),
      parentTaskId: String(ev.parentTaskId ?? prev?.parentTaskId ?? ''),
      status: nextStatus,
    };
    if (prev && prev.status === next.status && prev.specialist === next.specialist && prev.parentTaskId === next.parentTaskId) {
      return state;
    }
    return {
      ...state,
      tasks: { ...state.tasks, [id]: next },
      lastIntent: null,
      revision,
    };
  }
  if (type === 'clear') {
    return createTaskStopState();
  }
  if (type === 'stop_task') {
    const target = String(ev.taskId || '').trim();
    if (!opts.stopTaskIsGlobal && !canStopTask(state.tasks[target]?.status)) {
      return state;
    }
    const ids = opts.stopTaskIsGlobal
      ? new Set(Object.keys(state.tasks))
      : new Set([target, ...collectSubtreeIds(state.tasks, target)]);
    const tasks = { ...state.tasks };
    for (const id of ids) {
      const cur = tasks[id];
      if (!cur || !canStopTask(cur.status)) continue;
      tasks[id] = { ...cur, status: 'stopping' };
    }
    return {
      ...state,
      tasks,
      lastIntent: { action: 'stop_task', target, task_id: target, subtree: [...ids] },
      revision,
    };
  }
  if (type === 'click_global_stop') {
    const desc = describeGlobalStop(state, opts);
    if (!desc.count) return { ...state, confirmOpen: false };
    if (desc.multi && !state.confirmOpen && !opts.skipConfirm) {
      return { ...state, confirmOpen: true, revision };
    }
    return stepTaskStop(state, { type: 'confirm_global_stop' }, opts);
  }
  if (type === 'cancel_confirm') {
    return state.confirmOpen ? { ...state, confirmOpen: false, revision } : state;
  }
  if (type === 'confirm_global_stop') {
    const tasks = { ...state.tasks };
    let count = 0;
    for (const [id, cur] of Object.entries(tasks)) {
      if (canStopTask(cur.status)) {
        tasks[id] = { ...cur, status: 'stopping' };
        count++;
      }
    }
    return {
      ...state,
      tasks,
      confirmOpen: false,
      lastIntent: { action: 'stop', count },
      revision,
    };
  }
  return state;
}

export function buildStopTaskControlBody(taskId) {
  const id = String(taskId || '').trim();
  return id ? { action: 'stop_task', target: id, task_id: id } : null;
}
