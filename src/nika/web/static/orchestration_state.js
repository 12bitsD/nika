// Pure orchestration overview, perspective filter, agent tab labels,
// notification tiering, and mobile specialist picker FSM.
// Zero DOM / network dependencies; shared by UI controllers and BFS proofs.

const SETTLED_STATUSES = new Set([
  'done',
  'failed',
  'stopped',
  'interrupted',
  'handoff',
]);

function statusBucket(status, opts = {}) {
  const s = String(status || '').trim();
  if (s === 'running') return 'running';
  if (s === 'queued') return 'queued';
  if (s === 'need_decision' || s === 'waiting') return 'waiting';
  if (s === 'blocked') return 'blocked';
  if (!opts.failedAsDone && s === 'failed') return 'failed';
  if (!opts.failedAsDone && (s === 'stopped' || s === 'interrupted')) return 'stopped';
  if (SETTLED_STATUSES.has(s)) return 'done';
  return 'queued';
}

const AGENT_STATUS_PRIORITY = Object.freeze({
  idle: 0,
  interrupted: 1,
  done: 2,
  busy: 3,
  failed: 4,
  blocked: 5,
  queued: 6,
  running: 7,
  need_decision: 8,
  waiting: 8,
});

// Aggregate multiple task statuses of one specialist by urgency so a late
// terminal `done` never masks an unresolved `need_decision` / `running` task.
export function pickAgentTabStatus(current, incoming, opts = {}) {
  const norm = (s) => (s === 'need_decision' ? 'waiting' : String(s || 'idle'));
  const cur = norm(current);
  const nxt = norm(incoming);
  if (opts.lastStatusWins) return nxt;
  const curRank = AGENT_STATUS_PRIORITY[cur] ?? 0;
  const nxtRank = AGENT_STATUS_PRIORITY[nxt] ?? 0;
  return nxtRank > curRank ? nxt : cur;
}

export function boardVisibleForAgent(task, agent, opts = {}) {
  if (!agent || agent === 'main') {
    return true;
  }
  const sender = task.sender_specialist || task.senderSpecialist || 'main';
  if (opts.senderOnlyBoardFilter) {
    return sender === agent;
  }
  return task.specialist === agent || sender === agent;
}

// Single O(N) pass over board tasks; returns counts + perspective-visible list.
export function summarizeBoardTasks(tasks, activeAgent = 'main', opts = {}) {
  const counts = {
    failed: 0,
    waiting: 0,
    blocked: 0,
    running: 0,
    queued: 0,
    done: 0,
    stopped: 0,
  };
  const visibleTasks = [];
  for (const task of tasks || []) {
    if (!task || !boardVisibleForAgent(task, activeAgent, opts)) {
      continue;
    }
    visibleTasks.push(task);
    counts[statusBucket(task.status, opts)] += 1;
  }
  const parts = [];
  if (counts.failed) parts.push(`✗ ${counts.failed} 失败`);
  if (counts.waiting) parts.push(`? ${counts.waiting} 待拍板`);
  if (counts.blocked) parts.push(`■ ${counts.blocked} 受阻`);
  if (counts.running) parts.push(`▶ ${counts.running} 执行中`);
  if (counts.queued) parts.push(`◷ ${counts.queued} 排队`);
  if (counts.done) parts.push(`✓ ${counts.done} 完成`);
  if (counts.stopped) parts.push(`⊘ ${counts.stopped} 已停止`);
  return {
    counts,
    visibleTasks,
    summaryText: parts.join(' · '),
  };
}

const AGENT_TAB_WORDS = Object.freeze({
  running: { mark: '●', word: '运行中', cls: 'running', desc: '正在本卡执行' },
  waiting: { mark: '?', word: '待拍板', cls: 'waiting', desc: '等待拍板' },
  need_decision: { mark: '?', word: '待拍板', cls: 'waiting', desc: '等待拍板' },
  blocked: { mark: '■', word: '受阻', cls: 'blocked', desc: '执行受阻，等待处理' },
  failed: { mark: '✗', word: '报错', cls: 'failed', desc: '执行报错' },
  busy: { mark: '◐', word: '忙别卡', cls: 'busy', desc: '本卡可并行 · 其他卡执行中' },
  done: { mark: '✓', word: '已完成', cls: 'done', desc: '本轮已完成' },
  interrupted: { mark: '⊘', word: '已中断', cls: 'done', desc: '执行已中断' },
});

export function describeAgentTab(info = {}, opts = {}) {
  const spec = String(info.specialist || 'main');
  const status = String(info.status || 'idle');
  const localQ = Number(info.localQueuedCount) || 0;
  const pos = Number(info.queuePosition) || 0;
  const preview = String(info.runningPreview || '').replace(/\s+/g, ' ').trim();
  const ahead = Number(info.aheadCount) || 0;

  let entry = AGENT_TAB_WORDS[status] || null;
  let word = entry ? entry.word : '';
  let mark = entry ? entry.mark : '';
  let cls = entry ? entry.cls : (status === 'queued' ? 'queued' : 'idle');
  let desc = entry ? entry.desc : '';
  if (status === 'busy' && preview) {
    desc += ` · ${preview}`;
  }

  if (status === 'queued' || (!entry && localQ > 0)) {
    const rank = pos || localQ;
    mark = '◌';
    cls = 'queued';
    word = rank > 0 ? `排队 #${rank}` : '排队中';
    desc =
      ahead > 0
        ? `本卡排队 #${rank}（前面还有 ${ahead} 单）`
        : rank > 0
          ? `本卡排队第 ${rank} 位`
          : '本卡排队下一单执行';
    if (preview) desc += `（前面正在执行：${preview}）`;
  } else if (entry && localQ > 0) {
    const rank = pos || localQ;
    word += ` · 排队 #${rank}`;
    desc +=
      ahead > 0
        ? ` · 本卡排队 #${rank}（前面还有 ${ahead} 单）`
        : ' · 本卡排队下一单执行';
  }

  if (opts.symbolOnlyTabs) {
    const bare = status === 'waiting' || status === 'need_decision' ? '!' : mark;
    return {
      specialist: spec,
      shortLabel: bare ? `${spec} ${bare}` : spec,
      fullLabel: `${spec}：${status}`,
      mark: bare,
      cls,
    };
  }
  const clippedSpec = spec.length > 10 ? spec.slice(0, 9) + '…' : spec;
  const shortLabel = word ? `${clippedSpec} · ${word}` : spec;
  const fullLabel = desc ? `${spec}：${desc}` : `${spec}：空闲`;
  return { specialist: spec, shortLabel, fullLabel, mark, cls };
}

