"""Exhaustive BFS proofs + unit contracts for the production UI FSM modules.

Drives the exact zero-dependency ES modules shipped in src/nika/web/static/:
- scroll_state.js   (SmartScrollController, TurnView, FeedView)
- stream_state.js   (MarkdownStreamView, smoothStreamingText)
- sidebar_state.js  (ThreadListModel, SidebarView)
"""

from __future__ import annotations

import base64
import struct
import zlib

import pytest

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.core.attachments import probe_image_dimensions
from nika.storage.db import NikaLedger
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

BFS_HARNESS = f"""
import {{
  PINNED, READING, DRAGGING, REPIN_PX,
  transitionScroll, shouldFollow, shouldAutoCollapse,
  saveViewScroll, resolveRestoredScroll,
}} from '{_STATIC}scroll_state.js';
import {{
  initialBlockState, transitionBlock, planBlockAction, isBlockBusy, holdTrailingTableCandidate,
}} from '{_STATIC}stream_state.js';
import {{
  mergeStableOrder, filterExtraGroupRows, isClickSuppressed, reduceSearchScroll,
}} from '{_STATIC}sidebar_state.js';

function bfs(model, maxStates = 400000) {{
  const keyOf = model.keyOf || ((s) => JSON.stringify(s));
  const start = keyOf(model.initial);
  const seen = new Map([[start, model.initial]]);
  const queue = [model.initial];
  const violations = {{}};
  let transitions = 0;
  let truncated = false;
  for (let qi = 0; qi < queue.length; qi++) {{
    if (seen.size > maxStates) {{ truncated = true; break; }}
    const s = queue[qi];
    for (const e of model.events(s)) {{
      const n = model.step(s, e);
      transitions += 1;
      for (const inv of model.invariants) {{
        if (!inv.check(s, e, n)) {{
          violations[inv.id] = (violations[inv.id] || 0) + 1;
        }}
      }}
      const k = keyOf(n);
      if (!seen.has(k)) {{
        seen.set(k, n);
        queue.push(n);
      }}
    }}
  }}
  return {{
    name: model.name,
    states: seen.size,
    transitions,
    violatingTransitions: Object.values(violations).reduce((a, b) => a + b, 0),
    violations,
    truncated,
  }};
}}

// ---------- Domain 1: Scroll FSM + geometry + view cache ----------
const D1_EVENTS = [
  {{ type: 'WheelUp' }}, {{ type: 'WheelDown' }},
  {{ type: 'DragStart' }}, {{ type: 'DragEnd' }}, {{ type: 'SelectText' }},
  {{ type: 'StreamDelta' }}, {{ type: 'ImageLoadAbove' }}, {{ type: 'ComposerResize' }},
  {{ type: 'FinalEvent' }}, {{ type: 'ManualFoldClick' }}, {{ type: 'ClickPill' }},
  {{ type: 'SwitchView', view: 'A' }}, {{ type: 'SwitchView', view: 'B' }},
  {{ type: 'ReclickCurrent' }}, {{ type: 'HistoryRetry' }},
];
const d1Initial = {{
  fsm: transitionScroll({{ mode: PINNED, pillVisible: false, lastGesture: 'NONE' }}, {{ type: 'reset' }}),
  top: 8, extraMax: 0,
  longCollapsed: false, longVisible: true, drift: 0,
  view: 'A', savedA: null, savedB: null, sseGen: 0,
}};
const maxTopOf = (s) => 8 + s.extraMax;
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function d1NewStep(s, e) {{
  const n = {{ ...s }};
  const maxTop = maxTopOf(s);
  const distBefore = maxTop - s.top;
  switch (e.type) {{
    case 'WheelUp':
      n.fsm = transitionScroll(s.fsm, {{ type: 'wheel-up', canScrollUp: s.top > 0 }});
      n.top = clamp(s.top - 1, 0, maxTop);
      break;
    case 'WheelDown': {{
      const nextTop = clamp(s.top + 1, 0, maxTop);
      // Browser dispatches wheel before scroll; dist at wheeldown when already
      // within threshold re-pins, otherwise the downward scroll event re-pins at bottom.
      n.fsm = transitionScroll(s.fsm, {{ type: 'wheel-down', dist: distBefore }});
      n.top = nextTop;
      n.fsm = transitionScroll(n.fsm, {{
        type: 'scroll', dist: maxTopOf(n) - n.top, deltaTop: n.top - s.top,
      }});
      break;
    }}
    case 'DragStart':
      n.fsm = transitionScroll(s.fsm, {{ type: 'drag-start' }});
      break;
    case 'DragEnd':
      n.fsm = transitionScroll(s.fsm, {{ type: 'drag-end', dist: maxTopOf(n) - n.top }});
      if (shouldFollow(n.fsm)) n.top = maxTopOf(n);
      break;
    case 'SelectText':
      n.fsm = transitionScroll(s.fsm, {{ type: 'select-text' }});
      break;
    case 'StreamDelta':
      if (shouldFollow(n.fsm)) n.top = maxTopOf(n);
      break;
    case 'ImageLoadAbove':
      // SmartScrollController.compensateDelta: P -> scrollToBottom, R/D -> scrollTop += dh.
      // Even when dist stays <= REPIN_PX after compensation, program-scroll never re-pins.
      if (shouldFollow(n.fsm)) {{
        n.top = maxTopOf(n);
      }} else {{
        n.top = clamp(s.top + 1, 0, maxTopOf(n));
        n.fsm = transitionScroll(n.fsm, {{
          type: 'program-scroll', dist: maxTopOf(n) - n.top, deltaTop: n.top - s.top,
        }});
      }}
      break;
    case 'ComposerResize':
      n.extraMax = n.extraMax ? 0 : 1;
      if (shouldFollow(n.fsm)) n.top = maxTopOf(n);
      break;
    case 'FinalEvent':
      n.longCollapsed = s.longCollapsed || shouldAutoCollapse({{
        isLong: true, streaming: false, expanded: false,
        intersecting: s.longVisible,
      }});
      if (n.longCollapsed !== s.longCollapsed && shouldFollow(n.fsm)) n.top = maxTopOf(n);
      break;
    case 'ManualFoldClick':
      n.longCollapsed = !n.longCollapsed;
      if (shouldFollow(n.fsm)) n.top = maxTopOf(n);
      break;
    case 'ClickPill':
      n.fsm = transitionScroll(s.fsm, {{ type: 'pin' }});
      n.top = maxTopOf(n);
      break;
    case 'SwitchView': {{
      if (e.view === s.view) break;
      const snap = {{ top: s.top, mode: s.fsm.mode }};
      if (s.view === 'A') n.savedA = snap; else n.savedB = snap;
      n.view = e.view;
      const restored = resolveRestoredScroll(n.view === 'A' ? n.savedA : n.savedB);
      n.fsm = transitionScroll(s.fsm, {{ type: 'restore', mode: restored.mode }});
      n.top = restored.top === null ? maxTopOf(n) : clamp(restored.top, 0, maxTopOf(n));
      break;
    }}
    case 'ReclickCurrent':
    case 'HistoryRetry':
      // Guarded: no feed.reset / no reopen when already open or lastSeq > 0
      break;
  }}
  return n;
}}

function d1OldStep(s, e) {{
  const n = {{ ...s, fsm: {{ ...s.fsm }} }};
  const maxTop = maxTopOf(s);
  const syncOld = () => {{
    if (maxTopOf(n) - n.top <= 1) {{ n.fsm.mode = PINNED; n.fsm.pillVisible = false; }}
  }};
  const followOld = () => {{
    if (Math.abs(n.top - s.top) > 0) syncOld();
    if (n.fsm.mode === PINNED) n.top = maxTopOf(n); else n.fsm.pillVisible = true;
  }};
  switch (e.type) {{
    case 'WheelUp':
      if (n.top > 0) n.fsm.lastGesture = 'UP';
      n.top = clamp(n.top - 1, 0, maxTop); syncOld(); break;
    case 'WheelDown':
      n.fsm.lastGesture = 'DOWN';
      n.top = clamp(n.top + 1, 0, maxTop); syncOld(); break;
    case 'DragStart': case 'DragEnd': case 'SelectText': syncOld(); break;
    case 'StreamDelta': followOld(); break;
    case 'ImageLoadAbove':
      n.drift = clamp(n.drift + 1, -4, 4);
      // Legacy bug: programmatic compensation dispatched plain scroll(deltaTop>0, dist<=1)
      // which flipped READING -> PINNED even though lastGesture was UP/NONE.
      if (n.fsm.mode === READING && maxTopOf(n) - n.top <= 1) {{
        n.fsm.mode = PINNED;
        n.fsm.pillVisible = false;
      }}
      followOld(); break;
    case 'ComposerResize':
      n.extraMax = n.extraMax ? 0 : 1;
      if (maxTopOf(n) - n.top > 1) syncOld();
      followOld(); break;
    case 'FinalEvent':
      if (!n.longCollapsed) {{ n.longCollapsed = true; if (n.longVisible) n.drift = clamp(n.drift - 2, -4, 4); }}
      followOld(); break;
    case 'ManualFoldClick':
      n.longCollapsed = !n.longCollapsed;
      n.drift = clamp(n.drift + (n.longCollapsed ? -2 : 2), -4, 4);
      followOld(); break;
    case 'ClickPill':
      n.fsm = {{ mode: PINNED, pillVisible: false, lastGesture: 'NONE' }};
      n.top = maxTopOf(n); break;
    case 'SwitchView':
      if (e.view === n.view) break;
      n.top = 0; n.fsm.mode = PINNED;
      if (n.view === 'A') n.savedA = {{ top: 0, mode: READING }}; else n.savedB = {{ top: 0, mode: READING }};
      n.view = e.view; n.top = maxTopOf(n);
      n.fsm = {{ mode: PINNED, pillVisible: false, lastGesture: 'NONE' }};
      n.sseGen ^= 1; break;
    case 'ReclickCurrent': case 'HistoryRetry':
      n.top = maxTopOf(n);
      n.fsm = {{ mode: PINNED, pillVisible: false, lastGesture: 'NONE' }};
      n.sseGen ^= 1; break;
  }}
  return n;
}}

const d1Invariants = [
  {{ id: 'INV-1A', check: (p, e, n) =>
    ((e.type === 'StreamDelta' || e.type === 'ComposerResize') && p.fsm.mode !== PINNED)
      ? n.top === p.top && n.fsm.mode === p.fsm.mode && n.drift === p.drift : true }},
  {{ id: 'INV-1B', check: (p, e, n) =>
    (p.fsm.mode !== PINNED && ['ImageLoadAbove', 'ManualFoldClick', 'FinalEvent', 'ComposerResize', 'StreamDelta'].includes(e.type))
      ? n.drift === p.drift : true }},
  {{ id: 'INV-1C', check: (p, e, n) =>
    (p.fsm.mode === PINNED && ['StreamDelta', 'ImageLoadAbove', 'ComposerResize'].includes(e.type))
      ? n.top === maxTopOf(n) && n.fsm.mode === PINNED : true }},
  {{ id: 'INV-2', check: (p, e, n) =>
    e.type === 'FinalEvent' && p.longVisible ? n.longCollapsed === p.longCollapsed : true }},
  {{ id: 'INV-3', check: (p, e, n) => n.fsm.pillVisible === (n.fsm.mode !== PINNED) }},
  {{ id: 'INV-1D', check: (p, e, n) =>
    e.type === 'WheelUp' && p.top > 0 ? n.fsm.mode !== PINNED && n.fsm.pillVisible : true }},
  {{ id: 'INV-4', check: (p, e, n) => {{
    if (e.type !== 'SwitchView' || e.view === p.view) return true;
    const prev = e.view === 'A' ? p.savedA : p.savedB;
    if (e.view === 'A' && prev && prev.mode === READING) return n.top === clamp(prev.top, 0, maxTopOf(n)) && n.fsm.mode === READING;
    return true;
  }} }},
  {{ id: 'INV-5', check: (p, e, n) =>
    (e.type === 'ReclickCurrent' || e.type === 'HistoryRetry')
      ? n.top === p.top && n.fsm.mode === p.fsm.mode && n.sseGen === p.sseGen : true }},
];

// ---------- Domain 2: Streaming Markdown + Selection FSM ----------
const D2_EVENTS = [
  {{ type: 'Delta' }}, {{ type: 'SealBlock' }}, {{ type: 'SelectActive' }},
  {{ type: 'SelectSealed' }}, {{ type: 'ClearSel' }}, {{ type: 'PointerDownCopy' }},
  {{ type: 'PointerUpCopy' }}, {{ type: 'HljsLoaded' }},
  {{ type: 'TableNoNl' }}, {{ type: 'TableNewline' }}, {{ type: 'TableDelim' }},
];
const d2Initial = {{
  len: 0, sealed: false, activeDom: 0, sealedDom: 0,
  sel: 'NONE', btnPressed: false, hljsReady: false,
  tableText: '', block: initialBlockState(true),
}};
const tableKindOf = (raw) => {{
  if (!raw) return 'HIDDEN';
  const held = holdTrailingTableCandidate(raw);
  if (held !== raw && !raw.includes('---')) return 'HIDDEN';
  return raw.includes('---') ? 'TABLE' : 'P';
}};
function d2NewStep(s, e) {{
  const n = {{ ...s }};
  const busy = isBlockBusy({{ hasSelection: s.sel === 'IN_ACTIVE_PREFIX', hasFocus: s.btnPressed }});
  switch (e.type) {{
    case 'Delta': {{
      n.len = Math.min(3, s.len + 1);
      const action = planBlockAction({{ sameKey: false, dirty: false, busy, canPatchCode: true }});
      n.block = transitionBlock(s.block, {{ type: 'delta', busy, inPlace: action === 'patch-code' }});
      break;
    }}
    case 'SealBlock': {{
      n.sealed = true;
      n.block = transitionBlock(s.block, {{ type: 'seal', busy }});
      if (!busy) n.activeDom ^= 1;
      break;
    }}
    case 'SelectActive': if (!n.sealed) n.sel = 'IN_ACTIVE_PREFIX'; break;
    case 'SelectSealed': n.sel = 'IN_SEALED'; break;
    case 'ClearSel':
      if (s.sel === 'IN_ACTIVE_PREFIX') {{
        // State itself records sealed; caller does not need to pass event.sealed.
        n.block = transitionBlock(s.block, {{ type: 'release' }});
        if (n.block.domEpoch !== s.block.domEpoch) n.activeDom ^= 1;
      }}
      n.sel = 'NONE';
      break;
    case 'PointerDownCopy': if (!n.sealed) n.btnPressed = true; break;
    case 'PointerUpCopy':
      if (s.btnPressed && s.sealed) n.activeDom ^= 1;
      n.btnPressed = false;
      break;
    case 'HljsLoaded':
      if (!n.hljsReady) {{
        n.hljsReady = true;
        n.block = transitionBlock(s.block, {{ type: 'hljs-loaded' }});
      }}
      break;
    case 'TableNoNl': n.tableText = 'Intro\\n\\n| a | b |'; break;
    case 'TableNewline': if (s.tableText) n.tableText = s.tableText.endsWith('\\n') ? s.tableText : s.tableText + '\\n'; break;
    case 'TableDelim': if (s.tableText) n.tableText = 'Intro\\n\\n| a | b |\\n| --- | --- |'; break;
  }}
  return n;
}}
function d2OldStep(s, e) {{
  const n = {{ ...s }};
  switch (e.type) {{
    case 'Delta':
      n.len = Math.min(3, s.len + 1);
      n.activeDom ^= 1;
      if (n.sel === 'IN_ACTIVE_PREFIX') n.sel = 'NONE';
      n.btnPressed = false; break;
    case 'SealBlock':
      n.sealed = true; n.activeDom ^= 1;
      if (n.sel === 'IN_ACTIVE_PREFIX') n.sel = 'NONE';
      n.btnPressed = false; break;
    case 'SelectActive': if (!n.sealed) n.sel = 'IN_ACTIVE_PREFIX'; break;
    case 'SelectSealed': n.sel = 'IN_SEALED'; break;
    case 'ClearSel': n.sel = 'NONE'; break;
    case 'PointerDownCopy': if (!n.sealed) n.btnPressed = true; break;
    case 'PointerUpCopy': break;
    case 'HljsLoaded':
      if (!n.hljsReady) {{ n.hljsReady = true; n.sealedDom ^= 1; n.activeDom ^= 1; n.sel = 'NONE'; n.btnPressed = false; }}
      break;
    case 'TableNoNl': n.tableText = 'Intro\\n\\n| a | b |'; break;
    case 'TableNewline': if (s.tableText && !s.tableText.includes('---') && !s.tableText.endsWith('\\n')) n.tableText = s.tableText + '\\n'; break;
    case 'TableDelim': if (s.tableText) n.tableText = 'Intro\\n\\n| a | b |\\n| --- | --- |'; break;
  }}
  return n;
}}
const d2Invariants = [
  {{ id: 'INV-M1', check: (p, e, n) =>
    (p.sel === 'IN_ACTIVE_PREFIX' && (e.type === 'Delta' || e.type === 'SealBlock'))
      ? n.sel === 'IN_ACTIVE_PREFIX' : true }},
  {{ id: 'INV-M2', check: (p, e, n) =>
    p.btnPressed && e.type === 'Delta' ? n.btnPressed && n.activeDom === p.activeDom : true }},
  {{ id: 'INV-M3', check: (p, e, n) =>
    e.type === 'HljsLoaded' ? n.activeDom === p.activeDom && n.sealedDom === p.sealedDom && n.sel === p.sel : true }},
  {{ id: 'INV-M4', check: (p, e, n) => tableKindOf(n.tableText) !== 'P' }},
  {{ id: 'INV-M5', check: (p, e, n) =>
    e.type === 'ClearSel' && p.sel === 'IN_ACTIVE_PREFIX' && p.sealed
      ? n.block.phase === 'SEALED' && n.block.sealed === true && n.block.domEpoch !== p.block.domEpoch
      : true }},
];
const oldTableKindOf = (raw) => {{
  if (!raw) return 'HIDDEN';
  const hasTrailingNl = raw.charCodeAt(raw.length - 1) === 10;
  const tail = raw.slice(raw.lastIndexOf('\\n\\n'));
  if (!hasTrailingNl && tail.includes('|')) return 'HIDDEN';
  return raw.includes('---') ? 'TABLE' : 'P';
}};
const d2OldInvariants = [
  ...d2Invariants.slice(0, 3),
  {{ id: 'INV-M4', check: (p, e, n) => oldTableKindOf(n.tableText) !== 'P' }},
];

// ---------- Domain 3: Sidebar stability FSM ----------
const D3_EVENTS = [
  {{ type: 'BgSettle' }}, {{ type: 'UserScrollDown' }}, {{ type: 'FocusRow', tk: 't1' }},
  {{ type: 'FocusRow', tk: 't2' }}, {{ type: 'Blur' }}, {{ type: 'FocusAgentTab' }},
  {{ type: 'SearchStart' }}, {{ type: 'SearchClear' }}, {{ type: 'LoadMoreClick' }},
  {{ type: 'LoadAllGroup' }}, {{ type: 'ToggleShowArchived' }},
  {{ type: 'TouchDragNoClick' }}, {{ type: 'Timer400ms' }}, {{ type: 'NextRealClick' }},
  {{ type: 'TitleUpdated' }}, {{ type: 'AgentStatusChange' }},
];
const d3Initial = {{
  order: mergeStableOrder([], ['t1', 't2', 't3']),
  scrollTop: 0, focus: 'NONE', preSearchTop: 0,
  searchFsm: {{ query: '', preSearchTop: 0 }},
  olderLoaded: false, showArchived: false,
  groupRows: [{{ thread_key: 'g1', archived_at: null }}, {{ thread_key: 'g_arch', archived_at: '2026-01-01' }}],
  archivedLeak: false, manualOrder: true,
  suppressUntil: 0, now: 1000, lastClickDelivered: true,
  titleSynced: true, agentBarDom: 0,
}};
function d3NewStep(s, e) {{
  const n = {{ ...s }};
  switch (e.type) {{
    case 'BgSettle':
      // Server returns updated_at DESC where t3 jumped to top; stable order freezes it.
      n.order = mergeStableOrder(s.order, ['t3', 't1', 't2']);
      break;
    case 'UserScrollDown': n.scrollTop = 2; break;
    case 'FocusRow': if (!s.searchFsm.query) n.focus = e.tk; break;
    case 'Blur': n.focus = 'NONE'; break;
    case 'FocusAgentTab': n.focus = 'agentBtn'; break;
    case 'SearchStart':
      n.searchFsm = reduceSearchScroll(s.searchFsm, {{ type: 'search-start', query: 'q', scrollTop: s.scrollTop }});
      n.searchFsm = reduceSearchScroll(n.searchFsm, {{ type: 'search-input', query: 'q' }});
      n.scrollTop = 0;
      break;
    case 'SearchClear':
      if (s.searchFsm.query) {{
        n.searchFsm = reduceSearchScroll(s.searchFsm, {{ type: 'search-clear' }});
        n.scrollTop = n.searchFsm.preSearchTop;
      }}
      break;
    case 'LoadMoreClick': n.olderLoaded = true; break;
    case 'LoadAllGroup':
      n.archivedLeak = filterExtraGroupRows(s.groupRows, {{ showArchived: s.showArchived }})
        .some((r) => !s.showArchived && r.archived_at);
      break;
    case 'ToggleShowArchived':
      n.showArchived = !s.showArchived;
      n.archivedLeak = filterExtraGroupRows(s.groupRows, {{ showArchived: n.showArchived }})
        .some((r) => !n.showArchived && r.archived_at);
      break;
    case 'TouchDragNoClick': n.suppressUntil = 1400; n.now = 1000; break;
    case 'Timer400ms': if (s.suppressUntil) n.now = s.suppressUntil + 1; break;
    case 'NextRealClick':
      n.lastClickDelivered = !isClickSuppressed(s.suppressUntil, s.now);
      n.suppressUntil = 0;
      break;
    case 'TitleUpdated': n.titleSynced = true; break;
    case 'AgentStatusChange': break;
  }}
  return n;
}}
function d3OldStep(s, e) {{
  const n = {{ ...s }};
  switch (e.type) {{
    case 'BgSettle': n.order = ['t3', 't1', 't2']; if (s.scrollTop > 0) n.scrollTop = Math.min(8, n.scrollTop + 1); break;
    case 'UserScrollDown': n.scrollTop = 2; break;
    case 'FocusRow': if (!s.searchFsm.query) n.focus = e.tk; break;
    case 'Blur': n.focus = 'NONE'; break;
    case 'FocusAgentTab': n.focus = 'agentBtn'; break;
    case 'SearchStart':
      n.searchFsm = {{ query: 'q', preSearchTop: s.scrollTop }}; n.scrollTop = 0; break;
    case 'SearchClear': n.searchFsm = {{ query: '', preSearchTop: s.searchFsm.preSearchTop }}; break;
    case 'LoadMoreClick': break;
    case 'LoadAllGroup': n.archivedLeak = !s.showArchived; n.manualOrder = false; break;
    case 'ToggleShowArchived': n.showArchived = !s.showArchived; break;
    case 'TouchDragNoClick': n.suppressUntil = 1e15; break;
    case 'Timer400ms': break;
    case 'NextRealClick': n.lastClickDelivered = !s.suppressUntil; n.suppressUntil = 0; break;
    case 'TitleUpdated': n.titleSynced = false; break;
    case 'AgentStatusChange': n.agentBarDom ^= 1; if (n.focus === 'agentBtn') n.focus = 'NONE'; break;
  }}
  return n;
}}
const d3Invariants = [
  {{ id: 'INV-S1', check: (p, e, n) =>
    (e.type === 'BgSettle' || e.type === 'AgentStatusChange')
      ? JSON.stringify(n.order) === JSON.stringify(p.order) &&
        n.scrollTop === p.scrollTop && n.focus === p.focus && n.agentBarDom === p.agentBarDom : true }},
  {{ id: 'INV-S2', check: (p, e, n) =>
    e.type === 'SearchClear' && p.searchFsm.query ? n.scrollTop === p.searchFsm.preSearchTop : true }},
  {{ id: 'INV-S3', check: (p, e, n) =>
    e.type === 'LoadMoreClick' && !p.olderLoaded ? n.olderLoaded && n.scrollTop === p.scrollTop : true }},
  {{ id: 'INV-S4', check: (p, e, n) => !n.archivedLeak && n.manualOrder }},
  {{ id: 'INV-S5', check: (p, e, n) =>
    e.type === 'NextRealClick' && (!p.suppressUntil || p.now > p.suppressUntil) ? n.lastClickDelivered : true }},
  {{ id: 'INV-S6', check: (p, e, n) => e.type === 'TitleUpdated' ? n.titleSynced : true }},
];

const results = {{
  d1New: bfs({{ name: 'D1-NEW', keyOf: (s) => JSON.stringify([s.fsm.mode, s.fsm.lastGesture, s.top, s.extraMax, s.longCollapsed, s.view, s.savedA, s.savedB]), initial: d1Initial, events: () => D1_EVENTS, step: d1NewStep, invariants: d1Invariants }}),
  d1Old: bfs({{ name: 'D1-OLD', initial: d1Initial, events: () => D1_EVENTS, step: d1OldStep, invariants: d1Invariants }}),
  d2New: bfs({{ name: 'D2-NEW', initial: d2Initial, events: () => D2_EVENTS, step: d2NewStep, invariants: d2Invariants }}),
  d2Old: bfs({{ name: 'D2-OLD', initial: d2Initial, events: () => D2_EVENTS, step: d2OldStep, invariants: d2OldInvariants }}),
  d3New: bfs({{ name: 'D3-NEW', initial: d3Initial, events: () => D3_EVENTS, step: d3NewStep, invariants: d3Invariants }}),
  d3Old: bfs({{ name: 'D3-OLD', initial: d3Initial, events: () => D3_EVENTS, step: d3OldStep, invariants: d3Invariants }}),
}};
process.stdout.write(JSON.stringify(results));
"""


