"""Round-2 frontend review regressions (F-R2-1 .. F-R2-3) + math/ref lazy hydration."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_fr2_1_cold_start_with_global_activity_stamp_still_defers_offscreen_turns() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "globalThis.history = { replaceState() {} };\n"
        "globalThis.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} };\n"
        "const tk = 'web:cold_r2';\n"
        "const turns = [];\n"
        "const events = [];\n"
        "for (let i = 0; i < 40; i++) {\n"
        "  turns.push({ task_id: 't' + i, kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q' + i, first_seq: i * 10 + 1, last_seq: i * 10 + 9 });\n"
        "  events.push({ seq: i * 10 + 9, task_id: 't' + i, kind: 'final', payload: { text: 'body-' + i } });\n"
        "}\n"
        "const feed = makeFeedView(FeedView);\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "let resolveHistory = null;\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: () => new Promise((r) => { resolveHistory = r; }),\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "const nav = new ThreadNavigator(tk, {\n"
        "  doc: fakeDoc, feed, session, threadStore,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  sidebar: { renderContainer() {}, applyHistory() {}, setThreadActivity() {}, updateThreadTitle() {} },\n"
        "  composer: { activateThread() {}, drafts: { saved: new Map(), failed: new Map() } },\n"
        "  palette: { close() {} },\n"
        "});\n"
        "nav._openedTk = '';\n"
        "const openP = nav.open(tk);\n"
        "// Global /api/events activity_snapshot lands while /history is in flight:\n"
        "// bumps sidebar stamp + lastSseSeq=500, but no chat event in this card.\n"
        "threadStore.applySseActivity(tk, { state: 'running', running: 1, queued: 0, waiting: 0, has_waiting: false, seq: 500 }, { seq: 500 });\n"
        "resolveHistory({ ok: true, json: async () => ({ epoch: 'db1', thread_epoch: '1:e', latest_seq: 400, activity_seq: 500, turns, events, oldest_ordinal: 0, total_turns: 40 }) });\n"
        "await openP;\n"
        "const views = [...new Set(feed.turns.values())];\n"
        "const rendered = views.filter((v) => !v.deferRender).length;\n"
        "const deferred = views.filter((v) => v.deferRender).length;\n"
        "process.stdout.write(JSON.stringify({ rendered, deferred, total: views.length }));"
    )
    assert out["total"] == 40
    assert out["rendered"] <= 10, f"cold start eagerly rendered {out['rendered']} turns"
    assert out["deferred"] >= 25


def test_fr2_1_load_earlier_defers_older_prepended_turns_and_hydrates_markdown() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "globalThis.IntersectionObserver = class { observe() {} unobserve() {} disconnect() {} };\n"
        "const feed = makeFeedView(FeedView);\n"
        "const olderTurns = [];\n"
        "const olderEvents = [];\n"
        "for (let i = 0; i < 30; i++) {\n"
        "  olderTurns.push({ task_id: 'old' + i, kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q' + i, first_seq: i * 10 + 1, last_seq: i * 10 + 9 });\n"
        "  olderEvents.push({ seq: i * 10 + 9, task_id: 'old' + i, kind: 'final', payload: { text: '公式 $x^2 + y^2 = z^2$ 与 `ref` 文本 ' + i } });\n"
        "}\n"
        "feed.applyHistory(olderTurns, olderEvents, {\n"
        "  preserveScroll: true, historicalOnly: true, oldest_ordinal: 0,\n"
        "});\n"
        "const views = olderTurns.map((t) => feed.turns.get(t.task_id));\n"
        "const deferred = views.filter((v) => v.deferRender).length;\n"
        "const v0 = feed.turns.get('old0');\n"
        "feed._hydrateTurn(v0);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  deferred,\n"
        "  hydrated: !v0.deferRender,\n"
        "  hasMarkdownView: Boolean(v0.md),\n"
        "}));"
    )
    assert out["deferred"] >= 20, f"loadEarlier eagerly rendered all turns (deferred={out['deferred']})"
    assert out["hydrated"] is True
    assert out["hasMarkdownView"] is True


def test_fr2_2_live_snapshot_append_is_o1_and_persist_is_throttled() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "let idbWrites = 0;\n"
        "cache.put = async () => { idbWrites++; };\n"
        "const bigEvents = Array.from({ length: 4000 }, (_, i) => ({ seq: i + 1, task_id: 't1', kind: 'text_delta', payload: { delta: 'x' } }));\n"
        "cache.putMemory('web:perf', {\n"
        "  threadKey: 'web:perf', threadEpoch: '1:ep', latestSeq: 4000, taskRev: 1,\n"
        "  turns: [{ task_id: 't1', first_seq: 1, last_seq: 4000, status: 'running' }],\n"
        "  events: bigEvents, oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "let src = null;\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({ unchanged: true, thread_epoch: '1:ep', latest_seq: 4000 }) }),\n"
        "  eventSourceFactory: () => { src = { close() {} }; return src; },\n"
        "});\n"
        "await session.open('web:perf', { onSnapshot() {}, onSyncUnchanged() {}, onConnState() {}, onEvent() {} });\n"
        "idbWrites = 0;\n"
        "const t0 = performance.now();\n"
        "for (let i = 1; i <= 200; i++) {\n"
        "  src.onmessage({ data: JSON.stringify({ seq: 4000 + i, task_id: 't1', kind: 'text_delta', payload: { delta: 'y' } }) });\n"
        "}\n"
        "// Out-of-order late frame lands in sorted position.\n"
        "src.onmessage({ data: JSON.stringify({ seq: 4150, task_id: 't1', kind: 'text_delta', payload: { delta: 'z' } }) });\n"
        "const dt = performance.now() - t0;\n"
        "const evs = cache.getMemory('web:perf').events;\n"
        "const sorted = evs.every((e, idx) => idx === 0 || e.seq >= evs[idx - 1].seq);\n"
        "process.stdout.write(JSON.stringify({ dtMs: dt, idbWrites, sorted, len: evs.length }));"
    )
    assert out["sorted"] is True
    assert out["idbWrites"] <= 1, f"expected throttled IDB writes, got {out['idbWrites']}"
    assert out["dtMs"] < 150, f"200 SSE appends took {out['dtMs']:.1f}ms"


def test_fr2_3_sse_error_during_inflight_sync_defers_reconnect_until_new_epoch() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:a', {\n"
        "  threadKey: 'web:a', threadEpoch: '1:old', latestSeq: 500, taskRev: 1,\n"
        "  turns: [], events: [], oldestOrdinal: 0, totalTurns: 0,\n"
        "});\n"
        "const sseUrls = [];\n"
        "const sources = [];\n"
        "let resolveSync = null;\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: () => new Promise((r) => { resolveSync = r; }),\n"
        "  eventSourceFactory: (url) => {\n"
        "    sseUrls.push(url);\n"
        "    const s = { url, close() {} };\n"
        "    sources.push(s);\n"
        "    return s;\n"
        "  },\n"
        "});\n"
        "const openPromise = session.open('web:a', { onSnapshot() {}, onSyncReset() {}, onConnState() {}, onEvent() {} });\n"
        "await Promise.resolve();\n"
        "const countBeforeError = sources.length;\n"
        "// SSE hits 409 while /history/sync is still in flight.\n"
        "sources[0].onerror();\n"
        "const timerArmedDuringSync = session.reconnectTimer !== null;\n"
        "const connectedDuringSync = sources.length - countBeforeError;\n"
        "resolveSync({ ok: true, json: async () => ({ epoch_mismatch: true, reset: true, thread_epoch: '2:new', latest_seq: 5, task_rev: 2, turns: [], events: [] }) });\n"
        "await openPromise;\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({ timerArmedDuringSync, connectedDuringSync, sseUrls, timerAfter: session.reconnectTimer !== null }));"
    )
    assert out["timerArmedDuringSync"] is False
    assert out["connectedDuringSync"] == 0
    assert "thread_epoch=2%3Anew" in out["sseUrls"][-1]
    assert "after_seq=5" in out["sseUrls"][-1]


def test_decision_resume_sync_replace_preserves_prior_turn_body_and_steps() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const t1Turn = { task_id: 't1', session_id: 's1', kind: 'ingress', specialist: 'main', status: 'blocked', prompt: 'plan?', first_seq: 1, last_seq: 10 };\n"
        "const t2Turn = { task_id: 't2', session_id: 's1', kind: 'ingress', specialist: 'main', status: 'done', prompt: '[Decision from web: 已批准]', first_seq: 11, last_seq: 20 };\n"
        "const t1Events = [\n"
        "  { seq: 1, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'task_started', payload: { kind: 'ingress', prompt: 'plan?', status: 'running' } },\n"
        "  { seq: 3, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'step', payload: { step: 1, channel: 'tool_call', name: 'bash', args_summary: '`ls`' } },\n"
        "  { seq: 5, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'text_delta', payload: { delta: 'T1-reasoning-body' } },\n"
        "  { seq: 10, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'need_decision', payload: { summary: 'approve?' } },\n"
        "];\n"
        "const t2Events = [\n"
        "  { seq: 11, task_id: 't2', session_id: 's1', specialist: 'main', kind: 'task_started', payload: { kind: 'ingress', prompt: '[Decision from web: 已批准]', status: 'running' } },\n"
        "  { seq: 15, task_id: 't2', session_id: 's1', specialist: 'main', kind: 'text_delta', payload: { delta: 'T2-resumed-answer' } },\n"
        "  { seq: 20, task_id: 't2', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: 'T2-resumed-answer' } },\n"
        "];\n"
        "const allEvents = [...t1Events, ...t2Events];\n"
        "feed.applyHistory([t1Turn, t2Turn], allEvents, {});\n"
        "const shared = feed.turns.get('t2');\n"
        "const isAliased = shared === feed.turns.get('t1');\n"
        "let resets = 0;\n"
        "const origReset = shared.resetForReplay.bind(shared);\n"
        "shared.resetForReplay = () => { resets++; return origReset(); };\n"
        "// Case A: only T2 is in replace_events (T1 unchanged since since_task_rev).\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 20, turns: [t2Turn], events: [],\n"
        "  replace_events: { t2: t2Events },\n"
        "}, { baseSeq: 12, appliedFloor: 12, snapshotEvents: allEvents });\n"
        "const afterA = {\n"
        "  resets,\n"
        "  text: shared.composeText(),\n"
        "  steps: shared.steps.byNum.size,\n"
        "};\n"
        "// Case B: both T1 and T2 are in replace_events (must not reset twice).\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 20, turns: [t1Turn, t2Turn], events: [],\n"
        "  replace_events: { t1: t1Events, t2: t2Events },\n"
        "}, { baseSeq: 0, appliedFloor: 0, snapshotEvents: allEvents });\n"
        "const afterB = {\n"
        "  resets,\n"
        "  text: shared.composeText(),\n"
        "  steps: shared.steps.byNum.size,\n"
        "};\n"
        "process.stdout.write(JSON.stringify({ isAliased, afterA, afterB }));"
    )
    assert out["isAliased"] is True
    for case in ("afterA", "afterB"):
        assert out[case]["resets"] == (1 if case == "afterA" else 2), out[case]
        assert "T1-reasoning-body" in out[case]["text"], out[case]
        assert "T2-resumed-answer" in out[case]["text"], out[case]
        assert out[case]["steps"] >= 1, out[case]


def test_rewind_seen_through_swr_sync_reset_drops_pre_rewind_turns() -> None:
    """A rewind that reaches the view through the SWR /history/sync route must
    still take the full-reset path (main-side R24-1 behavior), not merge into
    the stale snapshot: pre-rewind turns disappear and SSE resubscribes at the
    rotated thread epoch from the new head."""
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "globalThis.history = { replaceState() {} };\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:rw', {\n"
        "  threadKey: 'web:rw', epoch: 'db-ep', threadEpoch: '1:ep1', thread_epoch: '1:ep1',\n"
        "  latestSeq: 150, latest_seq: 150, taskRev: 7, task_rev: 7,\n"
        "  turns: [{ task_id: 'T1', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'rewound-away', first_seq: 121, last_seq: 150 }],\n"
        "  events: [{ seq: 150, task_id: 'T1', kind: 'final', payload: { text: 'old' } }],\n"
        "  oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "const feed = makeFeedView(FeedView);\n"
        "const sseUrls = [];\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({\n"
        "    epoch_mismatch: true, reset: true, unchanged: false,\n"
        "    epoch: 'db-ep', thread_epoch: '2:ep2', task_rev: 8, latest_seq: 400,\n"
        "    last_read_seq: 400,\n"
        "    turns: [{ task_id: 'T2', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'after-rewind', first_seq: 151, last_seq: 400 }],\n"
        "    events: [{ seq: 400, task_id: 'T2', kind: 'text_delta', payload: { delta: 'new' } }],\n"
        "    oldest_ordinal: 0, total_turns: 1, has_more_turns: false,\n"
        "  }) }),\n"
        "  eventSourceFactory: (url) => { sseUrls.push(url); return { close() {} }; },\n"
        "});\n"
        "const nav = new ThreadNavigator('web:rw', {\n"
        "  doc: fakeDoc, feed, session, threadStore,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  sidebar: { renderContainer() {}, applyHistory() {}, setThreadActivity() {}, updateThreadTitle() {} },\n"
        "  composer: { activateThread() {}, drafts: { saved: new Map(), failed: new Map() } },\n"
        "  palette: { close() {} },\n"
        "});\n"
        "await nav.open('web:rw');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasT1: feed.turns.has('T1'),\n"
        "  hasT2: feed.turns.has('T2'),\n"
        "  renderedThreadEpoch: nav.renderedThreadEpoch,\n"
        "  sseLast: sseUrls[sseUrls.length - 1] || '',\n"
        "  lastSeq: session.lastSeq,\n"
        "}));"
    )
    assert out["hasT1"] is False, out
    assert out["hasT2"] is True, out
    assert out["renderedThreadEpoch"] == "2:ep2", out
    assert "thread_epoch=2%3Aep2" in out["sseLast"], out
    assert "after_seq=400" in out["sseLast"], out
    assert out["lastSeq"] == 400, out
