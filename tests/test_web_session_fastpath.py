"""Frontend fast-path contracts: snapshot SWR, viewport hydration, and request dedup."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_HARNESS = f"""
import {{ AgentBar }} from '{_STATIC}agent_bar.js';
import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
import {{ ThreadSession }} from '{_STATIC}session.js';
import {{ FeedView }} from '{_STATIC}turns.js';
import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
import {{ threadStore }} from '{_STATIC}thread_store.js';
import {{ viewScrollKey }} from '{_STATIC}scroll_state.js';
import {{ bindGlobalUi }} from '{_STATIC}controls.js';

function makeWorld({{ persistedFocus = 'coder', initialThread = 'web:a' }} = {{}}) {{
  const pendingHistory = new Map();
  const pendingAgents = [];
  const requests = [];
  const sseSources = [];
  let hashHandler = null;
  let currentHash = '#' + encodeURIComponent(initialThread);
  globalThis.location = {{
    get hash() {{ return currentHash; }},
    set hash(v) {{
      const next = String(v);
      const normalized = next.startsWith('#') ? next : '#' + next;
      if (normalized === currentHash) return;
      currentHash = normalized;
      // Browsers fire hashchange asynchronously after location.hash assignment.
      setTimeout(() => hashHandler?.(), 0);
    }},
  }};
  globalThis.history = {{ replaceState(_s, _t, url) {{
    const u = String(url);
    if (u.startsWith('#')) currentHash = u;
  }} }};
  const dbFocus = new Map();
  const pendingControl = [];
  let holdControl = false;
  const focusFor = (tk) => dbFocus.get(tk) || persistedFocus;
  const fetchImpl = (url) => {{
    const u = new URL(url, 'http://test.local');
    const tk = decodeURIComponent(u.pathname.split('/')[3] || '');
    requests.push(u.pathname + u.search);
    if (u.pathname.endsWith('/control')) {{
      if (!holdControl) {{
        return Promise.resolve({{ ok: true, json: async () => ({{ ok: true }}) }});
      }}
      return new Promise((resolve) => pendingControl.push(() =>
        resolve({{ ok: true, json: async () => ({{ ok: true }}) }}),
      ));
    }}
    if (u.pathname.endsWith('/panels') || u.searchParams.get('agents_only') === '1') {{
      return new Promise((resolve) => pendingAgents.push({{
        tk,
        resolve: (spec, extra = {{}}) => resolve({{
          ok: true,
          json: async () => ({{
            focus_specialist: spec || focusFor(tk),
            activity_seq: 60,
            agents: [
              {{ specialist: 'main', session_id: 'sm:' + tk, status: 'idle' }},
              {{ specialist: 'coder', session_id: 'sc:' + tk, status: 'idle' }},
              {{ specialist: 'eval', session_id: 'se:' + tk, status: 'idle' }},
            ],
            ...extra,
          }}),
        }}),
      }}));
    }}
    return new Promise((resolve) => {{
      const list = pendingHistory.get(tk) || [];
      list.push({{
        resolve: (spec) => resolve({{
          ok: true,
          json: async () => ({{
            focus_specialist: spec || focusFor(tk),
            last_seq: 0,
            turns: [],
            events: [],
            agents: [
              {{ specialist: 'main', session_id: 'sm:' + tk, status: 'idle' }},
              {{ specialist: 'coder', session_id: 'sc:' + tk, status: 'idle' }},
              {{ specialist: 'eval', session_id: 'se:' + tk, status: 'idle' }},
            ],
          }}),
        }}),
      }});
      pendingHistory.set(tk, list);
    }});
  }};
  globalThis.fetch = fetchImpl;
  const api = (url, opts) => fetchImpl(url, opts);
  const session = new ThreadSession({{
    fetchImpl,
    eventSourceFactory: () => {{
      const src = {{ close() {{ this.closed = true; }} }};
      sseSources.push(src);
      return src;
    }},
  }});
  const model = new ThreadListModel();
  const feed = makeFeedView(FeedView);
  const msgInput = fakeDoc.getElementById('msgInput');
  const composer = {{
    specialist: 'main',
    setSpecialist(spec) {{ this.specialist = spec || 'main'; }},
    activateThread() {{}},
    focus() {{}},
    input: msgInput,
  }};
  let nav = null;
  const focusEvents = [];
  const agentBar = new AgentBar(fakeDoc, new FakeEl(), {{
    onFocus: (spec) => {{
      focusEvents.push('focus:' + spec);
      feed.setViewKey(viewScrollKey(nav ? nav.curThread : '', spec));
      composer.setSpecialist(spec);
      msgInput.placeholder = '向 ' + spec + ' 发送消息…';
      feed.applyFilter();
      if (feed.domReady) feed.restoreViewScroll();
    }},
    onSession: () => {{
      focusEvents.push('session');
      feed.applyFilter();
    }},
  }});
  const palette = {{ open: false, isOpen() {{ return this.open; }}, close() {{ this.open = false; }} }};
  const sidebar = {{
    onSelect: null,
    renderContainer(_el, _cur, onSelect) {{ this.onSelect = onSelect; }},
    syncActive() {{}},
    updateRow() {{}},
  }};
  nav = new ThreadNavigator(initialThread, {{
    doc: fakeDoc,
    model,
    api,
    sidebar,
    feed,
    session,
    agentBar,
    composer,
    palette,
    setMobilePage() {{}},
  }});
  const win = {{
    addEventListener(type, fn) {{ if (type === 'hashchange') hashHandler = fn; }},
  }};
  fakeDoc.getElementById('appView').classList.remove('hidden');
  fakeDoc.addEventListener = () => {{}};
  bindGlobalUi(fakeDoc, win, {{ onHashThread: (tk) => {{
    if (tk !== nav.curThread) nav.open(tk);
  }} }});
  const flushAgents = async () => {{
    while (pendingAgents.length) {{
      const batch = pendingAgents.splice(0);
      for (const p of batch) p.resolve();
      await Promise.resolve();
    }}
    await new Promise((r) => setTimeout(r, 0));
  }};
  const openAndSettle = async (tk, spec) => {{
    const p = nav.open(tk);
    await Promise.resolve();
    const h = pendingHistory.get(tk)?.shift();
    h?.resolve(spec);
    await p;
    await flushAgents();
  }};
  const snap = () => ({{
    focus: agentBar.focus,
    composerSpec: composer.specialist,
    placeholder: msgInput.placeholder,
    viewKey: feed.viewKey,
    thread: nav.curThread,
    sseCount: sseSources.length,
    renderedAgents: agentBar.el.children.map((b) => b.dataset.agent),
  }});
  return {{
    nav, session, agentBar, feed, composer, sidebar, threadStore,
    pendingHistory, pendingAgents, pendingControl, requests, sseSources, dbFocus, focusEvents,
    setHoldControl: (v) => {{ holdControl = v; }},
    flushAgents, openAndSettle, snap,
    setHash: (h) => {{
      currentHash = h.startsWith('#') ? h : '#' + h;
      hashHandler?.();
    }},
    getHash: () => globalThis.location.hash,
  }};
}}
"""



def test_load_earlier_uses_bounded_ordinal_pagination() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const urls = [];\n"
        "const feed = {\n"
        "  turns: new Map([['t_old', { key: 't_old', firstSeq: 10 }]]),\n"
        "  historyMeta: { oldest_ordinal: 120 },\n"
        "  scroller: { captureAnchor: () => null },\n"
        "  applyHistory(_t, _e, meta) { this.lastMeta = meta; },\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc,\n"
        "  model: { select() {}, byKey: new Map(), titleFor: () => '', sourceFilter: '', showArchived: false },\n"
        "  api: async (url) => {\n"
        "    urls.push(url);\n"
        "    return { ok: true, json: async () => ({\n"
        "      turns: [], events: [], has_more_turns: true, oldest_ordinal: 80,\n"
        "    }) };\n"
        "  },\n"
        "  feed,\n"
        "});\n"
        "await nav.loadEarlier('t_old');\n"
        "process.stdout.write(JSON.stringify({ urls, nextOrd: feed.historyMeta.oldest_ordinal }));"
    )
    assert "turn_limit=40" in out["urls"][0]
    assert "before_ordinal=120" in out["urls"][0]
    assert "turn_limit=0" not in out["urls"][0]
    assert out["nextOrd"] == 80


def test_cached_open_renders_immediately_and_applies_sync_delta() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:a', {\n"
        "  threadKey: 'web:a', threadEpoch: '1:ep1', latestSeq: 100, taskRev: 3,\n"
        "  turns: [{ task_id: 't1', prompt: 'hi', status: 'done' }],\n"
        "  events: [{ seq: 100, task_id: 't1', kind: 'final', payload: { text: 'old' } }],\n"
        "  oldestOrdinal: 0, totalTurns: 1,\n"
        "});\n"
        "const calls = [];\n"
        "const urls = [];\n"
        "const sseUrls = [];\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async (url) => {\n"
        "    urls.push(url);\n"
        "    return { ok: true, json: async () => ({\n"
        "      epoch: 'db-ep', thread_epoch: '1:ep1', task_rev: 4, latest_seq: 105, last_read_seq: 104,\n"
        "      unchanged: false, reset: false, epoch_mismatch: false,\n"
        "      turns: [{ task_id: 't2', prompt: 'next', status: 'running' }],\n"
        "      events: [{ seq: 105, task_id: 't2', kind: 'text_delta', payload: { delta: 'abc' } }],\n"
        "      replace_events: {},\n"
        "    }) };\n"
        "  },\n"
        "  eventSourceFactory: (url) => { sseUrls.push(url); return { close() {} }; },\n"
        "});\n"
        "await session.open('web:a', {\n"
        "  onSnapshot: (snap) => calls.push('snap:' + snap.latestSeq),\n"
        "  onLoadingChange: (on) => calls.push('loading:' + on),\n"
        "  onSyncDelta: (d) => calls.push('delta:' + d.latest_seq),\n"
        "  onCacheSave: (snap) => calls.push('saved:' + snap.latestSeq),\n"
        "  onHistory: () => calls.push('cold'),\n"
        "  onConnState: () => {}, onEvent: () => {},\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ calls, urls, sseUrls }));"
    )
    assert out["calls"][0] == "snap:100"
    assert "loading:false" in out["calls"]
    assert "delta:105" in out["calls"]
    assert "saved:105" in out["calls"]
    assert "cold" not in out["calls"]
    assert "/history/sync?" in out["urls"][0]
    assert "thread_epoch=1%3Aep1" in out["urls"][0] and "since_seq=100" in out["urls"][0] and "since_task_rev=3" in out["urls"][0]
    assert len(out["sseUrls"]) == 1


def test_sync_epoch_mismatch_applies_reset_without_refetch_loop() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        f"import {{ SessionSnapshotCache }} from '{_STATIC}session_cache.js';\n"
        "const cache = new SessionSnapshotCache({ idbFactory: null });\n"
        "cache.putMemory('web:a', {\n"
        "  threadKey: 'web:a', threadEpoch: '1:old-ep', latestSeq: 900, taskRev: 1,\n"
        "  turns: [], events: [], oldestOrdinal: 0, totalTurns: 0,\n"
        "});\n"
        "const urls = [];\n"
        "const calls = [];\n"
        "const session = new ThreadSession({\n"
        "  cache,\n"
        "  fetchImpl: async (url) => {\n"
        "    urls.push(url);\n"
        "    return { ok: true, json: async () => ({\n"
        "      epoch_mismatch: true, reset: true, unchanged: false,\n"
        "      epoch: 'db-ep', thread_epoch: '2:new-ep', task_rev: 2, latest_seq: 12, last_read_seq: 0,\n"
        "      turns: [{ task_id: 't1', prompt: 'fresh', status: 'done' }],\n"
        "      events: [], total_turns: 1, has_more_turns: false, oldest_ordinal: 0,\n"
        "    }) };\n"
        "  },\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "await session.open('web:a', {\n"
        "  onSnapshot: () => calls.push('snap'),\n"
        "  onHistory: (d) => calls.push('reset:' + d.thread_epoch),\n"
        "  onConnState: () => {}, onEvent: () => {},\n"
        "});\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "process.stdout.write(JSON.stringify({ calls, fetchCount: urls.length }));"
    )
    assert "reset:2:new-ep" in out["calls"]
    assert out["fetchCount"] == 1


def test_sse_reconnect_uses_bounded_exponential_backoff() -> None:
    """An armed reconnect timer is reused, and each fire grows the next delay.

    The transport keeps one timer slot: a second onerror while a reconnect is
    already scheduled must not arm a second timer, and every fired cycle bumps
    the SSE backoff up to MAX_SSE_RECONNECT_MS.
    """
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const timers = [];\n"
        "globalThis.setTimeout = (fn, ms) => {\n"
        "  const t = { fn, ms, live: true };\n"
        "  timers.push(t);\n"
        "  return t;\n"
        "};\n"
        "globalThis.clearTimeout = (t) => { if (t) t.live = false; };\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({ turns: [], events: [] }) }),\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "const generation = session.begin('web:a');\n"
        "const ctx = { threadKey: 'web:a', generation, handlers: { onConnState() {}, onEvent() {} } };\n"
        "const delays = [];\n"
        "const liveCounts = [];\n"
        "for (let i = 0; i < 6; i++) {\n"
        "  session.connect(ctx);\n"
        "  session.source.onerror();\n"
        "  const live = timers.filter((t) => t.live);\n"
        "  liveCounts.push(live.length);\n"
        "  const reconnect = live[live.length - 1];\n"
        "  delays.push(reconnect.ms);\n"
        "  reconnect.live = false;\n"
        "  reconnect.fn();\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ delays, liveCounts }));"
    )
    assert out["liveCounts"] == [1, 1, 1, 1, 1, 1]
    assert out["delays"][0] == 1500
    assert out["delays"][1] > out["delays"][0]
    assert out["delays"][2] > out["delays"][1]
    assert max(out["delays"]) <= 15000
    assert out["delays"] == sorted(out["delays"])


def test_viewport_first_history_defers_offscreen_bodies_and_board_replay() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const observers = [];\n"
        "globalThis.IntersectionObserver = class {\n"
        "  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.els = new Set(); observers.push(this); }\n"
        "  observe(el) { this.els.add(el); }\n"
        "  unobserve(el) { this.els.delete(el); }\n"
        "  disconnect() { this.els.clear(); }\n"
        "};\n"
        "const feed = makeFeedView(FeedView);\n"
        "let boardApplies = 0;\n"
        "const origBoard = feed.board.applyTasks.bind(feed.board);\n"
        "feed.board.applyTasks = (list) => { boardApplies++; return origBoard(list); };\n"
        "const turns = [];\n"
        "const events = [];\n"
        "for (let i = 0; i < 30; i++) {\n"
        "  const tid = 't' + i;\n"
        "  turns.push({ task_id: tid, kind: 'ingress', specialist: 'main', status: 'done', prompt: 'q' + i, first_seq: i * 10 + 1, last_seq: i * 10 + 9 });\n"
        "  events.push({ seq: i * 10 + 1, task_id: tid, kind: 'text_delta', payload: { delta: 'body-' + i } });\n"
        "  events.push({ seq: i * 10 + 2, task_id: '', kind: 'state_sync', payload: { state: 'queue_updated', op: 'dispatch_board', dispatch_tasks: [] } });\n"
        "  events.push({ seq: i * 10 + 9, task_id: tid, kind: 'final', payload: { text: 'body-' + i } });\n"
        "}\n"
        "feed.applyHistory(turns, events, { oldest_ordinal: 0 });\n"
        "const deferredCount = [...new Set(feed.turns.values())].filter((v) => v.deferRender).length;\n"
        "const t0Rendered = Boolean(feed.turns.get('t0').body && feed.turns.get('t0').body.innerHTML);\n"
        "const t29Rendered = Boolean(feed.turns.get('t29').body && feed.turns.get('t29').body.innerHTML);\n"
        "feed.flushDeferredRenders();\n"
        "const t0AfterFlush = String(feed.turns.get('t0').body?.innerHTML || '').includes('body-0');\n"
        "process.stdout.write(JSON.stringify({ deferredCount, t0Rendered, t29Rendered, t0AfterFlush, boardApplies, observed: observers.length > 0 }));"
    )
    assert out["deferredCount"] >= 20
    assert out["t0Rendered"] is False
    assert out["t29Rendered"] is True
    assert out["t0AfterFlush"] is True
    assert out["boardApplies"] == 0
    assert out["observed"] is True


def test_open_thread_skips_duplicate_agents_only_and_double_reset() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
let resets = 0;
const origReset = w.feed.reset.bind(w.feed);
w.feed.reset = () => { resets++; return origReset(); };
await w.openAndSettle('web:b');
process.stdout.write(JSON.stringify({ urls: w.requests, resets }));
"""
    )
    assert not any("agents_only=1" in u for u in out["urls"])
    assert out["resets"] <= 1


