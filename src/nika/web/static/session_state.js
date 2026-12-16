// Pure session UI gates: focus ownership, SSE watermark, terminal-state,
// turn-order, and resume-parent rules.
// Focus ownership: fresh entry ('enter') focuses 'main'; explicit user
// selection ('switch') owns focus changes; background 'sync' never writes focus.
// NOTE: output_events.seq is a GLOBAL SQLite lastrowid, NOT a per-thread +1 counter.
// Gaps like 40 -> 103 within one session are normal cross-thread interleaving;
// missed frames are replayed from SQLite via /events?after_seq=<lastSeq> on reconnect.

const RESUME_PARENT_TTL_MS = 15000;
const DECISION_PROMPT_RE = /^\[Decision from [\s\S]*\]$/;

export function shouldAcceptSseSeq(lastSeq, seq) {
  const n = Number(seq);
  const prev = Number(lastSeq) || 0;
  return Number.isFinite(n) && n > 0 && n > prev;
}

export function shouldApplyTaskSync({ terminal, state }) {
  if (!terminal) return true;
  return state === 'resumed' || state === 'decided';
}

export function shouldRepositionTurn(prevFirstSeq, nextFirstSeq) {
  return Number.isFinite(nextFirstSeq) && nextFirstSeq < prevFirstSeq;
}

export const DEFAULT_FOCUS = 'main';
export const HIDDEN_AGENTS = new Set(['wish']);

function sanitizeFocus(spec) {
  return spec && !HIDDEN_AGENTS.has(spec) ? spec : DEFAULT_FOCUS;
}

/**
 * Pure focus ownership FSM ({ threadKey, focus }).
 *
 * - 'enter' (fresh session entry) always focuses DEFAULT_FOCUS ('main').
 * - 'switch' (explicit user selection) focuses the chosen specialist.
 * - 'sync' (history load, agents refresh, epoch reload, reconnect) is the
 *   identity on focus for the bound thread; server-persisted focus_specialist
 *   is intentionally ignored so background updates never steal focus.
 *   An unbound bar binds on first sync; a mismatched threadKey is ignored.
 */
export function transitionAgentFocus(state, action) {
  const threadKey = state?.threadKey || '';
  const focus = sanitizeFocus(state?.focus);
  if (action.type === 'enter') {
    return { threadKey: action.threadKey || '', focus: DEFAULT_FOCUS };
  }
  if (action.type === 'switch') {
    return { threadKey, focus: sanitizeFocus(action.specialist) };
  }
  const target = action.threadKey || '';
  if (threadKey && target !== threadKey) {
    return { threadKey, focus };
  }
  return { threadKey: target, focus };
}

export function isSameOpenSession({
  targetKey,
  currentKey,
  openedKey,
  sessionKey,
  agentBarKey = targetKey,
}) {
  return Boolean(
    targetKey &&
      targetKey === currentKey &&
      openedKey === targetKey &&
      sessionKey === targetKey &&
      agentBarKey === targetKey,
  );
}

function isDecisionResumePrompt(prompt) {
  return typeof prompt === 'string' && DECISION_PROMPT_RE.test(prompt.trim());
}

function isStructuredDecisionEvent(originEventId) {
  return typeof originEventId === 'string' && originEventId.startsWith('decide:');
}

export function canAdoptResumeParent({
  awaiting,
  payloadKind = '',
  parentTaskId = '',
  originEventId = '',
  explicitMapped = false,
  decisionPrompt = false,
  specialist = '',
  now = Date.now(),
  ttlMs = RESUME_PARENT_TTL_MS,
}) {
  if (!awaiting) return false;
  if (payloadKind && payloadKind !== 'ingress') return false;
  const awaitingSpec = String(awaiting.specialist || awaiting.spec || '');
  if (specialist && awaitingSpec && specialist !== awaitingSpec) return false;
  const decidedAt = Number(awaiting.decidedAt);
  if (Number.isFinite(decidedAt) && decidedAt > 0 && now - decidedAt > ttlMs) return false;
  const awaitingTaskId = String(awaiting.taskId || awaiting.key || '');
  // Only explicit task linkage (HTTP /control mapping, parent_task_id, or
  // server-generated decide:* origin_event_id) may fold a new task id into a
  // decided turn. Empty-prompt frames and user-forgeable prompt text never do.
  return Boolean(
    explicitMapped ||
      decisionPrompt ||
      isStructuredDecisionEvent(originEventId) ||
      (parentTaskId && awaitingTaskId && parentTaskId === awaitingTaskId),
  );
}

