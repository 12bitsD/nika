"""Regression tests: entering a Session always defaults focus to `main`.

Every test drives the real production ES modules (ThreadNavigator,
ThreadSession, AgentBar, FeedView) in Node via run_web_module.
"""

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


def test_entry_focuses_main_despite_persisted_focus_specialist() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'coder' });
await w.openAndSettle('web:a');
const afterCold = w.snap();
await w.agentBar.switchTo('coder');
await w.openAndSettle('web:b', 'eval');
const afterSwitch = w.snap();
process.stdout.write(JSON.stringify({ afterCold, afterSwitch }));
"""
    )
    assert out["afterCold"]["focus"] == "main"
    assert out["afterCold"]["composerSpec"] == "main"
    assert out["afterCold"]["placeholder"] == "向 main 发送消息…"
    assert out["afterCold"]["viewKey"] == view_key("web:a", "main")
    assert out["afterSwitch"]["focus"] == "main"
    assert out["afterSwitch"]["composerSpec"] == "main"
    assert out["afterSwitch"]["viewKey"] == view_key("web:b", "main")


def view_key(thread: str, spec: str) -> str:
    # scroll_state.viewScrollKey joins thread + specialist with NUL.
    return f"{thread}\0{spec}"


def test_fresh_entry_syncs_composer_and_view_when_sse_arrives_during_history() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main', initialThread: 'web:a' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
// Start opening web:b, then bump global SSE stamp for web:b while /history is in flight.
const p = w.nav.open('web:b');
const duringFlight = w.snap();
w.threadStore.applySseEvent('web:b', {
  kind: 'state_sync', seq: 99, specialist: 'coder',
  payload: { state: 'running' },
});
w.pendingHistory.get('web:b').shift().resolve('main');
await p;
await w.flushAgents();
const afterSettle = w.snap();
process.stdout.write(JSON.stringify({ duringFlight, afterSettle }));
"""
    )
    for phase in ("duringFlight", "afterSettle"):
        assert out[phase]["focus"] == "main", out
        assert out[phase]["composerSpec"] == "main", out
        assert out[phase]["placeholder"] == "向 main 发送消息…", out
        assert out[phase]["viewKey"] == "web:b\0main", out
    assert "coder" in out["afterSettle"]["renderedAgents"]


def test_in_session_refresh_agents_never_steals_focus() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
// 1. User stays on main; backend persisted focus flips to coder (e.g. Feishu button).
w.dbFocus.set('web:a', 'coder');
const p1 = w.nav.refreshAgents('web:a', w.agentBar.lifecycleSeq);
w.pendingAgents.shift().resolve('coder');
await p1;
const focusOnMain = w.agentBar.focus;
// 2. User explicitly switches to coder; backend persisted focus flips back to main/eval.
await w.agentBar.switchTo('coder');
const p2 = w.nav.refreshAgents('web:a');
w.pendingAgents.shift().resolve('eval');
await p2;
const focusOnCoder = w.agentBar.focus;
process.stdout.write(JSON.stringify({ focusOnMain, focusOnCoder }));
"""
    )
    assert out["focusOnMain"] == "main"
    assert out["focusOnCoder"] == "coder"


def test_epoch_reload_and_sse_reconnect_preserve_in_session_focus() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
w.dbFocus.set('web:a', 'main');
const handlers = w.nav.sessionHandlers();
handlers.onConnState('retry…');
handlers.onConnState('live');
// Drain the reconnect-triggered refreshAgents first.
await w.flushAgents();
const afterReconnect = w.agentBar.focus;
const p = w.nav.reloadCurrent();
w.pendingHistory.get('web:a').shift().resolve('main');
await p;
await w.flushAgents();
const afterReload = w.agentBar.focus;
// Now switch back to main; reload with DB saying coder must not pull away from main.
await w.agentBar.switchTo('main');
w.dbFocus.set('web:a', 'coder');
const p2 = w.nav.reloadCurrent();
w.pendingHistory.get('web:a').shift().resolve('coder');
await p2;
await w.flushAgents();
const afterReloadMain = w.agentBar.focus;
process.stdout.write(JSON.stringify({ afterReconnect, afterReload, afterReloadMain }));
"""
    )
    assert out["afterReconnect"] == "coder"
    assert out["afterReload"] == "coder"
    assert out["afterReloadMain"] == "main"


