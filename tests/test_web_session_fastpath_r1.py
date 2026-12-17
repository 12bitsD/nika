"""Round-1 independent review regressions for PR #168 (F-B1..B5, F-P1..P3)."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_fb1_sync_skips_sse_delivered_events_at_same_watermark() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 100 }],\n"
        "  [{ seq: 100, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'hi', status: 'running' } }],\n"
        "  {},\n"
        ");\n"
        "// SSE delivers 101..102 before /history/sync (also at 102) resolves.\n"
        "feed.applyEvent({ seq: 101, task_id: 't1', kind: 'text_delta', payload: { delta: 'Hello ' } });\n"
        "feed.applyEvent({ seq: 102, task_id: 't1', kind: 'text_delta', payload: { delta: 'world' } });\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 102,\n"
        "  turns: [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 102 }],\n"
        "  events: [{ seq: 102, task_id: 't1', kind: 'text_delta', payload: { delta: 'Hello world' } }],\n"
        "  replace_events: {},\n"
        "}, { baseSeq: 100, appliedFloor: 102 });\n"
        "process.stdout.write(JSON.stringify({ text: feed.turns.get('t1').composeText() }));"
    )
    assert out["text"] == "Hello world"


def test_fb1_sync_merges_partially_overlapping_compacted_delta() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 100 }],\n"
        "  [{ seq: 100, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'hi', status: 'running' } }],\n"
        "  {},\n"
        ");\n"
        "feed.applyEvent({ seq: 101, task_id: 't1', kind: 'text_delta', payload: { delta: 'Hello ' } });\n"
        "// Sync compacted 101..102 into a single frame at seq=102 while SSE only got 101.\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 102,\n"
        "  turns: [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 102 }],\n"
        "  events: [{ seq: 102, task_id: 't1', kind: 'text_delta', payload: { delta: 'Hello world' } }],\n"
        "  replace_events: {},\n"
        "}, { baseSeq: 100, appliedFloor: 101 });\n"
        "process.stdout.write(JSON.stringify({ text: feed.turns.get('t1').composeText() }));"
    )
    assert out["text"] == "Hello world"


def test_fb2_replace_events_keeps_newer_live_tail_and_silences_replay() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let settledCalls = 0;\n"
        "const feed = makeFeedView(FeedView, { onSettled: () => { settledCalls++; } });\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 100 }],\n"
        "  [{ seq: 100, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'hi', status: 'running' } }],\n"
        "  {},\n"
        ");\n"
        "// Live SSE advanced past the sync watermark (turn reopened / still streaming).\n"
        "feed.applyEvent({ seq: 115, task_id: 't1', kind: 'state_sync', payload: { state: 'running' } });\n"
        "feed.applyEvent({ seq: 116, task_id: 't1', kind: 'text_delta', payload: { delta: 'live-tail' } });\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 110,\n"
        "  turns: [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'hi', first_seq: 1, last_seq: 110 }],\n"
        "  events: [],\n"
        "  replace_events: {\n"
        "    t1: [\n"
        "      { seq: 90, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'hi', status: 'queued' } },\n"
        "      { seq: 110, task_id: 't1', kind: 'final', payload: { text: 'old-final' } },\n"
        "    ],\n"
        "  },\n"
        "}, { baseSeq: 100, appliedFloor: 116 });\n"
        "const view = feed.turns.get('t1');\n"
        "// Second turn without newer SSE: replace_events applies silently.\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 130,\n"
        "  turns: [{ task_id: 't2', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q2', first_seq: 120, last_seq: 130 }],\n"
        "  events: [],\n"
        "  replace_events: {\n"
        "    t2: [\n"
        "      { seq: 120, task_id: 't2', kind: 'task_started', payload: { kind: 'ingress', prompt: 'q2', status: 'queued' } },\n"
        "      { seq: 125, task_id: 't2', kind: 'state_sync', payload: { state: 'stopped' } },\n"
        "      { seq: 130, task_id: 't2', kind: 'final', payload: { text: 'done-2' } },\n"
        "    ],\n"
        "  },\n"
        "}, { baseSeq: 116, appliedFloor: 116 });\n"
        "const sysTexts = feed.sysLines.map((e) => e.textContent);\n"
        "const sysBefore = feed.sysLines.length;\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 130, turns: [], events: [],\n"
        "  replace_events: { t2: [\n"
        "    { seq: 120, task_id: 't2', kind: 'task_started', payload: { kind: 'ingress', prompt: 'q2', status: 'queued' } },\n"
        "    { seq: 125, task_id: 't2', kind: 'state_sync', payload: { state: 'stopped' } },\n"
        "    { seq: 130, task_id: 't2', kind: 'final', payload: { text: 'done-2' } },\n"
        "  ] },\n"
        "}, { baseSeq: 130, appliedFloor: 130 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  text: view.composeText(),\n"
        "  terminal: view.terminal,\n"
        "  sysTexts,\n"
        "  duplicateBanners: feed.sysLines.length - sysBefore,\n"
        "  settledCalls,\n"
        "  t2Text: feed.turns.get('t2').composeText(),\n"
        "}));"
    )
    assert "live-tail" in out["text"]
    assert out["terminal"] is False
    assert not any("排队" in t or "running ·" in t for t in out["sysTexts"])
    assert out["duplicateBanners"] == 0
    assert out["settledCalls"] == 0
    assert "done-2" in out["t2Text"]


def test_fb3_snapshot_advances_on_unchanged_bounds_turns_and_tracks_live_sse() -> None:
    out = _run_node(
        f"import {{ mergeSyncIntoSnapshot }} from '{_STATIC}session_cache.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const prev = {\n"
        "  threadKey: 'web:a', threadEpoch: '1:ep', latestSeq: 100, taskRev: 2,\n"
        "  turns: Array.from({ length: 40 }, (_, i) => ({ task_id: 't' + i, first_seq: i + 1, last_seq: i + 1, status: 'done' })),\n"
        "  events: [], oldestOrdinal: 0, totalTurns: 40,\n"
        "};\n"
        "const unchanged = mergeSyncIntoSnapshot(prev, { unchanged: true, thread_epoch: '1:ep', latest_seq: 140, task_rev: 7, last_read_seq: 139 });\n"
        "const many = mergeSyncIntoSnapshot(prev, {\n"
        "  thread_epoch: '1:ep', latest_seq: 160, task_rev: 8,\n"
        "  turns: Array.from({ length: 15 }, (_, i) => ({ task_id: 'n' + i, first_seq: 141 + i, last_seq: 141 + i, status: 'done' })),\n"
        "  events: [],\n"
        "});\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:a', { ...prev, turns: [{ task_id: 't39', first_seq: 40, last_seq: 100, status: 'running' }] });\n"
        "let src = null;\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({ unchanged: true, thread_epoch: '1:ep', latest_seq: 100, task_rev: 2 }) }),\n"
        "  eventSourceFactory: () => { src = { close() {} }; return src; },\n"
        "});\n"
        "await session.open('web:a', { onSnapshot() {}, onSyncUnchanged() {}, onConnState() {}, onEvent() {} });\n"
        "src.onmessage({ data: JSON.stringify({ seq: 105, task_id: 't39', kind: 'text_delta', payload: { delta: 'tail' } }) });\n"
        "const mem = cache.getMemory('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unchangedSeq: unchanged.latestSeq,\n"
        "  unchangedRev: unchanged.taskRev,\n"
        "  boundedLen: many.turns.length,\n"
        "  boundedLast: many.turns[many.turns.length - 1].task_id,\n"
        "  liveSeq: mem.latestSeq,\n"
        "  liveEvents: mem.events.length,\n"
        "}));"
    )
    assert out["unchangedSeq"] == 140
    assert out["unchangedRev"] == 7
    assert out["boundedLen"] <= 40
    assert out["boundedLast"] == "n14"
    assert out["liveSeq"] == 105
    assert out["liveEvents"] >= 1


def test_fb4_sync_delta_places_new_text_only_turn_into_dom() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([], [], {});\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 20,\n"
        "  turns: [{ task_id: 't_new', kind: 'ingress', specialist: 'main', status: 'queued', prompt: 'hello', first_seq: 19, last_seq: 20 }],\n"
        "  events: [],\n"
        "  replace_events: {},\n"
        "}, { baseSeq: 10, appliedFloor: 10 });\n"
        "const view = feed.turns.get('t_new');\n"
        "process.stdout.write(JSON.stringify({ placed: Boolean(view?.placed), inDom: feed.inner.children.includes(view?.root) }));"
    )
    assert out["placed"] is True
    assert out["inDom"] is True


def test_fb5_cached_open_renders_snapshot_without_prior_reset() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "globalThis.history = { replaceState() {} };\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:b', {\n"
        "  threadKey: 'web:b', threadEpoch: '1:ep-b', latestSeq: 50, taskRev: 1,\n"
        "  turns: [{ task_id: 'tb', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'cached-q', first_seq: 1, last_seq: 50 }],\n"
        "  events: [{ seq: 50, task_id: 'tb', kind: 'final', payload: { text: 'cached-a' } }],\n"
        "  oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "const feed = makeFeedView(FeedView);\n"
        "let resets = 0;\n"
        "const origReset = feed.reset.bind(feed);\n"
        "feed.reset = () => { resets++; return origReset(); };\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({ unchanged: true, thread_epoch: '1:ep-b', latest_seq: 50 }) }),\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, feed, session, threadStore,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  sidebar: { renderContainer() {}, applyHistory() {}, setThreadActivity() {}, updateThreadTitle() {} },\n"
        "  composer: { activateThread() {}, drafts: { saved: new Map(), failed: new Map() } },\n"
        "  palette: { close() {} },\n"
        "});\n"
        "const p = nav.open('web:b');\n"
        "const renderedImmediately = feed.turns.has('tb');\n"
        "await p;\n"
        "process.stdout.write(JSON.stringify({ resets, renderedImmediately }));"
    )
    assert out["resets"] == 0
    assert out["renderedImmediately"] is True


def test_fp1_lazy_hydration_uses_io_only_real_heights_and_single_anchor_compensation() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ snapshotFromHistory }} from '{_STATIC}session_cache.js';\n"
        "const observers = [];\n"
        "const idleCallbacks = [];\n"
        "globalThis.requestIdleCallback = (fn) => { idleCallbacks.push(fn); return idleCallbacks.length; };\n"
        "globalThis.cancelIdleCallback = () => {};\n"
        "globalThis.IntersectionObserver = class {\n"
        "  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.els = new Set(); observers.push(this); }\n"
        "  observe(el) { this.els.add(el); }\n"
        "  unobserve(el) { this.els.delete(el); }\n"
        "  disconnect() { this.els.clear(); }\n"
        "};\n"
        "const feed = makeFeedView(FeedView);\n"
        "const turns = [];\n"
        "const events = [];\n"
        "for (let i = 0; i < 30; i++) {\n"
        "  turns.push({ task_id: 't' + i, kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q' + i, first_seq: i * 10 + 1, last_seq: i * 10 + 9 });\n"
        "  events.push({ seq: i * 10 + 9, task_id: 't' + i, kind: 'final', payload: { text: 'body-' + i } });\n"
        "}\n"
        "feed.applyHistory(turns, events, { oldest_ordinal: 0, heightByTaskId: { t0: 420 } });\n"
        "for (const fn of idleCallbacks.splice(0)) fn();\n"
        "const t0 = feed.turns.get('t0');\n"
        "const stillDeferredAfterIdle = Boolean(t0.deferRender);\n"
        "const placeholder = t0.root.style.containIntrinsicSize;\n"
        "let preserveCalls = 0;\n"
        "let directCompensations = 0;\n"
        "feed.scroller = {\n"
        "  pinned: false,\n"
        "  preserveAnchor(fn) { preserveCalls++; fn(); },\n"
        "  compensateDelta() { directCompensations++; },\n"
        "  captureAnchor: () => null,\n"
        "};\n"
        "feed._hydrateTurn(t0);\n"
        "const snap = snapshotFromHistory('web:a', { thread_epoch: '1:e', latest_seq: 300, turns, events }, 0);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  margin: observers[0]?.opts?.rootMargin || '',\n"
        "  stillDeferredAfterIdle,\n"
        "  placeholder,\n"
        "  preserveCalls,\n"
        "  directCompensations,\n"
        "  hasHeightMap: Boolean(snap.heightByTaskId),\n"
        "  hasScrollAnchor: Boolean(snap.scrollAnchor),\n"
        "}));"
    )
    assert "600px" in out["margin"]
    assert out["stillDeferredAfterIdle"] is True
    assert "420px" in out["placeholder"]
    assert out["preserveCalls"] >= 1
    assert out["directCompensations"] == 0
    assert out["hasHeightMap"] is True
    assert out["hasScrollAnchor"] is True


def test_fp2_navigation_and_find_hydrate_deferred_turn_and_track_ordinal_progress() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "globalThis.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} };\n"
        "const feed = makeFeedView(FeedView);\n"
        "const turns = [];\n"
        "const events = [];\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  turns.push({ task_id: 't' + i, kind: 'ingress', specialist: 'main', status: 'done', prompt: 'question-' + i, first_seq: i * 10 + 1, last_seq: i * 10 + 9 });\n"
        "  events.push({ seq: i * 10 + 1, task_id: 't' + i, kind: 'task_started', payload: { kind: 'ingress', prompt: 'question-' + i } });\n"
        "  events.push({ seq: i * 10 + 9, task_id: 't' + i, kind: 'final', payload: { text: 'answer-' + i } });\n"
        "}\n"
        "feed.applyHistory(turns, events, { oldest_ordinal: 40 });\n"
        "const t0 = feed.turns.get('t0');\n"
        "const wasDeferred = Boolean(t0.deferRender);\n"
        "const nav = new PromptNavigator(fakeDoc, feed.feedEl, null, { getFeed: () => feed });\n"
        "nav.items = [{ view: t0, input: { isDispatch: false }, flashEl: t0.root }];\n"
        "nav.jumpTo(0);\n"
        "const hydratedAfterJump = !t0.deferRender;\n"
        "process.stdout.write(JSON.stringify({ wasDeferred, hydratedAfterJump }));"
    )
    assert out["wasDeferred"] is True
    assert out["hydratedAfterJump"] is True


def test_fp3_load_earlier_drops_late_json_after_thread_switch() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "let resolveJson = null;\n"
        "let applied = 0;\n"
        "const feed = {\n"
        "  turns: new Map([['t_old', { key: 't_old', firstSeq: 10 }]]),\n"
        "  historyMeta: { oldest_ordinal: 120 },\n"
        "  scroller: { captureAnchor: () => null },\n"
        "  applyHistory() { applied++; },\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  api: async () => ({ ok: true, json: () => new Promise((r) => { resolveJson = r; }) }),\n"
        "  feed,\n"
        "});\n"
        "const p = nav.loadEarlier('t_old');\n"
        "await Promise.resolve();\n"
        "nav.curThread = 'web:b';\n"
        "resolveJson({ turns: [{ task_id: 'from_a' }], events: [], oldest_ordinal: 80 });\n"
        "await p;\n"
        "process.stdout.write(JSON.stringify({ applied }));"
    )
    assert out["applied"] == 0


def test_fp3_sse_reconnect_revalidates_thread_epoch_via_sync() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:a', {\n"
        "  threadKey: 'web:a', threadEpoch: '1:old', latestSeq: 500, taskRev: 1,\n"
        "  turns: [], events: [], oldestOrdinal: 0, totalTurns: 0,\n"
        "});\n"
        "const sseUrls = [];\n"
        "const syncUrls = [];\n"
        "const sources = [];\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async (url) => {\n"
        "    syncUrls.push(url);\n"
        "    return { ok: true, json: async () => ({\n"
        "      epoch_mismatch: true, reset: true, thread_epoch: '2:new', latest_seq: 3, task_rev: 2,\n"
        "      turns: [], events: [], oldest_ordinal: 0, total_turns: 0,\n"
        "    }) };\n"
        "  },\n"
        "  eventSourceFactory: (url) => {\n"
        "    sseUrls.push(url);\n"
        "    const s = { url, close() {} };\n"
        "    sources.push(s);\n"
        "    return s;\n"
        "  },\n"
        "});\n"
        "await session.open('web:a', { onSnapshot() {}, onHistory() {}, onSyncUnchanged() {}, onConnState() {}, onEvent() {} });\n"
        "// Initial sync already rotates epoch; simulate an SSE drop later.\n"
        "cache.putMemory('web:a', { ...cache.getMemory('web:a'), threadEpoch: '2:new' });\n"
        "session._syncSnapshot.threadEpoch = '2:new';\n"
        "session.threadEpoch = '2:new';\n"
        "sources[sources.length - 1].onerror();\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "process.stdout.write(JSON.stringify({ sseUrls, syncUrls }));"
    )
    assert any("thread_epoch=" in u for u in out["sseUrls"])
    assert len(out["syncUrls"]) >= 2


def test_fp2_find_bar_uses_ordinal_progress_when_page_has_only_retired_tasks() -> None:
    out = _run_node(
        f"import {{ FindBar }} from '{_STATIC}find_bar.js';\n"
        "const feed = {\n"
        "  turns: new Map([['live_1', { key: 'live_1' }]]),\n"
        "  historyMeta: { oldest_ordinal: 80 },\n"
        "  loadMoreBtn: {},\n"
        "  oldestTurnId: () => 'live_1',\n"
        "};\n"
        "let loads = 0;\n"
        "const nav = {\n"
        "  async loadEarlier() {\n"
        "    loads++;\n"
        "    if (loads === 1) {\n"
        "      // Page 40..79 contained only deleted queued tasks: oldestTurnId unchanged,\n"
        "      // but oldest_ordinal decreased.\n"
        "      feed.historyMeta.oldest_ordinal = 40;\n"
        "    } else {\n"
        "      feed.turns.set('target_t', { key: 'target_t' });\n"
        "      feed.loadMoreBtn = null;\n"
        "    }\n"
        "  },\n"
        "};\n"
        "const fc = new FindBar(fakeDoc, { status: new FakeEl('div') }, {\n"
        "  getFeed: () => feed,\n"
        "  getNav: () => nav,\n"
        "  getAgentBar: () => null,\n"
        "  notify() {},\n"
        "});\n"
        "fc.findDomAnchor = () => null;\n"
        "fc.renderStatus = () => {};\n"
        "const view = await fc.ensureTurnLoaded({ task_id: 'target_t', kind: 'assistant' }, fc.jumpSeq);\n"
        "process.stdout.write(JSON.stringify({ found: Boolean(view), loadFailed: Boolean(fc.loadFailed), loads }));"
    )
    assert out["found"] is True
    assert out["loadFailed"] is False
    assert out["loads"] == 2