def test_formal_bfs_scroll_stream_sidebar_zero_violations() -> None:
    out = _run_node(BFS_HARNESS)
    for dom in ("d1New", "d2New", "d3New"):
        res = out[dom]
        assert res["truncated"] is False, res
        assert res["states"] > 0
        assert res["violatingTransitions"] == 0, res
    for dom in ("d1Old", "d2Old", "d3Old"):
        assert out[dom]["violatingTransitions"] > 0, out[dom]
    total_new_states = sum(out[k]["states"] for k in ("d1New", "d2New", "d3New"))
    assert total_new_states >= 4000


def test_smart_scroll_controller_gesture_and_resize_contracts() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        f"import {{ PINNED, READING, DRAGGING }} from '{_STATIC}scroll_state.js';\n"
        "const parent = new FakeEl();\n"
        "const feed = parent.appendChild(new FakeEl());\n"
        "feed.clientHeight = 400;\n"
        "feed.scrollHeight = 2000;\n"
        "let top = 0;\n"
        "Object.defineProperty(feed, 'scrollTop', {\n"
        "  get: () => top,\n"
        "  set: (v) => { top = Math.max(0, Math.min(v, feed.scrollHeight - feed.clientHeight)); },\n"
        "});\n"
        "const sc = new SmartScrollController(fakeDoc, feed);\n"
        "sc.scrollToBottom();\n"
        "// 1. Wheel-up by 10px (inside old 80px zone) immediately unpins and shows pill.\n"
        "feed.listeners.wheel({ deltaY: -10 });\n"
        "top = 1590;\n"
        "feed.listeners.scroll();\n"
        "const unpinned = { mode: sc.mode, pill: !sc.pill.className.includes('hidden') };\n"
        "// 2. Streaming delta grows scrollHeight: never snaps back while READING.\n"
        "feed.scrollHeight = 2400;\n"
        "sc.follow();\n"
        "const afterDeltaTop = top;\n"
        "// 3. Viewport shrink while READING keeps scrollTop untouched; while PINNED glues to bottom.\n"
        "feed.clientHeight = 300;\n"
        "sc.onViewportResize();\n"
        "const readingResizeTop = top;\n"
        "sc.scrollToBottom();\n"
        "feed.clientHeight = 250;\n"
        "sc.onViewportResize();\n"
        "const pinnedResizeDist = feed.scrollHeight - feed.clientHeight - top;\n"
        "// 4. Scrollbar drag sets DRAGGING, release far from bottom sets READING.\n"
        "feed.getBoundingClientRect = () => ({ top: 0, bottom: 250, left: 0, right: 600 });\n"
        "feed.listeners.pointerdown({ pointerType: 'mouse', button: 0, clientX: 595 });\n"
        "const dragMode = sc.mode;\n"
        "top = 800;\n"
        "sc.applyAction({ type: 'drag-end', dist: sc.distanceFromBottom() });\n"
        "const afterDragMode = sc.mode;\n"
        "// 5. Restore saved reading offset preserves READING + pill.\n"
        "sc.restore(1234);\n"
        "const restored = { top, mode: sc.mode, pill: !sc.pill.className.includes('hidden') };\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unpinned, afterDeltaTop, readingResizeTop, pinnedResizeDist,\n"
        "  dragMode, afterDragMode, restored,\n"
        "}));"
    )
    assert out["unpinned"] == {"mode": "READING", "pill": True}
    assert out["afterDeltaTop"] == 1590
    assert out["readingResizeTop"] == 1590
    assert out["pinnedResizeDist"] == 0
    assert out["dragMode"] == "DRAGGING"
    assert out["afterDragMode"] == "READING"
    assert out["restored"] == {"top": 1234, "mode": "READING", "pill": True}