def test_reclick_current_session_preserves_explicit_focus() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
const before = w.requests.length;
await w.nav.open('web:a');
w.nav.select('web:a');
await new Promise((r) => setTimeout(r, 0));
process.stdout.write(JSON.stringify({
  focus: w.agentBar.focus,
  extraRequests: w.requests.length - before,
}));
"""
    )
    assert out["focus"] == "coder"
    assert out["extraRequests"] == 0


def test_all_entry_points_default_to_main() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'eval', initialThread: 'web:a' });
const results = {};
let n = 0;
const settlePending = async (tk) => {
  await new Promise((r) => setTimeout(r, 0));
  w.pendingHistory.get(tk)?.shift()?.resolve('coder');
  await new Promise((r) => setTimeout(r, 0));
  await w.flushAgents();
};
// 1. Cold start / direct #hash URL / restored lastThread -> showApp calls nav.open(curThread).
await w.openAndSettle('web:a', 'coder');
results.coldStart = w.snap();

const entries = {
  // 2. Desktop sidebar click (renderContainer onSelect).
  sidebar: (tk) => w.sidebar.onSelect(tk),
  // 3. Mobile Sessions list uses the same renderContainer onSelect callback.
  mobileList: (tk) => w.sidebar.onSelect(tk),
  // 4. Command palette session item -> app.nav.select(tk).
  palette: (tk) => w.nav.select(tk),
  // 5. Dashboard -> onNavigateThread -> nav.select(tk).
  dashboard: (tk) => w.nav.select(tk),
  // 6. Dispatch board / fork link -> nav.navigate(tk).
  dispatchBoard: (tk) => w.nav.navigate(tk),
  // 7. Notification / unread jump -> nav.navigate(tk).
  notification: (tk) => w.nav.navigate(tk),
  // 8. Browser back/forward or manual hash edit -> hashchange.
  hashChange: (tk) => w.setHash('#' + encodeURIComponent(tk)),
  // 9. New session button.
  newSession: () => w.nav.newSession(),
};
for (const [name, go] of Object.entries(entries)) {
  await w.agentBar.switchTo('coder');
  const tk = 'web:entry-' + (++n);
  if (name === 'newSession') {
    go();
    const cur = w.nav.curThread;
    await settlePending(cur);
  } else {
    go(tk);
    await settlePending(tk);
  }
  results[name] = w.snap();
}
process.stdout.write(JSON.stringify(results));
"""
    )
    for name, snap in out.items():
        assert snap["focus"] == "main", (name, snap)
        assert snap["composerSpec"] == "main", (name, snap)
        assert snap["viewKey"] == f"{snap['thread']}\0main", (name, snap)


def test_stale_history_response_from_previous_thread_does_not_leak() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
// Open A slowly, then quickly switch to B before A's /history resolves.
const pa = w.nav.open('web:a');
await w.openAndSettle('web:b', 'eval');
await w.agentBar.switchTo('coder');
// Now A's late /history arrives with focus_specialist=eval.
w.pendingHistory.get('web:a').shift().resolve('eval');
await pa;
await w.flushAgents();
process.stdout.write(JSON.stringify(w.snap()));
"""
    )
    assert out["thread"] == "web:b"
    assert out["focus"] == "coder"
    assert out["viewKey"] == "web:b\0coder"


def test_relogin_same_thread_reopens_and_defaults_to_main() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'coder' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
const sseBefore = w.sseSources.length;
// showLogin() closes the session; showApp() re-opens nav.curThread.
w.session.close();
const p = w.nav.open('web:a');
await Promise.resolve();
const pending = w.pendingHistory.get('web:a') || [];
pending.shift()?.resolve('coder');
await p;
await w.flushAgents();
const snap = w.snap();
process.stdout.write(JSON.stringify({ sseBefore, snap }));
"""
    )
    assert out["snap"]["sseCount"] > out["sseBefore"]
    assert out["snap"]["focus"] == "main"