def test_history_per_thread_epoch_does_not_clobber_global_thread_store() -> None:
    out = _run_node(
        _HARNESS
        + """
threadStore.reset();
threadStore.adoptEpoch('global-db-epoch');
threadStore.bindRows([{ thread_key: 'web:a', title: 'A' }]);
const w = makeWorld({ persistedFocus: 'main' });
w.nav.curThread = 'web:a';
w.nav.sessionHandlers().onHistory({
  epoch: 'global-db-epoch', thread_epoch: '2:thread-uuid-a', latest_seq: 5,
  turns: [], events: [],
});
process.stdout.write(JSON.stringify({
  epoch: threadStore.epoch, kept: threadStore.entries.size,
  retired: threadStore.retiredEpochs.size,
}));
"""
    )
    assert out["epoch"] == "global-db-epoch"
    assert out["kept"] >= 1
    assert out["retired"] == 0


def test_sync_delta_prunes_deleted_task_ids_from_cache_and_feed() -> None:
    out = _run_node(
        f"import {{ mergeSyncIntoSnapshot }} from '{_STATIC}session_cache.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const prev = {\n"
        "  threadKey: 'web:a', threadEpoch: '1:ep', latestSeq: 10, taskRev: 2,\n"
        "  turns: [\n"
        "    { task_id: 't1', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'keep', first_seq: 1, last_seq: 5 },\n"
        "    { task_id: 't2', kind: 'ingress', specialist: 'main', status: 'queued', prompt: 'drop', first_seq: 6, last_seq: 10 },\n"
        "  ],\n"
        "  events: [{ seq: 5, task_id: 't1', kind: 'final', payload: { text: 'ok' } }],\n"
        "};\n"
        "const delta = { thread_epoch: '1:ep', task_rev: 3, latest_seq: 10, deleted_task_ids: ['t2'], turns: [], events: [] };\n"
        "const next = mergeSyncIntoSnapshot(prev, delta);\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory(prev.turns, prev.events, {});\n"
        "feed.applySyncDelta(delta, { baseSeq: 10, appliedFloor: 10 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cacheTurns: next.turns.map((t) => t.task_id),\n"
        "  feedHasT2: feed.turns.has('t2'),\n"
        "  feedHasT1: feed.turns.has('t1'),\n"
        "}));"
    )
    assert out["cacheTurns"] == ["t1"]
    assert out["feedHasT2"] is False
    assert out["feedHasT1"] is True


def test_nav_drops_stale_panels_from_superseded_open_generation() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
// Re-open A (reqGen=2), then before its panels resolve, open B and re-open A (reqGen=3).
const p1 = w.nav.reloadCurrent();
await Promise.resolve();
w.pendingHistory.get('web:a')?.shift()?.resolve('main');
const stalePanels = w.pendingAgents.splice(0);
await w.openAndSettle('web:b');
await w.openAndSettle('web:a');
const applied = [];
const origRefresh = w.agentBar.refreshAgents.bind(w.agentBar);
w.agentBar.refreshAgents = (agents, seq) => { applied.push(seq); return origRefresh(agents, seq); };
for (const p of stalePanels) p.resolve('main', { activity_seq: 99999 });
await new Promise((r) => setTimeout(r, 5));
await p1;
process.stdout.write(JSON.stringify({ applied }));
"""
    )
    assert 99999 not in out["applied"]
