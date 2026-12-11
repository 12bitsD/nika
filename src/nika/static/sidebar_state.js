/**
 * Pure sidebar stability FSM helpers used live by ThreadListModel and
 * SidebarView:
 * - Background settles update row fields in place without reordering the
 *   visible ungrouped session list.
 * - Group extra-page cache is filtered by showArchived and never pollutes
 *   flat ungrouped manual sort_order.
 * - Touch-drag click suppressor expires strictly at suppressUntil.
 */
export const CLICK_SUPPRESS_MS = 400;

export function isClickSuppressed(suppressUntil, now) {
  return Boolean(suppressUntil && Number(now) <= Number(suppressUntil));
}

export function isRowVisibleInSidebar(row, { showArchived = false } = {}) {
  if (!row) {
    return false;
  }
  return Boolean(showArchived || !row.archived_at);
}

/**
 * Preserve the relative visual order of already-rendered ungrouped threads
 * across background refreshes, while surfacing genuinely new threads at the
 * top (or in server order on first load / explicit reorder).
 */
export function mergeStableOrder(
  prevKeys,
  incomingKeys,
  { reset = false, prependFresh = true } = {},
) {
  const incoming = [];
  const seen = new Set();
  for (const key of incomingKeys) {
    if (key && !seen.has(key)) {
      seen.add(key);
      incoming.push(key);
    }
  }
  if (reset || !prevKeys.length) {
    return incoming;
  }
  const kept = prevKeys.filter((key) => seen.has(key));
  const keptSet = new Set(kept);
  const fresh = incoming.filter((key) => !keptSet.has(key));
  return prependFresh ? [...fresh, ...kept] : [...kept, ...fresh];
}

export function filterExtraGroupRows(rows, { showArchived = false } = {}) {
  const list = typeof rows?.[Symbol.iterator] === 'function' ? [...rows] : [];
  return list.filter((row) => isRowVisibleInSidebar(row, { showArchived }));
}

/**
 * Merge already-paginated ungrouped tail rows into a fresh first-page payload
 * so background settle refreshes never shrink an expanded sidebar back to 50.
 * First-page rows win on metadata; archived or newly-grouped tail rows drop out.
 */
export function mergeLoadedUngrouped(
  firstPageRows,
  extraRows,
  { showArchived = false, isGrouped = () => false } = {},
) {
  const merged = [...firstPageRows];
  const seen = new Set(firstPageRows.map((r) => r.thread_key));
  const list = typeof extraRows?.[Symbol.iterator] === 'function' ? [...extraRows] : [];
  for (const row of list) {
    const tk = row?.thread_key;
    if (!tk || seen.has(tk)) {
      continue;
    }
    if (!isRowVisibleInSidebar(row, { showArchived }) || row.group_id || isGrouped(tk)) {
      continue;
    }
    seen.add(tk);
    merged.push(row);
  }
  return merged;
}

export function reduceSearchScroll(state, action) {
  switch (action.type) {
    case 'search-start':
      return state.query
        ? state
        : {
            query: action.query,
            preSearchTop: Math.max(0, Number(action.scrollTop) || 0),
            preSearchHeight: Math.max(0, Number(action.scrollHeight) || 0),
            pendingRestore: false,
          };
    case 'search-input':
      return { ...state, query: action.query };
    case 'search-clear':
      return {
        query: '',
        preSearchTop: state.preSearchTop,
        preSearchHeight: state.preSearchHeight || 0,
        pendingRestore: true,
      };
    case 'restored':
      return { ...state, pendingRestore: false };
    default:
      return state;
  }
}

export function canApplySearchRestore({
  pendingRestore,
  query,
  scrollTop,
  targetTop,
  maxTop,
  targetHeight = 0,
  scrollHeight = 0,
  loading = false,
}) {
  if (!pendingRestore || query) {
    return false;
  }
  if (Math.abs(scrollTop - targetTop) <= 1) {
    return true;
  }
  const heightReady =
    !targetHeight || Number(scrollHeight) >= Number(targetHeight) - 2;
  return Boolean(
    !loading &&
    heightReady &&
    maxTop > 0 &&
    Math.abs(scrollTop - maxTop) <= 1
  );
}