def test_sidebar_model_stable_order_archived_cache_and_pagination() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "const mk = (k, updated, extra = {}) => ({\n"
        "  thread_key: k, title: k, source: 'web', updated_at: updated, archived_at: null, ...extra,\n"
        "});\n"
        "model.setThreads([mk('t1', '2026-04-03'), mk('t2', '2026-04-02'), mk('t3', '2026-04-01')]);\n"
        "// Background settle bumps t3 updated_at: visual order stays t1, t2, t3.\n"
        "model.setThreads([mk('t3', '2026-04-04'), mk('t1', '2026-04-03'), mk('t2', '2026-04-02')]);\n"
        "const frozen = model.filtered('').map((t) => t.thread_key);\n"
        "// Extra group rows with archived_at do not leak when showArchived=false.\n"
        "model.setThreads([], '', [{ group_id: 'g1', name: 'G', collapsed: false, sort_order: 0, thread_count: 2 }]);\n"
        "model.mergeGroupThreads('g1', [\n"
        "  mk('g1a', '2026-04-02', { group_id: 'g1' }),\n"
        "  mk('g1b', '2026-04-01', { group_id: 'g1', archived_at: '2026-04-01' }),\n"
        "]);\n"
        "model.setThreads([mk('t1', '2026-04-03')], '', [\n"
        "  { group_id: 'g1', name: 'G', collapsed: false, sort_order: 0, thread_count: 2 },\n"
        "]);\n"
        "const flatKeys = model.filtered('').map((t) => t.thread_key);\n"
        "// Pagination appends older ungrouped rows without reordering existing ones.\n"
        "model.appendUngroupedThreads([mk('t50', '2026-03-01'), mk('t1', '2026-04-03')]);\n"
        "const afterPage = model.filtered('').map((t) => t.thread_key);\n"
        "process.stdout.write(JSON.stringify({ frozen, flatKeys, afterPage }));"
    )
    assert out["frozen"] == ["t1", "t2", "t3"]
    assert out["flatKeys"] == ["t1"]
    assert out["afterPage"] == ["t1", "t50"]


