"""Round-3 independent review regressions (P1-1..P1-3, P2-1..P2-4)."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_fp3_reset_for_replay_disposes_markdown_view() -> None:
    """P2-1: resetForReplay must release the MarkdownStreamView it replaces.

    Repeated sync replays on a long-lived turn otherwise leak one subscribed
    markdown view per reset.
    """
    out = _run_node(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const view = new TurnView(fakeDoc, { taskId: 't1', specialist: 'main' });\n"
        "let disposed = 0;\n"
        "view.md = { dispose() { disposed += 1; } };\n"
        "view.resetForReplay();\n"
        "process.stdout.write(JSON.stringify({ disposed, mdCleared: view.md === null }));"
    )
    assert out == {"disposed": 1, "mdCleared": True}


def test_fp3_empty_replace_events_keeps_rendered_body() -> None:
    """P2-2: an empty replace_events entry must not wipe a rendered body.

    /history/sync lists a task_id with no compacted replacement events when
    nothing needs re-rendering; resetting for an empty replay list erases the
    body the user is reading.
    """
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const turn = { task_id: 't1', session_id: 's1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'q', first_seq: 1, last_seq: 10 };\n"
        "feed.applyHistory([turn], [\n"
        "  { seq: 1, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'q', status: 'running' } },\n"
        "  { seq: 10, task_id: 't1', kind: 'text_delta', payload: { step: 1, delta: 'kept body' } },\n"
        "], {});\n"
        "const before = feed.turns.get('t1').composeText();\n"
        "feed.applySyncDelta({ latest_seq: 10, turns: [turn], events: [], replace_events: { t1: [] } }, { baseSeq: 0, appliedFloor: 0 });\n"
        "process.stdout.write(JSON.stringify({ before, after: feed.turns.get('t1').composeText() }));"
    )
    assert out["before"] == "kept body"
    assert out["after"] == "kept body"


def test_fp3_trimmed_live_tail_still_applies_merged_sync_delta() -> None:
    """P2-3: prefix trimming must not depend on the bounded _liveTail window.

    After more than 800 live events the tail buffer no longer covers the
    snapshot cursor; a merged /history/sync delta that re-sends the applied
    prefix must still contribute its unseen tail instead of being dropped or
    applied twice.
    """
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const turn = { task_id: 't1', session_id: 's1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'q', first_seq: 1, last_seq: 5 };\n"
        "feed.applyHistory([turn], [\n"
        "  { seq: 5, task_id: 't1', kind: 'task_started', payload: { kind: 'ingress', prompt: 'q', status: 'running' } },\n"
        "], {});\n"
        "const alphabet = 'abcdefghijklmnopqrstuvwxyz';\n"
        "// 900 live deltas overflow the 800-event live-tail window.\n"
        "let applied = '';\n"
        "for (let i = 0; i < 900; i++) {\n"
        "  const ch = alphabet[i % 26];\n"
        "  applied += ch;\n"
        "  feed.applyEvent({ seq: 100 + i, task_id: 't1', kind: 'text_delta', payload: { step: 1, delta: ch } });\n"
        "}\n"
        "const view = feed.turns.get('t1');\n"
        "const before = view.composeText();\n"
        "// Merged delta straddling the applied prefix plus one unseen character.\n"
        "feed.applySyncDelta({\n"
        "  latest_seq: 1001, turns: [turn],\n"
        "  events: [{ seq: 1001, task_id: 't1', kind: 'text_delta', payload: { step: 1, delta: applied + 'y' } }],\n"
        "  replace_events: {},\n"
        "}, { baseSeq: 50, appliedFloor: 0 });\n"
        "const after = view.composeText();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  beforeLen: before.length,\n"
        "  afterLen: after.length,\n"
        "  exact: after === applied + 'y',\n"
        "  tailLen: (feed._liveTail || []).length,\n"
        "}));"
    )
    assert out["beforeLen"] == 900
    assert out["tailLen"] == 800
    assert out["afterLen"] == 901, out
    assert out["exact"] is True, out


def test_fp3_snapshot_out_of_order_append_does_not_duplicate_event() -> None:
    """P2-4: the out-of-order binary insert must also detect the entry it
    would land in front of, not only the one before it."""
    out = _run_node(
        f"import {{ appendLiveEventToSnapshot }} from '{_STATIC}session_cache.js';\n"
        "const prev = {\n"
        "  threadKey: 'web:a', threadEpoch: '1:e', latestSeq: 30,\n"
        "  turns: [], events: [{ seq: 10 }, { seq: 20 }, { seq: 30 }],\n"
        "};\n"
        "const dupMid = appendLiveEventToSnapshot(prev, { seq: 20, task_id: 't', kind: 'text_delta' });\n"
        "const dupFirst = appendLiveEventToSnapshot(prev, { seq: 10, task_id: 't', kind: 'text_delta' });\n"
        "const fresh = appendLiveEventToSnapshot(prev, { seq: 25, task_id: 't', kind: 'text_delta' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  dupMid: dupMid.events.map((e) => e.seq),\n"
        "  dupFirst: dupFirst.events.map((e) => e.seq),\n"
        "  fresh: fresh.events.map((e) => e.seq),\n"
        "  sameObject: dupMid === prev,\n"
        "}));"
    )
    assert out["dupMid"] == [10, 20, 30]
    assert out["dupFirst"] == [10, 20, 30]
    assert out["fresh"] == [10, 20, 25, 30]
    assert out["sameObject"] is True


def test_fp3_slow_sync_beyond_backoff_still_reconnects_sse() -> None:
    """P1-1: SSE error → /history/sync slower than the 1.5s backoff.

    The backoff timer fires while the sync is still in flight; it must hand the
    reconnect over to the sync's completion instead of going silent. Both the
    success and the failure path must resubscribe exactly once.
    """
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const timers = new Map();\n"
        "let nextId = 1;\n"
        "globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };\n"
        "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
        "const sources = [];\n"
        "const urls = [];\n"
        "let syncResolve = null;\n"
        "let syncReject = null;\n"

        "const session = new ThreadSession({\n"
        "  fetchImpl: (url) => {\n"
        "    urls.push(url);\n"
        "    if (url.includes('/history/sync')) {\n"
        "      return new Promise((resolve, reject) => { syncResolve = resolve; syncReject = reject; });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, headers: { get: () => '' }, json: async () => ({\n"
        "      epoch: 'db-ep', thread_epoch: '1:ep1', task_rev: 1, latest_seq: 100, last_read_seq: 100,\n"
        "      turns: [{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q', first_seq: 1, last_seq: 100 }],\n"
        "      events: [{ seq: 100, task_id: 't1', kind: 'final', payload: { text: 'a' } }],\n"
        "      oldest_ordinal: 0, total_turns: 1, has_more_turns: false,\n"
        "    }) });\n"
        "  },\n"
        "  eventSourceFactory: (url) => {\n"
        "    const s = { url, close() {}, onopen: null, onmessage: null, onerror: null };\n"
        "    sources.push(s);\n"
        "    return s;\n"
        "  },\n"
        "});\n"
        "await session.open('web:p', {\n"
        "  onConnState() {}, onEvent() {}, onLoadingChange() {}, onError() {},\n"
        "  onHistory() {}, onCacheSave() {}, onRevalidateSettled() {},\n"
        "  onSyncDelta() {}, onSyncUnchanged() {},\n"
        "});\n"
        "for (let i = 0; i < 10; i++) await Promise.resolve();\n"
        "const afterOpen = sources.length;\n"
        "// SSE drops: onerror starts /history/sync and arms the backoff timer.\n"
        "sources[0].onerror();\n"
        "const syncStarted = urls.some((u) => u.includes('/history/sync'));\n"
        "// The backoff timer fires before the sync answers.\n"
        "for (const [id, t] of [...timers.entries()]) { timers.delete(id); t.fn(); }\n"
        "const duringSync = { sources: sources.length, timers: timers.size };\n"
        "// Slow sync finally answers (unchanged).\n"
        "syncResolve({ ok: true, json: async () => ({\n"
        "  epoch: 'db-ep', thread_epoch: '1:ep1', task_rev: 2, latest_seq: 120, last_read_seq: 120,\n"
        "  unchanged: true, reset: false, epoch_mismatch: false, turns: [], events: [], replace_events: {},\n"
        "}) });\n"
        "for (let i = 0; i < 20; i++) await Promise.resolve();\n"
        "const afterSync = { sources: sources.length, source: Boolean(session.source) };\n"
        "// Second round: the sync request itself fails (network error).\n"
        "sources[sources.length - 1].onerror();\n"
        "for (const [id, t] of [...timers.entries()]) { timers.delete(id); t.fn(); }\n"
        "syncReject(new Error('boom'));\n"
        "for (let i = 0; i < 20; i++) await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterOpen, syncStarted, duringSync, afterSync,\n"
        "  afterFailedSync: { sources: sources.length, source: Boolean(session.source) },\n"
        "  sseUrls: sources.map((s) => s.url),\n"
        "}));"
    )
    assert out["afterOpen"] == 1
    assert out["syncStarted"] is True
    assert out["duringSync"] == {"sources": 1, "timers": 0}, out
    assert out["afterSync"] == {"sources": 2, "source": True}, out
    assert out["afterFailedSync"] == {"sources": 3, "source": True}, out
    assert "after_seq=120" in out["sseUrls"][1], out


def test_fp3_cached_open_never_mixes_previous_card_dom() -> None:
    """P1-3: switching cards must not leave the previous card's DOM behind.

    A cached open skips the pre-render reset. When applyFull early-returns (a
    retired-epoch snapshot from before the DB epoch flip) nothing renders, so a
    later /history/sync delta used to append the new card's turns next to the
    old card's.
    """
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "globalThis.history = { replaceState() {} };\n"
        "const timers = new Map();\n"
        "let nextTimer = 1;\n"
        "globalThis.setTimeout = (fn, ms = 0) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; };\n"
        "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
        "const flush = async () => { for (let i = 0; i < 30; i += 1) await Promise.resolve(); };\n"
        "threadStore.reset();\n"
        "threadStore.adoptEpoch('db-e1');\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "// Snapshot taken before the DB epoch flipped to db-e2 (so db-e1 is retired).\n"
        "cache.putMemory('web:cached', {\n"
        "  threadKey: 'web:cached', epoch: 'db-e1', threadEpoch: '1:e1',\n"
        "  latestSeq: 50, taskRev: 1,\n"
        "  turns: [{ task_id: 'cached1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'cached-q', first_seq: 1, last_seq: 50 }],\n"
        "  events: [{ seq: 50, task_id: 'cached1', kind: 'text_delta', payload: { step: 1, delta: 'cached-body' } }],\n"
        "  oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "const feed = makeFeedView(FeedView);\n"



        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async (url) => {\n"

        "    if (url.includes('/history/sync')) {\n"
        "      return { ok: true, json: async () => ({\n"
        "        epoch: 'db-e1', thread_epoch: '1:e1', task_rev: 2, latest_seq: 60, last_read_seq: 60,\n"
        "        unchanged: false, reset: false, epoch_mismatch: false,\n"
        "        turns: [{ task_id: 'cached1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'cached-q', first_seq: 1, last_seq: 60 }],\n"
        "        events: [{ seq: 60, task_id: 'cached1', kind: 'text_delta', payload: { step: 1, delta: '-tail' } }],\n"
        "        replace_events: {},\n"
        "      }) };\n"
        "    }\n"
        "    if (url.includes('web%3Acached')) {\n"
        "      // Fresh server view after the epoch flip (db-e2).\n"
        "      return { ok: true, headers: { get: () => '' }, json: async () => ({\n"
        "        epoch: 'db-e2', thread_epoch: '1:e2', task_rev: 2, latest_seq: 60, last_read_seq: 60,\n"
        "        turns: [{ task_id: 'cached1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'cached-q', first_seq: 1, last_seq: 60 }],\n"
        "        events: [{ seq: 60, task_id: 'cached1', kind: 'text_delta', payload: { step: 1, delta: 'cached-body' } }],\n"
        "        oldest_ordinal: 0, total_turns: 1, has_more_turns: false,\n"
        "      }) };\n"
        "    }\n"
        "    return { ok: true, headers: { get: () => '' }, json: async () => ({\n"
        "      // The live card renders after the epoch flip (db-e2).\n"
        "      epoch: 'db-e2', thread_epoch: '1:e2', task_rev: 1, latest_seq: 10, last_read_seq: 10,\n"
        "      turns: [{ task_id: 'prevA', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'prev-q', first_seq: 1, last_seq: 10 }],\n"
        "      events: [{ seq: 10, task_id: 'prevA', kind: 'final', payload: { text: 'prev-body' } }],\n"
        "      oldest_ordinal: 0, total_turns: 1, has_more_turns: false,\n"
        "    }) };\n"
        "  },\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"

        "const nav = new ThreadNavigator('web:prevA', {\n"
        "  doc: fakeDoc, feed, session, threadStore,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  sidebar: { renderContainer() {}, applyHistory() {}, setThreadActivity() {}, updateThreadTitle() {} },\n"
        "  composer: { activateThread() {}, drafts: { saved: new Map(), failed: new Map() } },\n"
        "  palette: { close() {} },\n"
        "});\n"
        "await nav.open('web:prevA');\n"
        "await flush();\n"
        "const onPrev = [...feed.turns.keys()];\n"
        "await nav.open('web:cached');\n"
        "await flush();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  onPrev,\n"
        "  onCached: [...feed.turns.keys()],\n"
        "  html: String(feed.feedEl?.innerHTML || ''),\n"
        "}));"
    )
    assert out["onPrev"] == ["prevA"], out
    assert out["onCached"] == ["cached1"], out
    assert "prevA" not in out["html"], out


def test_fp3_app_wiring_cached_open_skips_loading_spinner() -> None:
    """P1-2: app.js must wire a snapshot cache into ThreadSession.

    Otherwise the SWR first-frame path (onSnapshot / skipSpinner) is dead in
    production: the session falls back to HistoryCache, no flat snapshot is
    ever found, and the first paint goes through onHistory{fromCache} with a
    loading spinner.
    """
    out = _run_node(
        f"import fs from 'node:fs';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "globalThis.history = { replaceState() {} };\n"
        "threadStore.reset();\n"
        "// Build the session from app.js's own initModules() statement so the\n"
        "// wiring under test is the shipped one, not a copy of it.\n"
        "const src = fs.readFileSync(new URL('app.js', "
        f"'{_STATIC}'), 'utf8');\n"
        "const start = src.indexOf('this.session = new ThreadSession(');\n"
        "const open = src.indexOf('(', start);\n"
        "let depth = 0;\n"
        "let end = -1;\n"
        "for (let i = open; i < src.length; i += 1) {\n"
        "  const ch = src[i];\n"
        "  if (ch === '(') depth += 1;\n"
        "  else if (ch === ')') {\n"
        "    depth -= 1;\n"
        "    if (depth === 0) { end = i + 1; break; }\n"
        "  }\n"
        "}\n"
        "const stmt = src.slice(start, end) + ';';\n"
        "const sandbox = { api: async () => ({ ok: true, json: async () => ({}) }) };\n"
        "class StubEventSource { constructor(url) { this.url = url; } close() {} }\n"
        "const build = new Function(\n"
        "  'ThreadSession', 'SessionSnapshotCache', 'EventSource',\n"
        "  'return function () { ' + stmt + ' return this.session; }',\n"
        ")(ThreadSession, SessionSnapshotCache, StubEventSource);\n"
        "const session = build.call(sandbox);\n"
        "const cacheKind = session.cache?.constructor?.name || '';\n"
        "// Seed the app-built cache exactly like a previous visit would.\n"
        "session.cache.putMemory?.('web:app', {\n"
        "  threadKey: 'web:app', epoch: 'db-ep', threadEpoch: '1:ep1',\n"
        "  latestSeq: 60, taskRev: 1,\n"
        "  turns: [{ task_id: 'cached1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'cached-q', first_seq: 1, last_seq: 60 }],\n"
        "  events: [{ seq: 60, task_id: 'cached1', kind: 'text_delta', payload: { step: 1, delta: 'cached-body' } }],\n"
        "  oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "const sseUrls = [];\n"
        "let syncResolve = null;\n"
        "session.fetchImpl = (url) => {\n"
        "  sseUrls.push(url);\n"
        "  return new Promise((resolve) => { syncResolve = resolve; });\n"
        "};\n"
        "session.eventSourceFactory = (url) => {\n"
        "  return { url, close() {} };\n"
        "};\n"
        "const timers = new Map();\n"
        "let nextTimer = 1;\n"
        "globalThis.setTimeout = (fn, ms = 0) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; };\n"
        "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
        "const feed = makeFeedView(FeedView);\n"
        "const loading = [];\n"
        "const calls = [];\n"
        "const nav = new ThreadNavigator('web:app', {\n"
        "  doc: fakeDoc, feed, session, threadStore,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  sidebar: { renderContainer() {}, applyHistory() {}, setThreadActivity() {}, updateThreadTitle() {} },\n"
        "  composer: { activateThread() {}, drafts: { saved: new Map(), failed: new Map() } },\n"
        "  palette: { close() {} },\n"
        "});\n"
        "const origHandlers = nav.sessionHandlers.bind(nav);\n"
        "nav.sessionHandlers = () => {\n"
        "  const h = origHandlers();\n"
        "  const wrapped = { ...h };\n"
        "  for (const key of Object.keys(h)) {\n"
        "    if (typeof h[key] !== 'function') continue;\n"
        "    wrapped[key] = (...args) => {\n"
        "      if (key !== 'onEvent') calls.push(key);\n"
        "      return h[key](...args);\n"
        "    };\n"
        "  }\n"
        "  wrapped.onLoadingChange = (on) => { loading.push(on); h.onLoadingChange?.(on); };\n"
        "  return wrapped;\n"
        "};\n"
        "const p = nav.open('web:app');\n"
        "for (let i = 0; i < 30; i += 1) await Promise.resolve();\n"
        "const firstFrame = [...feed.turns.keys()];\n"
        "const domReadyAtFirstFrame = feed.domReady;\n"
        "syncResolve?.({ ok: true, json: async () => ({\n"
        "  epoch: 'db-ep', thread_epoch: '1:ep1', task_rev: 2, latest_seq: 70, last_read_seq: 70,\n"
        "  unchanged: false, reset: false, epoch_mismatch: false,\n"
        "  turns: [{ task_id: 'cached1', kind: 'ingress', specialist: 'main', status: 'running', prompt: 'cached-q', first_seq: 1, last_seq: 70 }],\n"
        "  events: [{ seq: 70, task_id: 'cached1', kind: 'text_delta', payload: { step: 1, delta: '-tail' } }],\n"
        "  replace_events: {},\n"
        "}) });\n"
        "await p;\n"
        "for (let i = 0; i < 30; i += 1) await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cacheKind,\n"
        "  firstFrame,\n"
        "  domReadyAtFirstFrame,\n"
        "  loading,\n"
        "  calls: [...new Set(calls)],\n"
        "  urls: sseUrls,\n"
        "}));"
    )
    assert out["cacheKind"] == "SessionSnapshotCache", out
    assert out["firstFrame"] == ["cached1"], out
    assert out["domReadyAtFirstFrame"] is True, out
    assert True not in out["loading"], out
    assert "onSnapshot" in out["calls"], out
    assert "onHistory" not in out["calls"], out
    assert "/history/sync?" in out["urls"][0], out