export const SESSION_INITIAL = Object.freeze({
  lastSeq: 0,
  appliedSeq: 0,
  taskState: 'IDLE',
  awaitingTask: '',
  awaitingSpec: '',
  awaitingExpired: false,
  t1Resumed: false,
  turnIds: [],
  terminalRegressed: false,
  cronMerged: false,
  independentHijacked: false,
  forgedPromptMerged: false,
  latchEatenByEcho: false,
});

function stepSessionImpl(state, event, opts) {
  const {
    consumeOnSameTask,
    strictPromptGate,
    guardTerminal,
    structuredOnly = false,
    echoConsumes = false,
  } = opts;
  const n = {
    ...state,
    turnIds: state.turnIds.includes('T1') ? [...state.turnIds] : ['T1', ...state.turnIds],
  };
  const awaiting = state.awaitingTask
    ? { taskId: state.awaitingTask, specialist: state.awaitingSpec, decidedAt: state.awaitingExpired ? -10000 : 10000 }
    : null;
  const consume = () => {
    n.awaitingTask = '';
    n.awaitingSpec = '';
    n.awaitingExpired = false;
  };
  switch (event.type) {
    case 'SseFrame': {
      if (!shouldAcceptSseSeq(state.lastSeq, event.seq)) return n;
      n.lastSeq = Number(event.seq);
      n.appliedSeq = n.lastSeq;
      if (event.kind === 'done') {
        n.taskState = 'DONE';
      } else if (event.kind === 'running') {
        if (state.taskState === 'DONE' && !shouldApplyTaskSync({ terminal: true, state: 'running' })) {
          if (!guardTerminal) {
            n.taskState = 'RUNNING';
            n.terminalRegressed = true;
          }
        } else {
          n.taskState = 'RUNNING';
        }
      }
      return n;
    }
    case 'ApproveDecision':
      n.awaitingTask = event.taskId || 'T1';
      n.awaitingSpec = event.specialist || 'main';
      n.awaitingExpired = false;
      n.t1Resumed = false;
      return n;
    case 'StateEcho':
      // Ordinary task_sync / state_sync running/queued echoes on T1 must NOT
      // consume the resume latch before the real decision follow-up arrives.
      if (echoConsumes && state.awaitingTask === (event.taskId || 'T1')) {
        n.latchEatenByEcho = true;
        consume();
      }
      return n;
    case 'SameTaskResume':
      n.t1Resumed = true;
      if (consumeOnSameTask && state.awaitingTask === (event.taskId || 'T1')) {
        consume();
      }
      return n;
    case 'AdvanceTime':
      n.awaitingExpired = state.awaitingExpired || Number(event.deltaMs || 0) > RESUME_PARENT_TTL_MS;
      return n;
    case 'NewTask': {
      const prompt = event.prompt ?? '';
      const adopted = awaiting
        ? structuredOnly
          ? canAdoptResumeParent({
              awaiting,
              payloadKind: event.kind || 'ingress',
              parentTaskId: event.parentTaskId || '',
              originEventId: event.originEventId || '',
              explicitMapped: Boolean(event.explicitMapped),
              specialist: event.specialist || 'main',
              now: 10000,
            })
          : strictPromptGate
            ? Boolean(
                (!event.kind || event.kind === 'ingress') &&
                (event.specialist || 'main') === state.awaitingSpec &&
                !state.awaitingExpired,
              )
            : !state.awaitingExpired
        : false;
      if (adopted) {
        if (event.kind && event.kind !== 'ingress') n.cronMerged = true;
        const realDecision = Boolean(
          event.explicitMapped || event.parentTaskId || isStructuredDecisionEvent(event.originEventId),
        );
        if (!realDecision) {
          n.independentHijacked = true;
        }
        if (!realDecision && isDecisionResumePrompt(prompt) && !event.originEventId) {
          n.forgedPromptMerged = true;
        }
        consume();
      } else if (!n.turnIds.includes(event.taskId)) {
        n.turnIds = [...n.turnIds, event.taskId].sort();
      }
      return n;
    }
    default:
      return n;
  }
}

export function stepSession(state, event) {
  return stepSessionImpl(state, event, {
    consumeOnSameTask: true,
    strictPromptGate: true,
    guardTerminal: true,
    structuredOnly: true,
    echoConsumes: false,
  });
}

export function stepSessionOld(state, event) {
  return stepSessionImpl(state, event, {
    consumeOnSameTask: false,
    strictPromptGate: false,
    guardTerminal: false,
    structuredOnly: false,
    echoConsumes: true,
  });
}

export function stepSessionWave2Old(state, event) {
  return stepSessionImpl(state, event, {
    consumeOnSameTask: true,
    strictPromptGate: true,
    guardTerminal: true,
    structuredOnly: false,
    echoConsumes: true,
  });
}
