// Pure single-task vs global stop scope model.
// Shared by controls / dispatch cards / dispatch board and formal BFS proofs.

export function canStopTask(status) {
  return status === 'running' || status === 'queued';
}

export function createTaskStopState() {
  return {
    tasks: {},
    confirmOpen: false,
    lastIntent: null,
  };
}

function runningTasksOf(state) {
  return Object.values(state.tasks)
    .filter((t) => t.status === 'running')
    .sort((a, b) => a.taskId.localeCompare(b.taskId));
}

export function describeGlobalStop(state) {
  const running = runningTasksOf(state);
  const count = running.length;
  const multi = count > 1;
  const specs = [...new Set(running.map((t) => t.specialist).filter(Boolean))];
  return {
    visible: count > 0,
    count,
    multi,
    label: multi ? `停止全部 (${count})` : '停止',
    title: multi ? `停止本卡全部 ${count} 个运行中任务` : '停止当前运行任务',
    confirmOpen: state.confirmOpen,
    requiresConfirm: multi,
    confirmText: multi
      ? `将停止本卡 ${count} 个运行中任务（${specs.join('、') || '多个分身'}）。已写入的文件改动不丢失。`
      : '',
  };
}

function collectSubtreeIds(tasks, rootId) {
  const ids = new Set([rootId]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const t of Object.values(tasks)) {
      if (t.parentTaskId && ids.has(t.parentTaskId) && !ids.has(t.taskId)) {
        ids.add(t.taskId);
        grew = true;
      }
    }
  }
  return ids;
}

function markTasks(tasks, idSet, status) {
  const next = { ...tasks };
  for (const id of idSet) {
    const cur = next[id];
    if (cur && canStopTask(cur.status)) {
      next[id] = { ...cur, status };
    }
  }
  return next;
}

export function stepTaskStop(state, event, opts = {}) {
  if (!event || typeof event !== 'object') {
    return state;
  }
  switch (event.type) {
    case 'sync': {
      const taskId = String(event.taskId || event.task_id || '').trim();
      if (!taskId) {
        return state;
      }
      const prev = state.tasks[taskId];
      const status = String(event.status || '').trim();
      if (status === 'stopped' || status === 'failed') {
        if (prev?.status === 'stopping' || status === 'stopped') {
          return {
            ...state,
            tasks: { ...state.tasks, [taskId]: { ...prev, taskId, status: 'stopped' } },
          };
        }
      }
      return {
        ...state,
        tasks: {
          ...state.tasks,
          [taskId]: {
            taskId,
            specialist: String(
              event.specialist || prev?.specialist || 'main',
            ),
            parentTaskId: String(
              event.parentTaskId ?? prev?.parentTaskId ?? '',
            ),
            status: status || prev?.status || 'running',
          },
        },
      };
    }
    case 'stop_task': {
      const taskId = String(event.taskId || '').trim();
      if (!canStopTask(state.tasks[taskId]?.status)) {
        return state;
      }
      const ids = opts.stopTaskIsGlobal
        ? new Set(Object.keys(state.tasks))
        : collectSubtreeIds(state.tasks, taskId);
      return {
        ...state,
        tasks: markTasks(state.tasks, ids, 'stopping'),
        lastIntent: { action: 'stop_task', target: taskId, task_id: taskId },
      };
    }
    case 'click_global_stop': {
      const desc = describeGlobalStop(state);
      if (!desc.visible) {
        return { ...state, confirmOpen: false };
      }
      if (desc.multi && !state.confirmOpen && !opts.skipConfirm) {
        return { ...state, confirmOpen: true };
      }
      const openIds = new Set(
        Object.values(state.tasks)
          .filter((t) => canStopTask(t.status))
          .map((t) => t.taskId),
      );
      return {
        ...state,
        tasks: markTasks(state.tasks, openIds, 'stopping'),
        confirmOpen: false,
        lastIntent: { action: 'stop', count: openIds.size },
      };
    }
    case 'cancel_confirm':
      return state.confirmOpen ? { ...state, confirmOpen: false } : state;
    default:
      return state;
  }
}

export function buildStopTaskControlBody(taskId) {
  const id = String(taskId || '').trim();
  return id ? { action: 'stop_task', target: id, task_id: id } : null;
}