def test_agent_bar_reuses_tab_buttons_and_sidebar_click_expires() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ SidebarView, ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.load({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'main', status: 'running', session_id: 's1' },\n"
        "  { specialist: 'coder', status: 'idle', session_id: 's2' },\n"
        "] });\n"
        "const coderBtn = host.children[1];\n"
        "coderBtn.focus();\n"
        "bar.applyEvent({ kind: 'final', specialist: 'main', session_id: 's1', payload: {} });\n"
        "const sameNode = host.children[1] === coderBtn;\n"
        "const focusKept = fakeDoc.activeElement === coderBtn;\n"
        "// Click suppressor expiry\n"
        "const clicks = [];\n"
        "let captured = null;\n"
        "const doc = {\n"
        "  addEventListener: (t, fn) => { if (t === 'click') captured = fn; },\n"
        "  removeEventListener: (t, fn) => { if (t === 'click' && captured === fn) captured = null; },\n"
        "};\n"
        "const sb = new SidebarView(doc, new ThreadListModel());\n"
        "sb.suppressNextClick();\n"
        "let swallowedEarly = false;\n"
        "captured({ preventDefault() { swallowedEarly = true; }, stopPropagation() {} });\n"
        "sb.suppressNextClick();\n"
        "sb.suppressClickUntil = Date.now() - 10;\n"
        "let swallowedLate = false;\n"
        "captured({ preventDefault() { swallowedLate = true; }, stopPropagation() {} });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sameNode, focusKept, swallowedEarly, swallowedLate, cleanedUp: captured === null,\n"
        "}));"
    )
    assert out["sameNode"] is True
    assert out["focusKept"] is True
    assert out["swallowedEarly"] is True
    assert out["swallowedLate"] is False
    assert out["cleanedUp"] is True


