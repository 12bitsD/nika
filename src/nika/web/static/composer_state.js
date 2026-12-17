// Pure composer submission FSM shared by ComposerController and formal BFS tests.
// Zero DOM / network dependencies.

const COMPOSER_PHASE = Object.freeze({
  IDLE: 'IDLE',
  SLASH_AWAIT: 'SLASH_AWAIT',
  UPLOAD_AWAIT: 'UPLOAD_AWAIT',
  POST_READY: 'POST_READY',
  POST_INFLIGHT: 'POST_INFLIGHT',
});

export function captureSubmitSnapshot({
  threadKey,
  rawInput,
  specialist,
  workspace,
  device = 'local',
  sendMode,
  mentionAgent = null,
  mentionPrevSpec = 'main',
  fromQueue = false,
  needsUpload = false,
  isCurrent,
}) {
  return Object.freeze({
    threadKey: String(threadKey || ''),
    rawInput: String(rawInput ?? ''),
    text: String(rawInput ?? '').trim(),
    specialist: String(specialist || 'main'),
    workspace: String(workspace || ''),
    device: String(device || 'local').trim() || 'local',
    sendMode: String(sendMode || ''),
    mentionAgent,
    mentionPrevSpec,
    fromQueue: Boolean(fromQueue),
    needsUpload: Boolean(needsUpload),
    isCurrent,
  });
}

function shouldDedupInFlight(activeSnap, snap, currentInput) {
  return Boolean(
    activeSnap
      && activeSnap.text
      && activeSnap.text === snap.text
      && String(currentInput ?? '') === activeSnap.rawInput,
  );
}

export function shouldDedupSubmit(activeSnap, tailSnap, snap, currentInput) {
  return (
    shouldDedupInFlight(activeSnap, snap, currentInput) ||
    shouldDedupInFlight(tailSnap, snap, currentInput)
  );
}

export function shouldClearDraft(currentInput, text, isCurrent) {
  return Boolean(isCurrent?.() && String(currentInput ?? '').trim() === text);
}

export function canApplySlashOutcome(snap, currentInput, isCurrent) {
  if (!isCurrent?.()) return false;
  const cur = String(currentInput ?? '').trim();
  return snap?.fromQueue ? cur === '' : cur === snap?.text;
}

export function planSlashOutcome(outcome, canApply) {
  if (outcome === 'unknown') return 'keep';
  if (outcome === 'prefill') return canApply ? 'prefill' : 'notify';
  if (outcome === 'handled') return canApply ? 'clear' : 'keep';
  if (outcome && typeof outcome.then === 'function') return 'async';
  return 'send';
}

const COMPOSER_MAX_OUTBOX = 1;

export const COMPOSER_INITIAL = Object.freeze({
  phase: COMPOSER_PHASE.IDLE,
  activeText: '',
  activeRawInput: '',
  activeSpec: '',
  activeFromQueue: false,
  tailText: '',
  tailRawInput: '',
  uiSpec: 'main',
  input: '',
  outbox: Object.freeze([]),
  uploadPending: false,
  pendingUploadError: false,
  awaitingUpload: false,
  activeUploadFailed: false,
  suspendedByFail: false,
  draftWiped: false,
  barePost: false,
  swallowedSubmit: false,
  routeContaminated: false,
  slashPrefillLost: false,
  outOfOrderAfterFail: false,
});

function phaseForSnap(text, uploadPending) {
  if (text.startsWith('/')) return COMPOSER_PHASE.SLASH_AWAIT;
  return uploadPending ? COMPOSER_PHASE.UPLOAD_AWAIT : COMPOSER_PHASE.POST_READY;
}

function mergeDraftText(existing, restored) {
  const cur = String(existing || '').trim();
  const add = String(restored || '').trim();
  if (!add) return existing;
  if (!cur) return add;
  if (cur === add || cur.startsWith(add + '\n')) return cur;
  return add + '\n' + cur;
}

function joinRestored(parts) {
  return parts.map((p) => String(p || '').trim()).filter(Boolean).join('\n');
}

function resetIdle(state) {
  return {
    ...state,
    phase: COMPOSER_PHASE.IDLE,
    awaitingUpload: false,
    activeUploadFailed: false,
    activeText: '',
    activeRawInput: '',
    activeSpec: '',
    activeFromQueue: false,
    tailText: '',
    tailRawInput: '',
  };
}

function advanceQueue(state, { fifo, queueGuard }) {
  if (fifo && state.outbox.length > 0) {
    const [next, ...rest] = state.outbox;
    if (queueGuard && (next.uploadFailed || (next.needsUpload && state.pendingUploadError))) {
      // Queued message's own upload failed while predecessor was in flight:
      // restore both texts into the draft and suspend automatic sending.
      const combined = joinRestored([next.text, ...rest.map((r) => r.text)]);
      const input = mergeDraftText(state.input, combined);
      return { ...resetIdle(state), outbox: [], input, suspendedByFail: true };
    }
    return {
      ...state,
      outbox: rest,
      activeText: next.text,
      activeRawInput: next.rawInput,
      activeSpec: next.specialist,
      activeFromQueue: true,
      awaitingUpload: Boolean(next.needsUpload && state.uploadPending),
      activeUploadFailed: Boolean(next.uploadFailed || (next.needsUpload && state.pendingUploadError)),
      pendingUploadError: next.needsUpload ? false : state.pendingUploadError,
      phase: phaseForSnap(next.text, Boolean(next.needsUpload && state.uploadPending)),
    };
  }
  return { ...resetIdle(state), outbox: state.outbox };
}

