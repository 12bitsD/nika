"""Formal finite-state checks + race regressions for session/static caching.

Drives the real bundled ``HistoryCache`` + ``ThreadSession`` + ``ThreadNavigator``
+ ``FeedView`` modules against a deterministic fake network/SSE harness, plus a
real Chromium CDP pass for static caching, ETag variants, Range, and IndexedDB
debounced persistence.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.support import STATIC_URI, run_web_module
from tests.support.browser import chromium_bin, spawn_chromium

_DOM_SHIM_JS = """
if (!fakeDoc.createTreeWalker) {
  fakeDoc.createTreeWalker = (root) => {
    const nodes = [];
    const walk = (el) => {
      for (const c of el.children || []) {
        if (c.nodeType === 3) { nodes.push(c); } else { walk(c); }
      }
    };
    walk(root);
    let idx = -1;
    return { nextNode: () => { idx += 1; return nodes[idx] || null; } };
  };
}
const _proto = Object.getPrototypeOf(fakeDoc.createElement('div'));
if (!_proto.normalize) _proto.normalize = function () {};
if (!_proto.replaceChildren) _proto.replaceChildren = function (...nodes) { this.children = []; this.append(...nodes); };
"""

_TRACE_RUNNER_JS = f"""
{_DOM_SHIM_JS}
const OLD_TURN = {{ task_id: 't_old', kind: 'ingress', specialist: 'main', session_id: 's1', status: 'done', prompt: 'old', first_seq: 10, last_seq: 12 }};
globalThis.history ??= {{ replaceState() {{}} }};
const OLD_EVENTS = [
  {{ seq: 10, kind: 'task_started', task_id: 't_old', specialist: 'main', session_id: 's1', payload: {{ prompt: 'old', kind: 'ingress', status: 'done' }} }},
  {{ seq: 12, kind: 'final', task_id: 't_old', specialist: 'main', session_id: 's1', payload: {{ text: 'old reply' }} }},
];
const NEW_RUNNING_TURN = {{ task_id: 't_new', kind: 'ingress', specialist: 'main', session_id: 's1', status: 'running', prompt: 'new question', first_seq: 13, last_seq: 14 }};
const EV_13 = {{ seq: 13, kind: 'task_started', task_id: 't_new', specialist: 'main', session_id: 's1', payload: {{ prompt: 'new question', kind: 'ingress', status: 'running' }} }};
const EV_14 = {{ seq: 14, kind: 'text_delta', task_id: 't_new', specialist: 'main', session_id: 's1', payload: {{ step: 1, delta: 'Hi ' }} }};
const EV_15 = {{ seq: 15, kind: 'text_delta', task_id: 't_new', specialist: 'main', session_id: 's1', payload: {{ step: 1, delta: 'world' }} }};
const EV_16 = {{ seq: 16, kind: 'final', task_id: 't_new', specialist: 'main', session_id: 's1', payload: {{ text: 'Hi world' }} }};
const EV_17_SYNC = {{ seq: 17, kind: 'state_sync', task_id: 't_new', specialist: 'main', session_id: 's1', payload: {{ state: 'stopped' }} }};
const EV_18_THREAD_SYNC = {{ seq: 18, kind: 'state_sync', task_id: '', specialist: 'main', session_id: 's1', payload: {{ state: 'notice', text: 'thread sync notice' }} }};
const SETTLED_TURN = {{ ...NEW_RUNNING_TURN, status: 'interrupted', last_seq: 17 }};
const EARLIER_TURN = {{ task_id: 't_prev', kind: 'ingress', specialist: 'main', session_id: 's1', status: 'done', prompt: 'earlier', first_seq: 2, last_seq: 3 }};
const EARLIER_EVENTS = [
  {{ seq: 2, kind: 'task_started', task_id: 't_prev', specialist: 'main', session_id: 's1', payload: {{ prompt: 'earlier', kind: 'ingress', status: 'done' }} }},
  {{ seq: 3, kind: 'final', task_id: 't_prev', specialist: 'main', session_id: 's1', payload: {{ text: 'earlier reply' }} }},
];

const tick = () => new Promise((r) => setImmediate(r));