def test_navigator_reclick_guard_and_ungrouped_cursor_url() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "let opens = 0;\n"
        "const model = { select() {}, titleFor: () => 'x', byKey: new Map(), sourceFilter: '', showArchived: false };\n"
        "const nav = new ThreadNavigator('web:1', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer() {} },\n"
        "  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', inner: {}, reset() {} },\n"
        "  session: { threadKey: '', open(tk) { this.threadKey = tk; opens++; } },\n"
        "  composer: { activateThread() {} },\n"
        "  palette: { isOpen: () => false },\n"
        "  setMobilePage() {},\n"
        "});\n"
        "globalThis.history = { replaceState() {} };\n"
        "nav.open('web:1');\n"
        "nav.open('web:1');\n"
        "const url = nav.threadsUrl('', { ungroupedAfter: '2026-04-01T00:00:00Z' });\n"
        "process.stdout.write(JSON.stringify({ opens, url }));"
    )
    assert out["opens"] == 1
    assert "ungrouped_after=2026-04-01T00%3A00%3A00Z" in out["url"]


@pytest.mark.asyncio
async def test_ledger_ungrouped_cursor_pagination(tmp_path) -> None:
    ledger = NikaLedger(tmp_path / "ledger.db")
    try:
        for i in range(65):
            await ledger.accept_ingress(
                IngressEnvelope(
                    f"ev-u{i:02d}",
                    "web",
                    f"web:u{i:02d}",
                    f"prompt {i}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
        await ledger.archive_thread("web:u10")
        page1, _ = await ledger.list_sidebar_payload(limit=50)
        assert len(page1) == 50
        tail = page1[-1]
        oldest = f"{tail.updated_at}|{tail.thread_key}"
        page2, _ = await ledger.list_sidebar_payload(
            limit=50, ungrouped_after=oldest
        )
        keys1 = {t.thread_key for t in page1}
        keys2 = {t.thread_key for t in page2}
        assert not (keys1 & keys2)
        assert "web:u10" not in (keys1 | keys2)
        assert len(keys1 | keys2) == 64
        archived_page, _ = await ledger.list_sidebar_payload(
            include_archived=True, limit=200
        )
        assert "web:u10" in {t.thread_key for t in archived_page}
    finally:
        await ledger.close()


def _png_bytes(w: int, h: int) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_probe_image_dimensions_headers() -> None:
    assert probe_image_dimensions(_png_bytes(300, 600)) == (300, 600)
    gif = base64.b64decode("R0lGODlhEAAQAIAAAAAAAP///yH5BAEAAAAALAAAAAAQABAAAAIgjI8JADs=")
    assert probe_image_dimensions(gif) == (16, 16)
    # Minimal JPEG SOF0 header: 8x12
    jpeg = (
        b"\xff\xd8\xff\xc0\x00\x11\x08"
        + struct.pack(">HH", 12, 8)
        + b"\x01\x01\x11\x00\xff\xd9"
    )
    assert probe_image_dimensions(jpeg) == (8, 12)
    vp8x = (
        b"RIFF\x16\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00"
        + (299).to_bytes(3, "little")
        + (599).to_bytes(3, "little")
    )
    assert probe_image_dimensions(vp8x) == (300, 600)
    assert probe_image_dimensions(b"not an image") is None
    assert probe_image_dimensions(b"\x89PNG\r\n\x1a\n") is None


def test_search_clear_restore_survives_server_debounce_gap() -> None:
    out = _run_node(
        f"import {{ reduceSearchScroll, canApplySearchRestore }} from '{_STATIC}sidebar_state.js';\n"
        "let s = reduceSearchScroll({ query: '', preSearchTop: 0 }, {\n"
        "  type: 'search-start', query: 'sess', scrollTop: 1800,\n"
        "});\n"
        "s = reduceSearchScroll(s, { type: 'search-clear' });\n"
        "// Synchronous clear render still has only 1 filtered row (maxTop=0, scrollTop=0).\n"
        "const appliedEarly = canApplySearchRestore({\n"
        "  pendingRestore: s.pendingRestore, query: '', scrollTop: 0, targetTop: 1800, maxTop: 0,\n"
        "});\n"
        "// Server refresh later restores full list (maxTop=4000, scrollTop=1800).\n"
        "const appliedLate = canApplySearchRestore({\n"
        "  pendingRestore: s.pendingRestore, query: '', scrollTop: 1800, targetTop: 1800, maxTop: 4000,\n"
        "});\n"
        "s = reduceSearchScroll(s, { type: 'restored' });\n"
        "process.stdout.write(JSON.stringify({ appliedEarly, appliedLate, pendingAfter: s.pendingRestore }));"
    )
    assert out == {"appliedEarly": False, "appliedLate": True, "pendingAfter": False}


def test_agent_bar_reclick_active_tab_is_noop() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "let focusCalls = 0;\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() { focusCalls++; } });\n"
        "bar.load({ focus_specialist: 'main', agents: [{ specialist: 'main', status: 'idle', session_id: 's1' }] });\n"
        "const before = focusCalls;\n"
        "await bar.switchTo('main');\n"
        "process.stdout.write(JSON.stringify({ before, after: focusCalls }));"
    )
    assert out["before"] == 1
    assert out["after"] == 1


def test_tool_error_autoreveal_uses_anchor_preservation() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const steps = new TurnSteps(fakeDoc);\n"
        "let preserved = 0;\n"
        "steps.onPreserveAnchor = (fn) => { preserved++; fn(); };\n"
        "steps.record({ step: 1, status: 'running', tools: [{ name: 'bash', done: false }] });\n"
        "const beforeErr = preserved;\n"
        "steps.record({ step: 1, status: 'done', tools: [{ name: 'bash', done: true, is_error: true, output: 'boom' }] });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  beforeErr, afterErr: preserved, open: !steps.isCollapsed(),\n"
        "}));"
    )
    assert out["beforeErr"] == 1
    assert out["afterErr"] == 2
    assert out["open"] is True