def _app_method_grab() -> str:
    return (
        "import fs from 'node:fs';\n"
        f"const appSrc = fs.readFileSync(new URL('app.js', {_STATIC!r}), 'utf8');\n"
        "const grab = (sig) => { const s = appSrc.indexOf(sig); let d = 0, i = appSrc.indexOf('{', s); "
        "for (; i < appSrc.length; i++) { if (appSrc[i] === '{') d++; else if (appSrc[i] === '}' && --d === 0) return appSrc.slice(s, i + 1); } "
        "throw new Error(sig); };\n"
        "const Ctor = new Function('return class T {' + grab('async openGlobalSearchHit(hit, query) {') + '}')();\n"
    )


def test_global_search_hit_focuses_hit_specialist_and_survives_agents_refresh() -> None:
    out = _run_node(
        _HARNESS
        + _app_method_grab()
        + """
const w = makeWorld({ persistedFocus: 'coder' });
await w.openAndSettle('web:a');
const app = new Ctor();
app.palette = { close() {} };
app.syncInert = () => {};
app.nav = w.nav;
app.agentBar = w.agentBar;
const reveals = [];
app.findBar = { reveal: async (hit) => reveals.push(hit.doc_id) };
const hit = { thread_key: 'web:b', specialist: 'eval', doc_id: 'd1' };
const p = app.openGlobalSearchHit(hit, 'q');
await Promise.resolve();
w.pendingHistory.get('web:b').shift().resolve('coder');
await p;
// The /panels refresh kicked off by open() resolves AFTER switchTo('eval').
await w.flushAgents();
process.stdout.write(JSON.stringify({ snap: w.snap(), reveals }));
"""
    )
    assert out["snap"]["thread"] == "web:b"
    assert out["snap"]["focus"] == "eval"
    assert out["snap"]["composerSpec"] == "eval"
    assert out["reveals"] == ["d1"]


def test_global_search_hit_aborts_when_user_navigates_away_during_open() -> None:
    out = _run_node(
        _HARNESS
        + _app_method_grab()
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
const app = new Ctor();
app.palette = { close() {} };
app.syncInert = () => {};
app.nav = w.nav;
app.agentBar = w.agentBar;
const reveals = [];
app.findBar = { reveal: async (hit) => reveals.push(hit.doc_id) };
const hit = { thread_key: 'web:b', specialist: 'eval', doc_id: 'd1' };
const pHit = app.openGlobalSearchHit(hit, 'q');
await Promise.resolve();
// User clicks thread C in sidebar before B's /history resolves.
await w.openAndSettle('web:c', 'main');
w.pendingHistory.get('web:b').shift().resolve('eval');
await pHit;
await w.flushAgents();
process.stdout.write(JSON.stringify({ snap: w.snap(), reveals }));
"""
    )
    assert out["snap"]["thread"] == "web:c"
    assert out["snap"]["focus"] == "main"
    assert out["reveals"] == []


def test_same_thread_search_hit_aborts_if_user_leaves_during_switch() -> None:
    out = _run_node(
        f"import {{ FindBar }} from '{_STATIC}find_bar.js';\n"
        + _HARNESS
        + _app_method_grab()
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
const searchCalls = [];
const findBar = new FindBar(fakeDoc, {
  root: fakeDoc.createElement('div'),
  input: fakeDoc.createElement('input'),
  count: fakeDoc.createElement('span'),
}, {
  api: async (url) => {
    searchCalls.push(String(url));
    return { ok: true, json: async () => ({
      hits: [{ doc_id: 'b1', kind: 'assistant', task_id: 'tb1', specialist: 'coder', hl_start: 0, hl_end: 1 }],
    }) };
  },
  currentThread: () => w.nav.curThread,
  getFeed: () => w.feed,
  getNav: () => w.nav,
  getAgentBar: () => w.agentBar,
});
const app = new Ctor();
app.palette = { close() {} };
app.syncInert = () => {};
app.nav = w.nav;
app.agentBar = w.agentBar;
app.findBar = findBar;
// Same-thread global search hit: nav.open is skipped, switchTo('coder') awaits /control.
w.setHoldControl(true);
const pHit = app.openGlobalSearchHit({ thread_key: 'web:a', specialist: 'coder', doc_id: 'a1' }, 'hello');
await Promise.resolve();
// User opens Thread B while A's switch /control POST is still in flight.
await w.openAndSettle('web:b', 'main');
// Now A's /control POST resolves; openGlobalSearchHit must NOT call findBar.reveal on B.
w.pendingControl.shift()?.();
await pHit;
await new Promise((r) => setTimeout(r, 0));
process.stdout.write(JSON.stringify({ snap: w.snap(), searchCalls }));
"""
    )
    assert out["snap"]["thread"] == "web:b"
    assert out["snap"]["focus"] == "main", out
    assert out["searchCalls"] == [], out


