/**
 * Pure reconciliation FSM for streaming Markdown blocks (used live by
 * MarkdownStreamView.sync and smoothStreamingText).
 *
 * Block lifecycle: STREAMING -> (SEALED) with optional DEFERRED state while
 * the user holds a selection or focus/press inside the live block.
 */
const BLOCK_STREAMING = 'STREAMING';
const BLOCK_DEFERRED = 'DEFERRED';
const BLOCK_SEALED = 'SEALED';

export function initialBlockState(streaming = true) {
  return {
    phase: streaming ? BLOCK_STREAMING : BLOCK_SEALED,
    sealed: !streaming,
    domEpoch: 0,
    pendingSync: false,
  };
}

export function transitionBlock(state, event) {
  switch (event.type) {
    case 'delta':
      // Active streaming code blocks patch text in place (same domEpoch).
      // Selected non-code tail blocks defer structural replacement.
      if (state.phase === BLOCK_SEALED) {
        return state;
      }
      if (event.busy && !event.inPlace) {
        return { ...state, phase: BLOCK_DEFERRED, pendingSync: true };
      }
      if (state.phase === BLOCK_DEFERRED && !event.busy) {
        const sealed = Boolean(state.sealed);
        return {
          phase: sealed ? BLOCK_SEALED : BLOCK_STREAMING,
          sealed,
          domEpoch: state.domEpoch ^ 1,
          pendingSync: false,
        };
      }
      return state;
    case 'seal':
      if (state.phase === BLOCK_SEALED) {
        return state;
      }
      return event.busy
        ? { ...state, phase: BLOCK_DEFERRED, sealed: true, pendingSync: true }
        : {
            phase: BLOCK_SEALED,
            sealed: true,
            domEpoch: state.domEpoch ^ 1,
            pendingSync: false,
          };
    case 'release':
      if (state.phase !== BLOCK_DEFERRED) {
        return state;
      }
      const sealed = Boolean(state.sealed || event.sealed);
      return {
        phase: sealed ? BLOCK_SEALED : BLOCK_STREAMING,
        sealed,
        domEpoch: state.domEpoch ^ 1,
        pendingSync: false,
      };
    case 'synced':
      return {
        ...state,
        phase: state.sealed ? BLOCK_SEALED : BLOCK_STREAMING,
        domEpoch: state.domEpoch ^ 1,
        pendingSync: false,
      };
    case 'hljs-loaded':
      // Highlight upgrades mutate only <code>.innerHTML in place; wrapper
      // node identity (domEpoch) and selection are preserved.
      return state;
    default:
      return state;
  }
}

export function isBlockBusy({ hasSelection = false, hasFocus = false } = {}) {
  return Boolean(hasSelection || hasFocus);
}

export function planBlockAction({
  sameKey,
  dirty,
  busy,
  canPatchCode,
  needsHighlightSwap,
}) {
  if (sameKey && !dirty) {
    return 'keep';
  }
  if (busy && !canPatchCode) {
    return 'defer';
  }
  if (busy && needsHighlightSwap) {
    return 'defer';
  }
  if (canPatchCode) {
    return 'patch-code';
  }
  return 'replace';
}

const TABLE_DELIM_RE = /^[ \t]*\|?[ \t]*:?-{1,}[ \t]*(?:\|[ \t]*:?-{1,}[ \t]*)+\|?[ \t]*$/;

/**
 * Hold back a trailing GFM table-header candidate line (even after its \n)
 * until the next line either confirms a delimiter row (render <table>) or
 * disproves it (render paragraph). Never flashes `<p>| a | b |</p>`.
 */
export function holdTrailingTableCandidate(text) {
  const body = text.endsWith('\n') ? text.slice(0, -1) : text;
  const nl = body.lastIndexOf('\n');
  const head = nl === -1 ? '' : body.slice(0, nl);
  const lastLine = nl === -1 ? body : body.slice(nl + 1);
  // Pipe operators inside prose (e.g. "使用 a || b 表示或") stay visible;
  // only rows starting or ending with '|' are table-header candidates.
  if (!/^[ \t]*\||\|[ \t]*$/.test(lastLine)) {
    return text;
  }
  // If this line or the preceding line is a delimiter, the table is confirmed.
  const prevNl = head.lastIndexOf('\n');
  const prevLine = prevNl === -1 ? head : head.slice(prevNl + 1);
  if (TABLE_DELIM_RE.test(prevLine) || TABLE_DELIM_RE.test(lastLine)) {
    return text;
  }
  // Only hold when the candidate directly follows a blank line or doc start.
  if (head === '' || head.endsWith('\n')) {
    return head ? head + '\n' : '';
  }
  return text;
}