function suspendAfterUploadFail(state, failedText, { queueGuard }) {
  if (queueGuard) {
    const combined = joinRestored([failedText, ...state.outbox.map((q) => q.text)]);
    const input = mergeDraftText(state.input, combined);
    return { ...resetIdle(state), outbox: [], input, suspendedByFail: true };
  }
  const restored = { ...state, input: mergeDraftText(state.input, failedText) };
  return advanceQueue(restored, { fifo: true, queueGuard: false });
}

function stepComposerImpl(state, event, opts) {
  const { fifo, guardDraft, blockFailedUpload, snapRoute, queueGuard = false } = opts;
  const busy = state.phase !== COMPOSER_PHASE.IDLE;
  let n = { ...state, outbox: state.outbox.map((q) => ({ ...q })) };
  switch (event.type) {
    case 'Enter': {
      const rawInput = String(event.text ?? '');
      const text = rawInput.trim();
      n.input = rawInput;
      n.suspendedByFail = false;
      if (busy) {
        const activeSnap = { text: state.activeText, rawInput: state.activeRawInput };
        const tailSnap = { text: state.tailText, rawInput: state.tailRawInput };
        const baseSnap = { text, rawInput };
        const dedup = snapRoute
          ? shouldDedupSubmit(activeSnap, tailSnap, baseSnap, rawInput)
          : shouldDedupInFlight(activeSnap, baseSnap, rawInput);
        if (dedup || !text) {
          return n;
        }
        if (!fifo) {
          n.swallowedSubmit = true;
          return n;
        }
        if (n.outbox.length >= COMPOSER_MAX_OUTBOX) {
          return n;
        }
        if (shouldClearDraft(rawInput, text, () => true)) {
          n.input = '';
        }
        const queued = {
          text,
          rawInput,
          specialist: state.uiSpec,
          fromQueue: true,
          needsUpload: state.uploadPending || state.pendingUploadError,
          uploadFailed: false,
        };
        n.outbox.push(queued);
        n.tailText = text;
        n.tailRawInput = rawInput;
        return n;
      }
      n.activeText = text;
      n.activeRawInput = rawInput;
      n.activeSpec = state.uiSpec;
      n.activeFromQueue = false;
      n.tailText = text;
      n.tailRawInput = rawInput;
      n.awaitingUpload = state.uploadPending;
      n.activeUploadFailed = !state.uploadPending && state.pendingUploadError;
      n.pendingUploadError = false;
      n.phase = !state.uploadPending && state.pendingUploadError && blockFailedUpload
        ? COMPOSER_PHASE.UPLOAD_AWAIT
        : phaseForSnap(text, state.uploadPending);
      if (!state.uploadPending && state.pendingUploadError && blockFailedUpload) {
        return suspendAfterUploadFail(n, text, { queueGuard });
      }
      return n;
    }
    case 'TypeDraft':
      n.input = String(event.text ?? '');
      return n;
    case 'SwitchSpecialist':
      n.uiSpec = event.spec === 'coder' ? 'coder' : 'main';
      return n;
    case 'StartUpload':
      n.uploadPending = true;
      return n;
    case 'SlashResolve': {
      if (state.phase !== COMPOSER_PHASE.SLASH_AWAIT) return n;
      const outcome = event.outcome;
      if (!guardDraft) {
        const canApplyOld = shouldClearDraft(state.input, state.activeText, () => true);
        if (outcome === 'handled' || outcome === 'prefill') {
          if (!canApplyOld) n.draftWiped = true;
          n.input = '';
          return advanceQueue(n, { fifo: false, queueGuard });
        }
        if (outcome === 'unknown') {
          return advanceQueue(n, { fifo: false, queueGuard });
        }
        n.awaitingUpload = state.uploadPending;
        n.phase = phaseForSnap('plain', state.uploadPending);
        return n;
      }
      const snap = { text: state.activeText, fromQueue: state.activeFromQueue };
      const canApply = queueGuard
        ? canApplySlashOutcome(snap, state.input, () => true)
        : shouldClearDraft(state.input, state.activeText, () => true);
      const action = planSlashOutcome(outcome === 'passthrough' ? false : outcome, canApply);
      if (outcome === 'prefill' && state.activeFromQueue && !canApply && !state.input.trim()) {
        n.slashPrefillLost = true;
      }
      if (action === 'clear') {
        n.input = '';
      } else if (action === 'prefill') {
        n.input = '/wish ';
      }
      if (outcome === 'passthrough') {
        n.awaitingUpload = state.uploadPending;
        n.phase = phaseForSnap('plain', state.uploadPending);
        return n;
      }
      return advanceQueue(n, { fifo, queueGuard });
    }
    case 'UploadSettle': {
      n.uploadPending = false;
      n.pendingUploadError = !event.ok;
      if (!event.ok) {
        // Any queued item waiting on this upload inherits the failure so it can
        // never proceed to a bare POST once the current in-flight job settles.
        n.outbox = n.outbox.map((q) =>
          q.needsUpload ? { ...q, uploadFailed: true } : q,
        );
      }
      if (state.phase !== COMPOSER_PHASE.UPLOAD_AWAIT || !state.awaitingUpload) {
        if (!queueGuard && !event.ok && n.outbox.length) {
          n.outbox = n.outbox.map((q) => ({ ...q, needsUpload: false }));
        }
        return n;
      }
      n.awaitingUpload = false;
      n.pendingUploadError = false;
      n.activeUploadFailed = !event.ok;
      if (!event.ok && blockFailedUpload) {
        return suspendAfterUploadFail(n, state.activeText, { queueGuard });
      }
      n.phase = COMPOSER_PHASE.POST_READY;
      return n;
    }
    case 'PostSend': {
      if (state.phase !== COMPOSER_PHASE.POST_READY) return n;
      if (state.activeUploadFailed) {
        n.barePost = true;
      }
      if (state.suspendedByFail || (state.activeUploadFailed && state.activeFromQueue)) {
        n.outOfOrderAfterFail = true;
      }
      n.activeUploadFailed = false;
      const postedSpec = snapRoute ? state.activeSpec : state.uiSpec;
      if (postedSpec !== state.activeSpec) {
        n.routeContaminated = true;
      }
      if (shouldClearDraft(state.input, state.activeText, () => true)) {
        n.input = '';
      } else if (!guardDraft) {
        n.input = '';
      }
      n.phase = COMPOSER_PHASE.POST_INFLIGHT;
      return n;
    }
    case 'PostSettle': {
      if (state.phase !== COMPOSER_PHASE.POST_INFLIGHT) return n;
      return advanceQueue(n, { fifo, queueGuard });
    }
    default:
      return n;
  }
}