def test_switch_seq_not_leaked_across_session_reset() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
w.setHoldControl(true);
const pA = w.agentBar.switchTo('coder'); // A's /control POST stays in flight
await w.openAndSettle('web:b', 'main');
const pB = w.agentBar.switchTo('eval'); // B's /control POST in flight (switchSeq=1)
// A's late POST settles: must not decrement B's in-flight switch counter.
w.pendingControl.shift()?.();
await pA;
const seqAfterLateA = w.agentBar.switchSeq;
// A stale web-broadcast 'switched' echo for coder arrives while B's eval switch is in flight.
w.agentBar.applySync({ state: 'switched', source: 'web', specialist: 'coder' });
const focusAfterStaleEcho = w.agentBar.focus;
w.pendingControl.shift()?.();
await pB;
process.stdout.write(JSON.stringify({ seqAfterLateA, focusAfterStaleEcho, finalFocus: w.agentBar.focus }));
"""
    )
    assert out["seqAfterLateA"] == 1
    assert out["focusAfterStaleEcho"] == "eval"
    assert out["finalFocus"] == "eval"


def test_refresh_agents_prunes_ghost_tabs_absent_from_snapshot() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
// A background dispatch/handoff switch event upserts a non-card specialist tab.
w.agentBar.applyEvent({
  kind: 'state_sync', seq: 10, specialist: 'top_talent', session_id: 'sess_tt',
  payload: { state: 'switched', source: 'dispatch', specialist: 'top_talent' },
});
const hadGhost = w.agentBar.agents.has('top_talent');
const p = w.nav.refreshAgents('web:a', w.agentBar.lifecycleSeq);
w.pendingAgents.shift().resolve('main');
await p;
process.stdout.write(JSON.stringify({
  hadGhost,
  ghostAfterRefresh: w.agentBar.agents.has('top_talent'),
  ghostSession: w.agentBar.sessions.has('top_talent'),
  focus: w.agentBar.focus,
}));
"""
    )
    assert out["hadGhost"] is True
    assert out["ghostAfterRefresh"] is False
    assert out["ghostSession"] is False
    assert out["focus"] == "main"


