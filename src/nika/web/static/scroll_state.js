export const PINNED = 'PINNED';
export const READING = 'READING';
export const DRAGGING = 'DRAGGING';
export const REPIN_PX = 16;
const VIEW_SCROLL_CACHE_MAX = 64;

export function initialScrollState() {
  return { mode: PINNED, pillVisible: false, lastGesture: 'NONE' };
}

/**
 * Pure gesture-driven scroll mode FSM used live by SmartScrollController.
 *
 * - An upward wheel/touch gesture hands control to the reader immediately
 *   (even inside the old 80px zone), so streaming never fights the user.
 * - Programmatic writes (follow, anchor compensation, view restore) are
 *   guarded by the caller and never passed here as 'scroll'.
 * - Re-pinning from READING requires an actual downward gesture reaching
 *   within REPIN_PX of the bottom (or an explicit pill click).
 */
export function transitionScroll(state, action) {
  const dist = Number.isFinite(action.dist) ? action.dist : Infinity;
  const deltaTop = Number.isFinite(action.deltaTop) ? action.deltaTop : 0;
  switch (action.type) {
    case 'wheel-up':
      if (action.canScrollUp === false) {
        return state;
      }
      return {
        ...state,
        mode: READING,
        pillVisible: true,
        lastGesture: 'UP',
      };
    case 'wheel-down':
      if (state.mode !== DRAGGING && dist <= REPIN_PX) {
        return {
          ...state,
          mode: PINNED,
          pillVisible: false,
          lastGesture: 'DOWN',
        };
      }
      return {
        ...state,
        lastGesture: 'DOWN',
        pillVisible: state.mode !== PINNED,
      };
    case 'drag-start':
      return { ...state, mode: DRAGGING, pillVisible: true };
    case 'drag-end':
      return dist <= REPIN_PX
        ? { ...state, mode: PINNED, pillVisible: false }
        : { ...state, mode: READING, pillVisible: true };
    case 'select-text':
      return state.mode === PINNED
        ? { ...state, mode: READING, pillVisible: true }
        : state;
    case 'program-scroll':
      // Anchor compensation / restore / follow writes never change scroll mode.
      return state.mode === PINNED ? state : { ...state, pillVisible: true };
    case 'scroll':
      if (action.programmatic) {
        return state.mode === PINNED ? state : { ...state, pillVisible: true };
      }
      if (state.mode === DRAGGING) {
        return state;
      }
      if (state.mode === PINNED) {
        // Keyboard / touch / unguarded upward scroll away from bottom.
        return Math.abs(deltaTop) > 1 && dist > REPIN_PX
          ? { ...state, mode: READING, pillVisible: true }
          : state;
      }
      // READING -> PINNED requires an actual downward user gesture reaching
      // the bottom; programmatic layout/anchor scrolls near bottom never re-pin.
      return state.lastGesture === 'DOWN' && deltaTop > 0 && dist <= REPIN_PX
        ? { ...state, mode: PINNED, pillVisible: false }
        : { ...state, pillVisible: true };
    case 'catch-up-hold':
      return state.mode === PINNED
        ? { ...state, mode: READING, pillVisible: false }
        : state;
    case 'pin':
      return { ...state, mode: PINNED, pillVisible: false };
    case 'unpin':
      return { ...state, mode: READING, pillVisible: true, lastGesture: 'NONE' };
    case 'restore':
      return action.mode === READING
        ? { ...state, mode: READING, pillVisible: true }
        : { ...state, mode: PINNED, pillVisible: false };
    case 'reset':
      return initialScrollState();
    default:
      return state;
  }
}

export function shouldFollow(state) {
  return state.mode === PINNED;
}

/**
 * Auto-collapse of long replies on final/history must never yank a reply
 * that is currently intersecting the viewport or holds an active selection.
 */
export function shouldAutoCollapse({
  isLong,
  streaming,
  expanded,
  intersecting = true,
  hasSelection = false,
}) {
  return Boolean(
    isLong && !streaming && !expanded && !intersecting && !hasSelection,
  );
}

export function viewScrollKey(threadKey, specialist) {
  return String(threadKey || '') + '\0' + String(specialist || 'main');
}

export function saveViewScroll(cache, key, snap, max = VIEW_SCROLL_CACHE_MAX) {
  if (!key) {
    return cache;
  }
  cache.delete(key);
  cache.set(key, {
    top: Math.max(0, Number(snap.top) || 0),
    mode: snap.mode === PINNED ? PINNED : READING,
  });
  while (cache.size > max) {
    cache.delete(cache.keys().next().value);
  }
  return cache;
}

export function resolveRestoredScroll(saved) {
  if (saved && saved.mode === READING) {
    return { mode: READING, top: Math.max(0, Number(saved.top) || 0) };
  }
  return { mode: PINNED, top: null };
}

const BOTTOM_SETTLE_MAX_MS = 2500;
const BOTTOM_SETTLE_QUIET_MS = 220;

/**
 * Bounded post-click settle window for long conversations: content-visibility
 * placeholders, async syntax highlighting, images, and fonts can change
 * scrollHeight over several frames after the initial jump to the bottom.
 */
export function initialBottomSettle(now = 0) {
  return {
    active: true,
    startedAt: now,
    lastHeight: -1,
    lastChangeAt: now,
  };
}

export function stepBottomSettle(
  settle,
  { now, height, distance, following = true },
) {
  if (!settle?.active || !following) {
    return null;
  }
  const changed = height !== settle.lastHeight;
  const follow = distance > 2;
  const next = {
    active: true,
    startedAt: settle.startedAt,
    lastHeight: height,
    lastChangeAt: changed ? now : settle.lastChangeAt,
    follow,
  };
  if (now - next.startedAt >= BOTTOM_SETTLE_MAX_MS) {
    return follow ? { ...next, active: false } : null;
  }
  if (!follow && now - next.lastChangeAt >= BOTTOM_SETTLE_QUIET_MS) {
    return null;
  }
  return next;
}