export function stepComposer(state, event) {
  return stepComposerImpl(state, event, {
    fifo: true,
    guardDraft: true,
    blockFailedUpload: true,
    snapRoute: true,
    queueGuard: true,
  });
}

export function stepComposerOld(state, event) {
  return stepComposerImpl(state, event, {
    fifo: false,
    guardDraft: false,
    blockFailedUpload: false,
    snapRoute: false,
    queueGuard: false,
  });
}

export function stepComposerWave2Old(state, event) {
  return stepComposerImpl(state, event, {
    fifo: true,
    guardDraft: true,
    blockFailedUpload: true,
    snapRoute: true,
    queueGuard: false,
  });
}

// Single source of truth for send-mode affordances (N4):
// toggle label, toggle tooltip, send button tooltip/aria, and the submitted
// send_mode are all derived together so the UI can never promise "queue"
// while describing or performing "steer".
export function describeSendUi({
  sendMode = 'steer',
  isRunning = false,
  targetSpecialist = 'main',
  targetStatus = '',
} = {}) {
  const mode = sendMode === 'queue' ? 'queue' : 'steer';
  const isQueue = mode === 'queue';
  const running = Boolean(isRunning);
  const spec = String(targetSpecialist || 'main').trim() || 'main';
  const otherLabel = isQueue ? '立即插话' : '排队';
  const modeLabel = isQueue ? '模式：排队 ▾' : '模式：立即插话 ▾';
  const modeTitle =
    `当前：${isQueue ? '排队（等当前任务收尾执行）' : '立即插话（运行中立即注入）'}` +
    ` · Enter 发送，Cmd/Ctrl+Enter 切换为${otherLabel}发送`;
  let sendTitle = '发送 (Enter)';
  let sendAriaLabel = '发送消息';
  const awaitingDecision =
    targetStatus === 'need_decision' || targetStatus === 'waiting';
  if (isQueue && running) {
    sendTitle = `发送（加入 ${spec} 队列） (Enter)`;
    sendAriaLabel = `发送（加入 ${spec} 队列）`;
  } else if (!isQueue && running) {
    sendTitle = `发送（立即插话 ${spec}） (Enter)`;
    sendAriaLabel = `发送（立即插话 ${spec}）`;
  } else if (awaitingDecision) {
    sendTitle = `发送（${spec} 待拍板 · 消息将排队） (Enter)`;
    sendAriaLabel = `发送消息（${spec} 待拍板，消息将排队）`;
  } else if (isQueue) {
    sendTitle = `发送（排队模式 · ${spec} 空闲时立即执行） (Enter)`;
    sendAriaLabel = `发送消息（排队模式）`;
  }
  const statusHint = awaitingDecision
    ? `${spec} 正在等待拍板，建议先在上方拍板栏处理${!isQueue && running ? '，或切换为排队模式发送' : ''}`
    : '';
  return {
    sendMode: mode,
    isQueue,
    modeLabel,
    modeTitle,
    modeAriaPressed: isQueue ? 'true' : 'false',
    sendTitle,
    sendAriaLabel,
    awaitingDecision,
    statusHint,
  };
}