export async function runTrace(trace, staticBase) {{
  // Cache-busted imports isolate module-level singletons (threadStore) per trace
  // without spawning a child process per state.
  const tag = '?bfs=' + Math.random().toString(36).slice(2);
  const [{{ HistoryCache }}, {{ ThreadSession }}, {{ ThreadNavigator }}, {{ ThreadListModel }}, {{ FeedView }}, {{ threadStore }}] =
    await Promise.all([
      import(staticBase + 'history_cache.js' + tag),
      import(staticBase + 'session.js' + tag),
      import(staticBase + 'thread_nav.js' + tag),
      import(staticBase + 'sidebar.js' + tag),
      import(staticBase + 'turns.js' + tag),
      import(staticBase + 'thread_store.js'),
    ]);
  // Relative imports (./thread_store.js) resolve without the query string, so
  // reset the shared singleton explicitly between traces.
  threadStore.reset();
  const cache = new HistoryCache();
  cache.put('web:a', {{ epoch: 'ep1', activity_seq: 12, latest_seq: 12, last_read_seq: 5, has_more_turns: true, turns: [OLD_TURN], events: OLD_EVENTS }}, '"v1"');
  cache.put('web:b', {{ epoch: 'epB', activity_seq: 50, latest_seq: 50, last_read_seq: 50, has_more_turns: false, turns: [{{ task_id: 'tb', kind: 'ingress', specialist: 'main', session_id: 'sb', status: 'done', prompt: 'B', first_seq: 49, last_seq: 50 }}], events: [{{ seq: 50, kind: 'final', task_id: 'tb', specialist: 'main', session_id: 'sb', payload: {{ text: 'B reply' }} }}] }}, '"vB"');

  const net = {{ pending: [], sources: [], earlierGate: null }};
  let curThread = 'web:a';
  const readReports = [];
  const noop = () => {{}};
  const feed = new FeedView(fakeDoc, fakeDoc.createElement('div'), {{
    bootStarters: () => [], onUserPrompt: noop, onRunning: noop,
    onApproval: noop, onSettled: noop,
    currentThread: () => curThread,
    onReportRead: (seq) => readReports.push({{ tk: curThread, seq }}),
  }});
  feed.reset();
  const session = new ThreadSession({{
    cache,
    fetchImpl: (url, opts) => {{
      // B's seeded cache entry is fresh (ETag "vB"): its background revalidate
      // returns 304 immediately, leaving A's in-flight /history as the pending
      // request exercised by net_* actions (including after switching to B).
      if (String(url).includes('/web%3Ab/history') || String(url).includes('/web:b/history')) {{
        return Promise.resolve({{ ok: true, status: 304, headers: {{ get: () => '"vB"' }} }});
      }}
      return new Promise((resolve) => {{
        const entry = {{ url, settled: false, resolve: (r) => {{ entry.settled = true; resolve(r); }} }};
        net.pending.push(entry);
      }});
    }},
    eventSourceFactory: (url) => {{
      const s = {{ url, close() {{ this.closed = true; }} }};
      net.sources.push(s);
      return s;
    }},
  }});
  const nav = new ThreadNavigator('web:a', {{
    doc: fakeDoc, feed, session, agentBar: null,
    api: (url) => new Promise((resolve) => {{
      net.pending.push({{ url, kind: 'earlier', resolve }});
    }}),
    model: new ThreadListModel(),
    sidebar: {{ renderContainer() {{}}, updateThreadTitle() {{}} }},
    composer: {{ activateThread() {{}}, focus() {{}}, drafts: {{ saved: new Map(), failed: new Map() }} }},
    onThreadChanged: (tk) => {{ curThread = tk; }},
    isMobile: () => false,
  }});
  const handlers = nav.sessionHandlers();
  const lastNet = () => net.pending.filter((p) => p.kind !== 'earlier' && !p.settled).pop();
  const lastEarlier = () => net.pending.filter((p) => p.kind === 'earlier').pop();
  const canMergeDelta = (a, b) => Boolean(
    a && b && a.kind === 'text_delta' && b.kind === 'text_delta' &&
    a.task_id === b.task_id && a.session_id === b.session_id &&
    a.specialist === b.specialist &&
    (a.payload?.step ?? null) === (b.payload?.step ?? null) &&
    (a.payload?.channel ?? null) === (b.payload?.channel ?? null)
  );
  const sendSse = (events) => {{
    const list = Array.isArray(events) ? events : [events];
    let prev = null;
    const emit = (ev) => session.source?.onmessage?.({{ data: JSON.stringify(ev) }});
    for (const ev of list) {{
      if (canMergeDelta(prev, ev)) {{
        prev = {{
          ...ev,
          payload: {{
            ...prev.payload,
            delta: String(prev.payload?.delta || '') + String(ev.payload?.delta || ''),
            first_seq: prev.payload?.first_seq ?? prev.seq,
          }},
        }};
      }} else {{
        if (prev) emit(prev);
        prev = ev;
      }}
    }}
    if (prev) emit(prev);
  }};

  for (const step of trace) {{
    if (step === 'open_A' || step === 'switch_B') {{
      feed.cancelCacheCatchUp?.();
      // Exercise the real ThreadNavigator.open path (resets feed, updates
      // curThread via onThreadChanged, and opens the session stream).
      void nav.open(step === 'open_A' ? 'web:a' : 'web:b');
      await tick();
    }} else if (step === 'net_200_running') {{
      if (!lastNet()) void session.open(curThread, handlers);
      await tick();
      lastNet()?.resolve({{
        ok: true, status: 200, headers: {{ get: () => '"v2"' }},
        json: async () => ({{
          epoch: 'ep1', activity_seq: 14, latest_seq: 14, last_read_seq: 5, has_more_turns: true,
          turns: [OLD_TURN, NEW_RUNNING_TURN],
          events: [...OLD_EVENTS, EV_13, EV_14],
        }}),
      }});
      await tick(); await tick();
    }} else if (step === 'net_200_settled') {{
      if (!lastNet()) void session.open(curThread, handlers);
      await tick();
      lastNet()?.resolve({{
        ok: true, status: 200, headers: {{ get: () => '"v3"' }},
        json: async () => ({{
          epoch: 'ep1', activity_seq: 18, latest_seq: 18, last_read_seq: 5, has_more_turns: true,
          turns: [OLD_TURN, SETTLED_TURN],
          events: [...OLD_EVENTS, EV_13, EV_14, EV_15, EV_17_SYNC, EV_18_THREAD_SYNC],
        }}),
      }});
      await tick(); await tick();
    }} else if (step === 'net_304') {{
      if (!lastNet()) void session.open(curThread, handlers);
      await tick();
      lastNet()?.resolve({{ ok: true, status: 304, headers: {{ get: () => '"v1"' }} }});
      await tick(); await tick();
    }} else if (step === 'net_500') {{
      if (!lastNet()) void session.open(curThread, handlers);
      await tick();
      lastNet()?.resolve({{ ok: false, status: 500, headers: {{ get: () => null }} }});
      await tick(); await tick();
    }} else if (step === 'sse_13_14') {{
      sendSse(EV_13); sendSse(EV_14);
      await tick();
    }} else if (step === 'sse_backlog_14_15') {{
      sendSse([EV_14, EV_15]);
      await tick();
    }} else if (step === 'sse_15') {{
      sendSse(EV_15);
      await tick();
    }} else if (step === 'sse_16_final') {{
      sendSse(EV_16);
      await tick();
    }} else if (step === 'sse_17_sync') {{
      sendSse(EV_17_SYNC); sendSse(EV_18_THREAD_SYNC);
      await tick();
    }} else if (step === 'sse_backlog_16_18') {{
      sendSse([EV_17_SYNC, EV_18_THREAD_SYNC]);
      await tick();
    }} else if (step === 'load_earlier') {{
      // Drive the real ThreadNavigator.loadEarlier: headers resolve immediately,
      // body json() is held until 'earlier_body' so switching threads in between
      // exercises the r.json() interleave.
      void nav.loadEarlier('t_old');
      await tick();
      const req = lastEarlier();
      if (req) {{
        req.resolve({{
          ok: true, status: 200, headers: {{ get: () => null }},
          json: () => new Promise((res) => {{
            net.earlierGate = () => res({{
              has_more_turns: false, turns: [EARLIER_TURN], events: EARLIER_EVENTS, last_read_seq: 5,
            }});
          }}),
        }});
      }}
      await tick();
    }} else if (step === 'earlier_body') {{
      net.earlierGate?.();
      await tick(); await tick();
    }} else if (step === 'user_scroll_up') {{
      feed.scroller.applyAction({{ type: 'wheel-up', canScrollUp: true }});
      feed.scroller.pinned = false;
      await tick();
    }}
  }}
  session.close();
  cache.flush?.();
  const tNew = feed.turns.get('t_new');
  const turnsInDom = [...feed.turns.keys()];
  return {{
    curThread,
    hasBInA: curThread === 'web:a' && turnsInDom.includes('tb'),
    hasAInB: curThread === 'web:b' && turnsInDom.some((id) => id !== 'tb'),
    bHasMore: curThread === 'web:b' ? Boolean(feed.historyMeta?.hasMoreTurns) : null,
    hasNewRunning: Boolean(tNew),
    tNewText: tNew ? tNew._rawText : '',
    tNewFinalized: Boolean(tNew?.finalized),
    catchUpPending: Boolean(feed.pendingCacheCatchUp),
    scrollMode: feed.scroller.state?.mode,
    firstTurn: feed.oldestTurnId?.(),
    turnCount: turnsInDom.length,
    lastSeq: session.lastSeq,
    pendingReqs: net.pending.filter((p) => !p.settled).map((p) => p.kind || p.url),
    dirtyIdbKeys: [...(cache._dirtyIdb?.keys?.() || [])],
    readReports: readReports.filter((r) => r.tk === 'web:a'),
    sysSeqCounts: (() => {{
      const m = {{}};
      for (const el of feed.sysLines) {{
        if (el._seq > 0) m[el._seq] = (m[el._seq] || 0) + 1;
      }}
      return m;
    }})(),
  }};
}}
"""

_BFS_JS = f"""
{_TRACE_RUNNER_JS}
const staticBase = {str(STATIC_URI)!r};
const ACTIONS = [
  'net_200_running', 'net_200_settled', 'net_304', 'net_500', 'sse_13_14', 'sse_backlog_14_15', 'sse_15',
  'sse_16_final', 'sse_17_sync', 'sse_backlog_16_18', 'load_earlier', 'earlier_body', 'user_scroll_up',
  'switch_B', 'open_A',
];
const seen = new Set();
const violations = {{}};
const traces = {{}};
const queue = [['open_A']];
let states = 0, edges = 0;
const MAX_DEPTH = 6;
const STATE_CAP = 2000;
let hitCap = false;