def test_sidebar_refresh_retains_loaded_ungrouped_pages() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "const mk = (i) => ({\n"
        "  thread_key: 'web:s' + String(i).padStart(3, '0'),\n"
        "  updated_at: '2026-04-01T00:' + String(i % 60).padStart(2, '0') + ':00Z',\n"
        "});\n"
        "const first = Array.from({ length: 50 }, (_, k) => mk(92 - k));\n"
        "model.setThreads(first, '', []);\n"
        "model.hasMoreUngrouped = true;\n"
        "model.appendUngroupedThreads(Array.from({ length: 42 }, (_, k) => mk(42 - k)));\n"
        "const loadedCount = model.threads.length;\n"
        "const oldestLoaded = model.stableOrder[model.stableOrder.length - 1];\n"
        "// Background settle refresh brings only the first 50 rows again.\n"
        "model.setThreads([...first], '', []);\n"
        "const afterRefresh = model.threads.length;\n"
        "const oldestAfterRefresh = model.stableOrder[model.stableOrder.length - 1];\n"
        "// Switching source filter clears paginated tail cache.\n"
        "model.setSource('feishu');\n"
        "const tailClearedOnSource = model.extraUngroupedThreads.size === 0;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  loadedCount, oldestLoaded, afterRefresh, oldestAfterRefresh, tailClearedOnSource,\n"
        "}));"
    )
    assert out["loadedCount"] == 92
    assert out["oldestLoaded"] == "web:s001"
    assert out["afterRefresh"] == 92
    assert out["oldestAfterRefresh"] == "web:s001"
    assert out["tailClearedOnSource"] is True