def test_refresh_agents_forwards_activity_seq_and_keeps_running_status() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
// Run c9 previously blocked (latched at seq=50 without timestamps); user replied
// and backend resumed c9 -> snapshot at activity_seq=60 reports it running.
w.threadStore.latchRun('web:a', 'c9', { status: 'blocked', seq: 50, specialist: 'coder' });
w.threadStore.latchRun('web:a', 'c8', {
  status: 'done', seq: 50, settledAt: '2026-04-01T00:00:00Z', specialist: 'coder',
});
const staleWithoutSeq = w.threadStore.isStaleRunEvent('web:a', {
  kind: 'state_sync', task_id: 'c8', payload: { state: 'running' },
});
const freshWithSeq = w.threadStore.isStaleRunEvent('web:a', {
  kind: 'state_sync', task_id: 'c8', seq: 60, payload: { state: 'running' },
});
w.agentBar.agents.delete('coder');
const p = w.nav.refreshAgents('web:a', w.agentBar.lifecycleSeq);
w.pendingAgents.shift().resolve('main', {
  activity_seq: 60,
  agents: [
    { specialist: 'main', session_id: 'sm:web:a', status: 'idle' },
    { specialist: 'coder', session_id: 'sc:web:a', task_id: 'c9', status: 'running' },
    { specialist: 'eval', session_id: 'se:web:a', task_id: 'e1', status: 'done', completed_at: '2026-04-01T00:01:00Z' },
  ],
});
await p;
const latchSeq = w.threadStore.runLatch('web:a', 'e1')?.seq || 0;
// Contrast: the same snapshot applied WITHOUT activity_seq regresses running -> done.
const barNoSeq = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });
barNoSeq.reset('web:a');
barNoSeq.refreshAgents([
  { specialist: 'coder', session_id: 'sc:web:a', task_id: 'c9', status: 'running' },
]);
const withoutSeqStatus = barNoSeq.agents.get('coder');
process.stdout.write(JSON.stringify({
  coderStatus: w.agentBar.agents.get('coder'), latchSeq, staleWithoutSeq, freshWithSeq, withoutSeqStatus,
}));
"""
    )
    assert out["coderStatus"] == "running", out
    assert out["withoutSeqStatus"] == "done", out
    assert out["latchSeq"] == 60, out
    assert out["staleWithoutSeq"] is True
    assert out["freshWithSeq"] is False


def test_agent_bar_refresh_agents_tolerates_null_or_undefined() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
const errors = [];
for (const bad of [null, undefined]) {
  try { w.agentBar.refreshAgents(bad); } catch (e) { errors.push(String(e)); }
}
process.stdout.write(JSON.stringify({ errors, focus: w.agentBar.focus, hasMain: w.agentBar.agents.has('main') }));
"""
    )
    assert out["errors"] == []
    assert out["focus"] == "main"
    assert out["hasMain"] is True


def test_mismatched_sync_does_not_rebind_bound_agent_bar() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
// A cross-thread mismatched load for web:b must not hijack web:a's AgentBar.
w.agentBar.load({
  focus_specialist: 'eval',
  agents: [{ specialist: 'eval', session_id: 'se_b', status: 'running' }],
}, 'web:b');
process.stdout.write(JSON.stringify({
  barTk: w.agentBar.threadKey,
  focus: w.agentBar.focus,
  evalSession: w.agentBar.sessions.get('eval') || '',
}));
"""
    )
    assert out["barTk"] == "web:a"
    assert out["focus"] == "coder"
    assert out["evalSession"] == "se:web:a"


def test_reclick_current_session_self_heals_unbound_agent_bar() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'coder' });
await w.openAndSettle('web:a');
await w.agentBar.switchTo('coder');
// Simulate AgentBar losing its thread binding while still viewing web:a.
w.agentBar.threadKey = '';
const p = w.nav.open('web:a');
await Promise.resolve();
w.pendingHistory.get('web:a')?.shift()?.resolve('coder');
await p;
await w.flushAgents();
process.stdout.write(JSON.stringify(w.snap()));
"""
    )
    assert out["thread"] == "web:a"
    assert out["focus"] == "main"
    assert out["composerSpec"] == "main"


def test_entry_and_reload_fire_on_focus_once_without_duplicate_cascade() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld({ persistedFocus: 'main' });
await w.openAndSettle('web:a');
const afterEntry = [...w.focusEvents];
await w.agentBar.switchTo('coder');
const p = w.nav.reloadCurrent();
await Promise.resolve();
w.pendingHistory.get('web:a')?.shift()?.resolve('main');
await p;
await w.flushAgents();
const afterReload = [...w.focusEvents];
const snap = w.snap();
process.stdout.write(JSON.stringify({ afterEntry, afterReload, snap }));
"""
    )
    assert out["afterEntry"].count("focus:main") == 1, out
    assert [e for e in out["afterReload"] if e.startswith("focus:")] == [
        "focus:main",
        "focus:coder",
    ], out
    assert out["snap"]["focus"] == "coder"
    assert out["snap"]["composerSpec"] == "coder"
    assert out["snap"]["placeholder"] == "向 coder 发送消息…"
    assert out["snap"]["viewKey"] == "web:a\0coder"