while (queue.length) {{
  const trace = queue.shift();
  const st = await runTrace(trace, staticBase);
  const key = JSON.stringify([
    st.curThread, st.turnCount, st.hasNewRunning, st.tNewText,
    st.tNewFinalized, st.catchUpPending, st.scrollMode, st.firstTurn,
    st.lastSeq, st.bHasMore, st.pendingReqs, st.dirtyIdbKeys, st.sysSeqCounts,
  ]);
  if (seen.has(key)) continue;
  seen.add(key);
  states++;

  if (st.hasNewRunning && !st.tNewFinalized && !'Hi world'.startsWith(st.tNewText)) {{
    violations.I1_STREAM_TEXT_DUPLICATED_OR_CORRUPT ??= st.tNewText;
    traces.I1_STREAM_TEXT_DUPLICATED_OR_CORRUPT ??= trace.join(' -> ');
  }}
  if (st.hasNewRunning && !trace.includes('net_200_settled') && (trace.includes('sse_15') || trace.includes('sse_backlog_14_15')) && st.tNewText !== 'Hi world') {{
    violations.I1B_STREAM_LOST_OR_DUP_AFTER_SSE15 ??= st.tNewText;
    traces.I1B_STREAM_LOST_OR_DUP_AFTER_SSE15 ??= trace.join(' -> ');
  }}
  if (st.hasBInA || st.hasAInB || (st.curThread === 'web:b' && st.bHasMore !== false)) {{
    violations.I2_CROSS_THREAD_POLLUTION ??= JSON.stringify(st);
    traces.I2_CROSS_THREAD_POLLUTION ??= trace.join(' -> ');
  }}
  if (st.catchUpPending && st.readReports.length > 0) {{
    violations.I3_UNREAD_REPORTED_DURING_CATCHUP ??= JSON.stringify(st.readReports);
    traces.I3_UNREAD_REPORTED_DURING_CATCHUP ??= trace.join(' -> ');
  }}
  if (st.curThread === 'web:a' && st.catchUpPending && trace.includes('net_304')) {{
    violations.I4_CATCHUP_STUCK_AFTER_304 ??= 'pendingCacheCatchUp=true after 304';
    traces.I4_CATCHUP_STUCK_AFTER_304 ??= trace.join(' -> ');
  }}
  if (Object.values(st.sysSeqCounts || {{}}).some((n) => n > 1)) {{
    violations.I5_SYS_LINE_DUPLICATED ??= JSON.stringify(st.sysSeqCounts);
    traces.I5_SYS_LINE_DUPLICATED ??= trace.join(' -> ');
  }}
  if (seen.size > STATE_CAP) {{ hitCap = true; break; }}
  if (trace.length - 1 >= MAX_DEPTH) continue;
  for (const act of ACTIONS) {{
    if (act === 'open_A' && st.curThread === 'web:a') continue;
    if (act === 'switch_B' && st.curThread === 'web:b') continue;
    if (act === 'earlier_body' && trace.lastIndexOf('earlier_body') >= trace.lastIndexOf('load_earlier')) continue;
    if (act === 'load_earlier' && trace.lastIndexOf('earlier_body') < trace.lastIndexOf('load_earlier')) continue;
    if (st.curThread === 'web:b' && (act.startsWith('sse_') || act === 'load_earlier')) continue;
    if ((act === 'sse_15' || act === 'sse_backlog_14_15') && !trace.includes('sse_13_14')) continue;
    if (act === 'sse_backlog_14_15' && (trace.includes('sse_backlog_14_15') || !trace.includes('net_200_running'))) continue;
    if (act === 'sse_16_final' && !trace.includes('sse_15')) continue;
    if (act === 'sse_13_14' && trace.includes('sse_13_14')) continue;
    if (act === 'sse_15' && trace.includes('sse_15')) continue;
    if (
      (act === 'net_200_running' || act === 'net_200_settled' || act === 'net_304' || act === 'net_500')
      && trace.filter((s) => s.startsWith('net_')).length >= trace.filter((s) => s === 'open_A' || s === 'switch_B').length
    ) continue;
    if (act === 'sse_16_final' && trace.includes('sse_16_final')) continue;
    if ((act === 'sse_17_sync' || act === 'sse_backlog_16_18') && !trace.includes('sse_15')) continue;
    if (act === 'net_200_running' && trace.includes('net_200_settled')) continue;
    if (act === 'sse_backlog_16_18' && trace.includes('sse_backlog_16_18')) continue;
    if (act === 'sse_17_sync' && trace.includes('sse_17_sync')) continue;
    if (act.startsWith('net_') && trace.filter((s) => s.startsWith('net_')).length >= 2) continue;
    edges++;
    queue.push([...trace, act]);
  }}
}}
process.stdout.write(JSON.stringify({{ states, edges, hitCap, violations, traces }}));
"""


def test_browser_cache_bfs_invariants() -> None:
    # Exhaustive BFS over ~2000 states: give a loaded CI runner room.
    out = run_web_module(_BFS_JS, timeout=180)
    assert out["violations"] == {}, (out["violations"], out["traces"])
    assert out["hitCap"] is False, out
    assert out["states"] >= 28, out
    assert out["edges"] >= 150, out


@pytest.mark.parametrize(
    ("trace", "want_text"),
    [
        (["open_A", "net_200_running", "sse_13_14"], "Hi "),
        (["open_A", "net_200_running", "sse_13_14", "sse_15"], "Hi world"),
    ],
)
def test_revalidate_running_turn_then_sse_replay_has_no_duplicate_delta(
    trace: list[str], want_text: str
) -> None:
    out = run_web_module(
        _TRACE_RUNNER_JS
        + f"""