@pytest.mark.asyncio
async def test_ledger_ungrouped_cursor_identical_timestamps(tmp_path) -> None:
    import sqlite3

    db_file = tmp_path / "dup_cursor.db"
    conn = sqlite3.connect(str(db_file))
    from nika.storage.db import SCHEMA_SQL, SCHEMA_VERSION

    conn.executescript(SCHEMA_SQL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    shared = "2025-12-01T12:00:00+00:00"
    for i in range(70):
        ts = f"2026-12-01T12:{i:02d}:00+00:00" if i < 35 else shared
        conn.execute(
            "INSERT INTO threads(thread_key, source, updated_at) VALUES (?,?,?)",
            (f"web:dup-{i:03d}", "web", ts),
        )
    conn.commit()
    conn.close()

    ledger = NikaLedger(db_file)
    try:
        expected_dups = {f"web:dup-{i:03d}" for i in range(35, 70)}
        # 1. Composite (updated_at, thread_key) cursor: zero overlap, zero skips.
        seen_composite: set[str] = set()
        cursor = ""
        for _ in range(5):
            rows, _ = await ledger.list_sidebar_payload(
                source="web",
                limit=50,
                ungrouped_after=cursor or None,
            )
            page_keys = [t.thread_key for t in rows if not t.group_id]
            assert not (seen_composite & set(page_keys))
            seen_composite.update(page_keys)
            if len(rows) < 50:
                break
            tail = rows[-1]
            cursor = f"{tail.updated_at}|{tail.thread_key}"
        assert expected_dups <= seen_composite
        assert len(seen_composite) == 70

        # 2. Legacy bare-timestamp cursor: ties at page boundary are never lost.
        seen_bare: set[str] = set()
        cursor = ""
        for _ in range(5):
            rows, _ = await ledger.list_sidebar_payload(
                source="web",
                limit=50,
                ungrouped_after=cursor or None,
            )
            new_keys = [
                t.thread_key
                for t in rows
                if not t.group_id and t.thread_key not in seen_bare
            ]
            if not new_keys:
                break
            seen_bare.update(new_keys)
            cursor = [t for t in rows if t.thread_key in new_keys][-1].updated_at
            if len(rows) < 50:
                break
        assert expected_dups <= seen_bare
        assert len(seen_bare) == 70
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_image_probe_bounded_and_off_event_loop() -> None:
    import asyncio
    import time

    crafted = b"\xff\xd8" + b"\x00" * (32 * 1024 * 1024)
    t0 = time.perf_counter()
    assert probe_image_dimensions(crafted) is None
    assert time.perf_counter() - t0 < 0.05

    ticks = 0
    stop = False

    async def ticker() -> None:
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0.005)

    tick_task = asyncio.create_task(ticker())
    try:
        await asyncio.sleep(0.02)
        before = ticks
        dims = await asyncio.to_thread(
            probe_image_dimensions, _png_bytes(640, 480) + b"\x00" * 1024
        )
        await asyncio.sleep(0.02)
        stop = True
    finally:
        stop = True
        await tick_task
    assert dims == (640, 480)
    assert ticks > before