export function createOrchestrationState({
  threadKey = 'web:hci',
  threadTitle = 'HCI 优化',
} = {}) {
  return {
    threadKey,
    threadTitle,
    tasks: {},
    activeAgent: 'main',
    background: false,
    notifications: {},
    lastIntents: [],
  };
}

export function stepOrchestration(state, event, opts = {}) {
  if (!event || typeof event !== 'object') {
    return state;
  }
  switch (event.type) {
    case 'task_status': {
      const taskId = String(event.taskId || event.task_id || '');
      if (!taskId) return state;
      const prevTask = state.tasks[taskId];
      const status = String(event.status || 'queued');
      const specialist = String(event.specialist || prevTask?.specialist || 'main');
      const senderSpecialist = String(
        event.senderSpecialist || prevTask?.senderSpecialist || 'main',
      );
      const tasks = {
        ...state.tasks,
        [taskId]: { taskId, specialist, senderSpecialist, status },
      };
      const notifications = { ...state.notifications };
      const intents = [];
      const changed = prevTask?.status !== status;
      if (state.background && changed) {
        const tk = state.threadKey;
        const card = state.threadTitle ? `[${state.threadTitle}] ` : '';
        if (status === 'blocked' && !opts.silentBlocked) {
          const tag = `blocked:${tk}:${taskId}`;
          const intent = {
            kind: 'blocked',
            level: 'urgent',
            threadKey: tk,
            taskId,
            tag,
            title: `${card}${specialist} 受阻`,
            body: `${specialist} 执行受阻，点击查看原因`,
            specialists: [specialist],
          };
          notifications[tag] = { ...intent, specs: [specialist] };
          intents.push(intent);
        } else if (status === 'failed' && !opts.silentFailed) {
          const tag = `failed:${tk}:${taskId}`;
          const intent = {
            kind: 'failed',
            level: 'urgent',
            threadKey: tk,
            taskId,
            tag,
            title: `${card}${specialist} 执行失败`,
            body: `${specialist} 任务执行失败，点击查看原因`,
            specialists: [specialist],
          };
          notifications[tag] = { ...intent, specs: [specialist] };
          intents.push(intent);
        } else if (status === 'need_decision') {
          const tag = opts.cardScopedDecisionTag
            ? `decision:${tk}`
            : `decision:${tk}:${taskId}`;
          const intent = {
            kind: 'need_decision',
            level: 'urgent',
            threadKey: tk,
            taskId,
            tag,
            title: `${card}${specialist} 等待拍板`,
            body: '点击查看并拍板后继续',
            specialists: [specialist],
          };
          notifications[tag] = { ...intent, specs: [specialist] };
          intents.push(intent);
        } else if (status === 'done') {
          const tag = opts.unaggregatedDone ? `done:${tk}:${taskId}` : `done:${tk}`;
          const prev = notifications[tag];
          const specs = [...new Set([...(prev?.specs || []), specialist])];
          const intent = {
            kind: 'done',
            level: 'passive',
            threadKey: tk,
            taskId,
            tag,
            title: `${card}分身进展汇总`,
            body: `${specs.join('、')} 已交付`,
            specialists: specs,
          };
          notifications[tag] = { ...intent, specs };
          intents.push(intent);
        }
      }
      return { ...state, tasks, notifications, lastIntents: intents };
    }
    case 'switch_tab':
      return {
        ...state,
        activeAgent: String(event.agent || 'main'),
        lastIntents: [],
      };
    case 'set_background':
      return { ...state, background: Boolean(event.value), lastIntents: [] };
    default:
      return state;
  }
}

export function createTouchPickerState() {
  return {
    activeAgents: ['main'],
    focus: 'main',
    sheetOpen: false,
    mobilePage: 'chat',
    reachedViaPicker: false,
  };
}

export function stepTouchPicker(state, event, opts = {}) {
  if (!event || typeof event !== 'object') {
    return state;
  }
  switch (event.type) {
    case 'tap_more_agents':
      if (opts.hideMoreButton) return state;
      return { ...state, sheetOpen: true };
    case 'pick_agent': {
      if (!state.sheetOpen) return state;
      const spec = String(event.specialist || '').trim();
      if (!spec) return state;
      return {
        ...state,
        focus: spec,
        activeAgents: state.activeAgents.includes(spec)
          ? state.activeAgents
          : [...state.activeAgents, spec],
        sheetOpen: false,
        mobilePage: 'chat',
        reachedViaPicker: true,
      };
    }
    case 'close_sheet':
      return state.sheetOpen ? { ...state, sheetOpen: false } : state;
    default:
      return state;
  }
}