const st = await runTrace({json.dumps(trace)}, {str(STATIC_URI)!r});
process.stdout.write(JSON.stringify(st));
"""
    )
    assert out["tNewText"] == want_text, out


def test_revalidate_settled_then_sse_replay_dedupes_state_sync_sys_lines() -> (
    None
):
    out = run_web_module(
        _TRACE_RUNNER_JS
        + f"""
const st = await runTrace(
  ['open_A', 'net_200_settled', 'sse_backlog_16_18'],
  {str(STATIC_URI)!r},
);
process.stdout.write(JSON.stringify(st));
"""
    )
    assert out["sysSeqCounts"].get("17") == 1, out
    assert out["sysSeqCounts"].get("18") == 1, out


def test_load_earlier_body_resolving_after_thread_switch_does_not_pollute() -> (
    None
):
    out = run_web_module(
        _TRACE_RUNNER_JS
        + f"""
const st = await runTrace(
  ['open_A', 'load_earlier', 'switch_B', 'earlier_body'],
  {str(STATIC_URI)!r},
);
process.stdout.write(JSON.stringify(st));
"""
    )
    assert out["curThread"] == "web:b", out
    assert out["hasAInB"] is False, out
    assert out["bHasMore"] is False, out


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_real_chromium_static_range_304_etag_and_idb_debounce(
    tmp_path: Path,
) -> None:
    import uvicorn
    import websockets

    from nika.im.feishu import FeishuAdapter
    from nika.runtime.events import OutputEventBus
    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    ledger = NikaLedger(tmp_path / "cdp.db")
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=None,  # type: ignore[arg-type]
                allowlist=frozenset(),
            ),
            auth=auth,
            ledger=ledger,
            event_bus=OutputEventBus(ledger),
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    chrome, browser_ws = await asyncio.to_thread(
        spawn_chromium, tmp_path / "chrome", window_size="1280,800"
    )
    dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        ws_url = ""
        async with httpx.AsyncClient(trust_env=False) as client:
            targets = (await client.get(f"{dbg_http}/json/list")).json()
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page:
                ws_url = page["webSocketDebuggerUrl"]
        assert ws_url
        base = f"http://127.0.0.1:{port}"
        async with websockets.connect(ws_url, max_size=16_000_000) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            await cdp.cmd("Page.navigate", {"url": base + "/"})
            await cdp.wait_for("document.readyState === 'complete'")
            probe = await cdp.eval(
                "(async () => {"
                "const indexHtml = await (await fetch('/')).text();"
                "const m = indexHtml.match(/\\/static\\/_v\\/([^/]+)\\/turns\\.js/);"
                "const assetUrl = m ? m[0] : '/static/turns.js';"
                "const r1 = await fetch(assetUrl, { headers: { 'Accept-Encoding': 'gzip' } });"
                "const etag1 = r1.headers.get('etag');"
                "await r1.arrayBuffer();"
                "const r304 = await fetch(assetUrl, { headers: {"
                "  'Accept-Encoding': 'gzip', 'If-None-Match': etag1 || ''"
                "} });"
                "const etag304 = r304.headers.get('etag');"
                "const rRange = await fetch('/static/turns.js', { headers: {"
                "  'Range': 'bytes=0-999', 'Accept-Encoding': 'gzip'"
                "} });"
                "const rangeBuf = await rRange.arrayBuffer();"
                "const { HistoryCache } = await import('/static/history_cache.js');"
                "let puts = 0;"
                "const origOpen = indexedDB.open.bind(indexedDB);"
                "const cache = new HistoryCache({ dbName: 'cdp-debounce-probe' });"
                "const origTx = cache._runTransaction.bind(cache);"
                "cache._runTransaction = (db, work) => { puts++; return origTx(db, work); };"
                "for (let i = 0; i < 5; i++) {"
                "  cache.put('web:cdp', { epoch: 'e1', latest_seq: i, turns: [{ task_id: 't' + i }], events: [] }, '\"e' + i + '\"');"
                "}"
                "const putsImmediate = puts;"
                "window.dispatchEvent(new Event('pagehide'));"
                "await new Promise((r) => setTimeout(r, 150));"
                "const putsAfterPagehide = puts;"
                "const roundtrip = await new HistoryCache({ dbName: 'cdp-debounce-probe' }).get('web:cdp');"
                "cache.clear();"
                "return {"
                "  assetUrl, etag1, status304: r304.status, etag304,"
                "  rangeStatus: rRange.status,"
                "  rangeEncoding: rRange.headers.get('content-encoding'),"
                "  rangeLen: rangeBuf.byteLength,"
                "  putsImmediate, putsAfterPagehide,"
                "  persistedSeq: roundtrip?.data?.latest_seq ?? null,"
                "};"
                "})()"
            )
            assert probe["assetUrl"].startswith("/static/_v/"), probe
            assert probe["etag1"] and probe["etag1"].endswith('-gzip"'), probe
            assert probe["status304"] == 304, probe
            assert probe["etag304"] == probe["etag1"], probe
            assert probe["rangeStatus"] == 206, probe
            assert probe["rangeEncoding"] is None, probe
            assert probe["rangeLen"] == 1000, probe
            assert probe["putsImmediate"] == 0, probe
            assert probe["putsAfterPagehide"] == 1, probe
            assert probe["persistedSeq"] == 4, probe
            assert cdp.exceptions == []
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait, 5)
        await ledger.close()


def test_revalidate_then_merged_sse_delta_frame_does_not_duplicate() -> None:
    out = run_web_module(
        _TRACE_RUNNER_JS
        + f"""