def test_probe_image_dimensions_malformed_and_truncated_headers() -> None:
    # 7-byte JPEG with 0xFF fill bytes right up to a truncated marker length.
    assert probe_image_dimensions(b"\xff\xd8\xff\xff\xff\xff\xe0") is None
    # 0xFF fill straddling the 64 KiB probe cap must terminate cleanly.
    assert probe_image_dimensions(b"\xff\xd8" + b"\xff" * 65533 + b"\xe0") is None
    assert probe_image_dimensions(b"\xff\xd8" + b"\xff" * 65534 + b"\xe0") is None
    assert probe_image_dimensions(b"") is None
    assert probe_image_dimensions(b"plain text") is None
    assert probe_image_dimensions(b"\x89PNG\r\n\x1a\n\x00\x00") is None
    samples = [
        _png_bytes(64, 32),
        base64.b64decode("R0lGODlhEAAQAIAAAAAAAP///yH5BAEAAAAALAAAAAAQABAAAAIgjI8JADs="),
        b"\xff\xd8\xff\xc0\x00\x11\x08" + struct.pack(">HH", 12, 8) + b"\x01\x01\x11\x00\xff\xd9",
    ]
    for raw in samples:
        for cut in range(len(raw)):
            got = probe_image_dimensions(raw[:cut])
            assert got is None or (
                isinstance(got, tuple) and all(0 < dim <= 16384 for dim in got)
            )


def test_blind_hardening_scroll_stream_and_search_contracts() -> None:
    out = _run_node(
        f"import {{ READING, PINNED, transitionScroll, shouldAutoCollapse }} from '{_STATIC}scroll_state.js';\n"
        f"import {{ initialBlockState, transitionBlock }} from '{_STATIC}stream_state.js';\n"
        f"import {{ canApplySearchRestore }} from '{_STATIC}sidebar_state.js';\n"
        "const prog = transitionScroll(\n"
        "  { mode: READING, pillVisible: true, lastGesture: 'UP' },\n"
        "  { type: 'scroll', dist: 10, deltaTop: 100 },\n"
        ");\n"
        "const userDown = transitionScroll(\n"
        "  { mode: READING, pillVisible: true, lastGesture: 'DOWN' },\n"
        "  { type: 'scroll', dist: 10, deltaTop: 100 },\n"
        ");\n"
        "const collapseBeforeIo = shouldAutoCollapse({ isLong: true, streaming: false, expanded: false });\n"
        "const collapseOffscreen = shouldAutoCollapse({ isLong: true, streaming: false, expanded: false, intersecting: false });\n"
        "let sealedBusy = transitionBlock(initialBlockState(true), { type: 'delta', busy: true, inPlace: false });\n"
        "sealedBusy = transitionBlock(sealedBusy, { type: 'seal', busy: true });\n"
        "const releasedSealed = transitionBlock(sealedBusy, { type: 'release' });\n"
        "const reReleased = transitionBlock(releasedSealed, { type: 'release' });\n"
        "let unsealedBusy = transitionBlock(initialBlockState(true), { type: 'delta', busy: true, inPlace: false });\n"
        "const releasedUnsealed = transitionBlock(unsealedBusy, { type: 'release' });\n"
        "const partialClamp = canApplySearchRestore({\n"
        "  pendingRestore: true, query: '', scrollTop: 400, targetTop: 1800, maxTop: 400,\n"
        "  targetHeight: 4600, scrollHeight: 1000, loading: false,\n"
        "});\n"
        "const fullClamp = canApplySearchRestore({\n"
        "  pendingRestore: true, query: '', scrollTop: 400, targetTop: 1800, maxTop: 400,\n"
        "  targetHeight: 1000, scrollHeight: 1000, loading: false,\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  progMode: prog.mode, userDownMode: userDown.mode,\n"
        "  collapseBeforeIo, collapseOffscreen,\n"
        "  releasedPhase: releasedSealed.phase, releasedSealed: releasedSealed.sealed,\n"
        "  releasedEpoch: releasedSealed.domEpoch, reReleasedEpoch: reReleased.domEpoch,\n"
        "  unsealedPhase: releasedUnsealed.phase, unsealedEpoch: releasedUnsealed.domEpoch,\n"
        "  partialClamp, fullClamp,\n"
        "}));"
    )
    assert out["progMode"] == "READING"
    assert out["userDownMode"] == "PINNED"
    assert out["collapseBeforeIo"] is False
    assert out["collapseOffscreen"] is True
    assert out["releasedPhase"] == "SEALED"
    assert out["releasedSealed"] is True
    assert out["releasedEpoch"] == 1
    assert out["reReleasedEpoch"] == 1
    assert out["unsealedPhase"] == "STREAMING"
    assert out["unsealedEpoch"] == 1
    assert out["partialClamp"] is False
    assert out["fullClamp"] is True


def test_smart_scroll_delayed_programmatic_event_stays_reading() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "let scrollHandler = null;\n"
        "let rafCb = null;\n"
        "const parent = new FakeEl('div');\n"
        "const feed = new FakeEl('main');\n"
        "feed.parentNode = parent;\n"
        "feed.clientHeight = 400;\n"
        "feed.scrollHeight = 1200;\n"
        "feed.scrollTop = 790; // dist = 10 <= REPIN_PX\n"
        "feed.addEventListener = (t, fn) => { if (t === 'scroll') scrollHandler = fn; };\n"
        "const doc = {\n"
        "  createElement: (t) => new FakeEl(t),\n"
        "  defaultView: { requestAnimationFrame: (fn) => { rafCb = fn; return 1; }, cancelAnimationFrame() {}, addEventListener() {} },\n"
        "  addEventListener() {},\n"
        "};\n"
        "const sc = new SmartScrollController(doc, feed);\n"
        "sc.state = { mode: 'READING', pillVisible: true, lastGesture: 'UP' };\n"
        "sc.lastTop = 790;\n"
        "// Image above viewport grows height by 100 and compensates scrollTop += 100.\n"
        "feed.scrollHeight = 1300;\n"
        "sc.compensateDelta(100); // scrollTop becomes 890, dist stays 10\n"
        "// rAF clears _programmatic BEFORE the async scroll event is delivered.\n"
        "rafCb?.();\n"
        "scrollHandler();\n"
        "process.stdout.write(JSON.stringify({ mode: sc.mode, top: feed.scrollTop }));"
    )
    assert out["mode"] == "READING"
    assert out["top"] == 890