const st = await runTrace(
  ['open_A', 'net_200_running', 'sse_13_14', 'sse_backlog_14_15'],
  {str(STATIC_URI)!r},
);
process.stdout.write(JSON.stringify(st));
"""
    )
    assert out["tNewText"] == "Hi world", out


def test_idb_debounced_write_does_not_resurrect_after_invalidate() -> None:
    out = run_web_module(
        f"""
        import {{ HistoryCache }} from '{STATIC_URI}history_cache.js';
        const store = new Map();
        const req = (val) => {{
          const r = {{ result: val, onsuccess: null, onerror: null }};
          queueMicrotask(() => r.onsuccess?.({{ target: r }}));
          return r;
        }};
        const idb = {{
          open: () => {{
            const r = {{ onupgradeneeded: null, onsuccess: null, result: {{
              objectStoreNames: {{ contains: () => true }},
              transaction: () => {{
                const tx = {{ oncomplete: null, onabort: null, onerror: null,
                  objectStore: () => ({{
                    put: (v) => {{ store.set(v.threadKey, v); }},
                    delete: (k) => {{ store.delete(k); }},
                    get: (k) => req(store.get(k)),
                    count: () => req(store.size),
                    getAllKeys: () => req([...store.keys()]),
                  }}),
                }};
                queueMicrotask(() => tx.oncomplete?.());
                return tx;
              }},
            }} }};
            queueMicrotask(() => r.onsuccess?.({{ target: r }}));
            return r;
          }},
        }};
        const c = new HistoryCache({{ indexedDB: idb, storage: null }});
        c.put('web:gone', {{ epoch: 'e1', latest_seq: 3, turns: [{{ task_id: 't1' }}], events: [] }}, '"e1"');
        c.invalidate('web:gone');
        await new Promise((r) => setTimeout(r, 380));
        await c.flush();
        const fresh = await new HistoryCache({{ indexedDB: idb, storage: null }}).get('web:gone');
        process.stdout.write(JSON.stringify({{ hasKey: store.has('web:gone'), fresh: Boolean(fresh) }}));
        """
    )
    assert out == {"hasKey": False, "fresh": False}, out


def _formal_running_history_revalidate_sse_case(
    tid: str, raw_events: list, sse_tail: list
) -> dict:
    from types import SimpleNamespace

    from nika.contracts import TaskKind, TaskStatus
    from nika.runtime.events import _event_wire_dict
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events
    from nika.web.http_sse import _merge_delta_run

    HISTORY_CACHE.clear()
    task = SimpleNamespace(
        task_id=tid,
        kind=TaskKind.INGRESS,
        status=TaskStatus.RUNNING,
        updated_at="2026-05-06T00:00:10+00:00",
    )
    hist_events = merge_windowed_events([task], raw_events)
    sse_frame = _event_wire_dict(_merge_delta_run(sse_tail))
    HISTORY_CACHE.clear()
    turn = {
        "task_id": tid,
        "kind": "ingress",
        "specialist": "main",
        "session_id": f"s_{tid}",
        "status": "running",
        "prompt": "q",
        "first_seq": raw_events[0].seq,
        "last_seq": raw_events[-1].seq,
    }
    latest_seq = raw_events[-1].seq
    out: dict[str, Any] = run_web_module(
        _TRACE_RUNNER_JS
        + f"""
const staticBase = {str(STATIC_URI)!r};
const tag = '?reval=' + Math.random().toString(36).slice(2);
const [{{ HistoryCache }}, {{ ThreadSession }}, {{ ThreadNavigator }}, {{ ThreadListModel }}, {{ FeedView }}] =
  await Promise.all([
    import(staticBase + 'history_cache.js' + tag),
    import(staticBase + 'session.js' + tag),
    import(staticBase + 'thread_nav.js' + tag),
    import(staticBase + 'sidebar.js' + tag),
    import(staticBase + 'turns.js' + tag),
  ]);
const cache = new HistoryCache();
let pending = [];
let source = null;
const noop = () => {{}};
const feed = new FeedView(fakeDoc, fakeDoc.createElement('div'), {{
  bootStarters: () => [], onUserPrompt: noop, onRunning: noop,
  onApproval: noop, onSettled: noop, currentThread: () => 'web:a',
}});
feed.reset();
const session = new ThreadSession({{
  cache,
  fetchImpl: (url) => new Promise((resolve) => {{ pending.push({{ url, resolve }}); }}),
  eventSourceFactory: () => {{ source = {{ close() {{}} }}; return source; }},
}});
const nav = new ThreadNavigator('web:a', {{
  doc: fakeDoc, feed, session, agentBar: null,
  api: async () => ({{ ok: true, headers: {{ get: () => null }}, json: async () => ({{}}) }}),
  model: new ThreadListModel(),
  sidebar: {{ renderContainer() {{}}, updateThreadTitle() {{}} }},
  composer: {{ activateThread() {{}}, focus() {{}}, drafts: {{ saved: new Map(), failed: new Map() }} }},
  isMobile: () => false,
}});
const settleTick = () => new Promise((r) => setImmediate(r));
const histBody = {{
  epoch: 'ep1', activity_seq: {latest_seq}, latest_seq: {latest_seq}, last_read_seq: 0,
  has_more_turns: false, turns: [{json.dumps(turn)}], events: {json.dumps(hist_events)},
}};
// Cold open -> serves /history snapshot of the running task.
void nav.open('web:a');
await settleTick(); await settleTick();
pending.shift()?.resolve({{
  ok: true, status: 200, headers: {{ get: () => '"h1"' }},
  json: async () => histBody,
}});
await settleTick(); await settleTick(); await settleTick();
// Warm re-open -> serves cached snapshot then revalidates over HTTP (200).
void nav.open('web:a');
await settleTick(); await settleTick();
while (pending.length) {{
  pending.shift()?.resolve({{
    ok: true, status: 200, headers: {{ get: () => '"h2"' }},
    json: async () => histBody,
  }});
  await settleTick();
}}
await settleTick(); await settleTick(); await settleTick();
const afterRevalidate = feed.turns.get({json.dumps(tid)})?._rawText || '';
// SSE reconnect replays a coalesced delta run straddling the history watermark.
source?.onmessage?.({{ data: JSON.stringify({json.dumps(sse_frame)}) }});
await settleTick();
const afterSse = feed.turns.get({json.dumps(tid)})?._rawText || '';
session.close();
process.stdout.write(JSON.stringify({{ afterRevalidate, afterSse }}));
"""
    )
    return out


def test_formal_running_multistep_revalidate_then_merged_sse_no_duplicate() -> (
    None
):
    from nika.contracts import OutputEvent, OutputEventKind

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key="web:a",
            task_id="t_fmulti",
            session_id="s_t_fmulti",
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    raw = [
        _ev(20, "task_started", {"prompt": "q", "kind": "ingress"}),
        _ev(21, "step", {"step": 1, "status": "running", "attempt": 1}),
        _ev(22, "text_delta", {"step": 1, "attempt": 1, "delta": "First."}),
        _ev(23, "step", {"step": 2, "status": "running", "attempt": 1}),
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "Second."}),
    ]
    tail = [
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "Second."}),
        _ev(26, "text_delta", {"step": 2, "attempt": 1, "delta": " More."}),
    ]
    out = _formal_running_history_revalidate_sse_case("t_fmulti", raw, tail)
    assert out["afterRevalidate"] == "First.\n\nSecond.", out
    assert out["afterSse"] == "First.\n\nSecond. More.", out


def test_formal_running_retry_attempt_revalidate_then_merged_sse_no_duplicate() -> (
    None
):
    from nika.contracts import OutputEvent, OutputEventKind

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key="web:a",
            task_id="t_fretry",
            session_id="s_t_fretry",
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress"}),
        _ev(11, "step", {"step": 1, "status": "running", "attempt": 1}),
        _ev(12, "text_delta", {"step": 1, "attempt": 1, "delta": "ab"}),
        _ev(13, "step", {"step": 1, "status": "retry", "attempt": 2}),
        _ev(14, "text_delta", {"step": 1, "attempt": 2, "delta": "ab"}),
    ]
    tail = [
        _ev(14, "text_delta", {"step": 1, "attempt": 2, "delta": "ab"}),
        _ev(15, "text_delta", {"step": 1, "attempt": 2, "delta": "ef"}),
    ]
    out = _formal_running_history_revalidate_sse_case("t_fretry", raw, tail)
    assert out["afterRevalidate"] == "abab", out
    assert out["afterSse"] == "ababef", out
