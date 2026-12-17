"""Regressions + BFS proofs for Issue #175: session history loading vs conn.

Normal session switches (cache hit or slow network >2s) only show the history
loading indicator; they must never downgrade the global server connection to
``connecting``/``offline`` or flash "连接中断" on running turns and steps.
Real failures (cold-boot stall, /history 500/timeout, SSE error, 15s silent
watchdog) must still surface ``retry``/``offline`` and recover to ``live``.
"""

from __future__ import annotations

from tests.support import STATIC_URI, run_web_module

_FAKE_CLOCK_JS = """
function installFakeClock(start = 10000) {
  let now = start;
  let nextId = 1;
  const timers = new Map();
  Date.now = () => now;
  globalThis.setTimeout = (fn, ms = 0) => {
    const id = nextId++;
    const handle = { id, unref() { return handle; } };
    timers.set(id, { fn, at: now + Number(ms || 0) });
    return handle;
  };
  globalThis.clearTimeout = (handle) => {
    if (handle && typeof handle === 'object') timers.delete(handle.id);
    else timers.delete(handle);
  };
  return {
    now: () => now,
    pendingCount: () => timers.size,
    async advance(ms) {
      const target = now + ms;
      let guard = 0;
      while (guard++ < 500) {
        let bestId = null;
        let best = null;
        for (const [id, t] of timers) {
          if (t.at <= target && (!best || t.at < best.at)) {
            best = t;
            bestId = id;
          }
        }
        if (!best) break;
        now = best.at;
        timers.delete(bestId);
        best.fn();
        await Promise.resolve();
        await Promise.resolve();
      }
      now = target;
      await Promise.resolve();
      await Promise.resolve();
    },
  };
}
"""

_HARNESS_JS = f"""
import fs from 'node:fs';
import {{ ThreadSession }} from '{STATIC_URI}session.js';
import {{ HistoryCache }} from '{STATIC_URI}history_cache.js';
import {{ FeedView }} from '{STATIC_URI}turns.js';
import {{
  createConnectionState,
  stepConnection,
  describeConnectionUi,
}} from '{STATIC_URI}connection_state.js';
import {{ IDS }} from '{STATIC_URI}store.js';

{_FAKE_CLOCK_JS}

function makeAppHarness() {{
  const clock = installFakeClock();
  const appSrc = fs.readFileSync(new URL('app.js', '{STATIC_URI}'), 'utf8');
  const grab = (sig) => {{
    const s = appSrc.indexOf(sig);
    if (s < 0) throw new Error('missing ' + sig);
    let d = 0;
    let i = appSrc.indexOf('{{', s);
    for (; i < appSrc.length; i++) {{
      if (appSrc[i] === '{{') d++;
      else if (appSrc[i] === '}}' && --d === 0) return appSrc.slice(s, i + 1);
    }}
    throw new Error(sig);
  }};
  const byId = (doc, id) => doc.getElementById(id);
  const AppCtor = new Function(
    'stepConnection', 'describeConnectionUi', 'byId', 'IDS',
    'return class T {{'
    + grab('handleConnState(text) {{')
    + grab('scheduleDisconnectTick() {{')
    + grab('syncConnectionChrome() {{')
    + grab('showApp() {{')
    + '}}',
  )(stepConnection, describeConnectionUi, byId, IDS);
  const app = new AppCtor();
  app.doc = fakeDoc;
  app.win = {{ innerWidth: 1440 }};
  app.connState = createConnectionState();
  app.connTimer = null;
  app.runLabel = '';
  const runningLabels = [];
  const feed = makeFeedView(FeedView, {{
    onRunning: (_running, label) => runningLabels.push(String(label || '')),
  }});
  app.feed = feed;
  app.resolveInitialRoute = () => {{}};
  app.finalizeQueryRoute = () => {{}};
  app.loadStatus = async () => {{}};
  app.syncModelChip = async () => {{}};
  app.composer = {{ focus() {{}} }};
  app.slashSkills = null;
  app.notifications = null;

  const net = {{ pending: [], sources: [] }};
  const connLog = [];
  const loadingLog = [];
  const cache = new HistoryCache({{ indexedDB: null }});
  const session = new ThreadSession({{
    cache,
    fetchImpl: (url, opt) => new Promise((resolve, reject) => {{
      net.pending.push({{ url, signal: opt?.signal, resolve, reject }});
    }}),
    eventSourceFactory: (url) => {{
      const s = {{ url, closed: false, close() {{ this.closed = true; }} }};
      net.sources.push(s);
      return s;
    }},
  }});
  const handlers = {{
    onHistory: (data, meta = {{}}) => {{
      if (data) feed.applyHistory(data.turns || [], data.events || [], meta);
    }},
    onEvent: (ev) => feed.applyEvent(ev),
    onConnState: (text) => {{
      connLog.push({{ t: clock.now(), text }});
      feed.setConnectionState(text);
      app.handleConnState(text);
    }},
    onError: () => {{}},
    onLoadingChange: (active) => loadingLog.push(Boolean(active)),
  }};
  app.nav = {{
    curThread: 'web:a',
    refresh: async () => {{}},
    open: (tk) => session.open(tk, handlers),
    syncRunningUi: () => {{}},
  }};
  const snap = (tag) => {{
    const ui = describeConnectionUi(app.connState, {{ viewportWidth: 1440 }});
    const stepTexts = [...new Set(feed.turns.values())]
      .filter((v) => !v.terminal)
      .map((v) => v.steps.toggle.textContent);
    return {{
      tag,
      t: clock.now(),
      status: app.connState.status,
      bucket: app.connState.durationBucket,
      banner: ui.bannerVisible ? ui.bannerText : '',
      health: ui.healthText,
      connText: ui.connStateText,
      feedStatus: feed.connStatus,
      stepTexts,
      lastRunning: runningLabels.at(-1) || '',
    }};
  }};
  const okJson = (body, etag = '"v1"') => ({{
    ok: true,
    status: 200,
    headers: {{ get: (k) => (String(k).toLowerCase() === 'etag' ? etag : null) }},
    json: async () => body,
  }});
  const runningPayload = (tid, seq) => ({{
    epoch: 'ep-' + tid,
    activity_seq: seq,
    latest_seq: seq,
    turns: [{{
      task_id: tid, kind: 'ingress', specialist: 'main', session_id: 's1',
      status: 'running', prompt: 'run ' + tid, first_seq: seq - 1, last_seq: seq,
    }}],
    events: [
      {{ seq: seq - 1, kind: 'task_started', task_id: tid, specialist: 'main',
        payload: {{ prompt: 'run ' + tid, kind: 'ingress', status: 'running' }} }},
      {{ seq, kind: 'step', task_id: tid, specialist: 'main',
        payload: {{ step: 1, status: 'started', label: 'bash' }} }},
    ],
  }});
  const takeHistory = (frag) => {{
    const idx = net.pending.findIndex((p) => p.url.includes(frag));
    if (idx < 0) throw new Error('no pending history for ' + frag);
    return net.pending.splice(idx, 1)[0];
  }};
  return {{
    clock, app, feed, session, net, connLog, loadingLog, handlers,
    snap, okJson, runningPayload, takeHistory,
  }};
}}
"""


def test_switch_to_slow_session_keeps_live_and_steps_clean() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
const frames = [];
// Boot into A and reach live with a running tool step.
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
frames.push(h.snap('A_live'));

// Switch A -> B where B's /history takes 2.6s on the network.
const pB = h.session.open('web:b', h.handlers);
frames.push(h.snap('switch_t0'));
await h.clock.advance(1000);
frames.push(h.snap('slow_t1000'));
await h.clock.advance(1500);
frames.push(h.snap('slow_t2500'));
h.takeHistory('web%3Ab').resolve(h.okJson(h.runningPayload('tb', 20), '"b1"'));
await pB;
await h.clock.advance(0);
// B's history has rendered its running step BEFORE B's SSE onopen fires.
frames.push(h.snap('B_history_before_sse'));
h.net.sources.at(-1).onopen();
await h.clock.advance(100);
frames.push(h.snap('B_live'));
h.session.close();
process.stdout.write(JSON.stringify({ frames, connLog: h.connLog,
  loadingLog: h.loadingLog }));
"""
    )
    frames = out["frames"]
    assert [f["tag"] for f in frames] == [
        "A_live",
        "switch_t0",
        "slow_t1000",
        "slow_t2500",
        "B_history_before_sse",
        "B_live",
    ]
    assert frames[0]["stepTexts"], frames[0]
    for frame in frames:
        assert frame["status"] == "live", frame
        assert frame["banner"] == "", frame
        assert frame["health"] == "就绪", frame
        assert frame["connText"] == "已连接", frame
        assert frame["feedStatus"] == "live", frame
        for text in frame["stepTexts"]:
            assert "连接中断" not in text, frame
        assert "连接中断" not in frame["lastRunning"], frame
        assert "待同步" not in frame["lastRunning"], frame
    conn_texts = [entry["text"] for entry in out["connLog"]]
    assert set(conn_texts) <= {"live"}, conn_texts
    assert out["loadingLog"][:2] == [True, False]


def test_cached_switch_a_b_a_never_downgrades_connection() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
const frames = [];
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10), '"a1"'));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
const pWarmB = h.session.open('web:b', h.handlers);
h.takeHistory('web%3Ab').resolve(h.okJson(h.runningPayload('tb', 20), '"b1"'));
await pWarmB;
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
const afterWarm = h.connLog.length;

// A -> B -> A from memory cache while revalidation + SSE onopen lag behind.
const pA = h.session.open('web:a', h.handlers);
await h.clock.advance(0);
frames.push(h.snap('cached_A'));
h.takeHistory('web%3Aa').resolve({ ok: true, status: 304 });
await pA;
const pB = h.session.open('web:b', h.handlers);
await h.clock.advance(0);
frames.push(h.snap('cached_B'));
h.takeHistory('web%3Ab').resolve({ ok: true, status: 304 });
await pB;
await h.clock.advance(3000);
frames.push(h.snap('cached_B_t3000'));
h.session.close();
process.stdout.write(JSON.stringify({
  frames, switchConn: h.connLog.slice(afterWarm),
}));
"""
    )
    for frame in out["frames"]:
        assert frame["status"] == "live", frame
        assert frame["banner"] == "", frame
        assert frame["health"] == "就绪", frame
        assert frame["feedStatus"] == "live", frame
        for text in frame["stepTexts"]:
            assert "连接中断" not in text, frame
        assert "连接中断" not in frame["lastRunning"], frame
    switch_texts = [entry["text"] for entry in out["switchConn"]]
    assert set(switch_texts) <= {"live"}, switch_texts


def test_missing_thread_404_does_not_fake_server_disconnect() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();

const pGone = h.session.open('web:gone', h.handlers);
h.takeHistory('web%3Agone').resolve({ ok: false, status: 404 });
await pGone;
await h.clock.advance(3000);
const frame = h.snap('after_404_t3000');
h.session.close();
process.stdout.write(JSON.stringify({ frame, connLog: h.connLog }));
"""
    )
    assert out["frame"]["status"] == "live", out
    assert out["frame"]["banner"] == "", out
    assert out["frame"]["health"] == "就绪", out


def test_cold_boot_hang_shows_connecting_banner_then_recovers() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
const boot = h.snap('boot');
await h.clock.advance(1000);
const t1000 = h.snap('t1000');
await h.clock.advance(1500);
const t2500 = h.snap('t2500');
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);
const live = h.snap('live');
h.session.close();
process.stdout.write(JSON.stringify({ boot, t1000, t2500, live }));
"""
    )
    assert out["boot"]["status"] == "connecting", out
    assert out["boot"]["banner"] == "", out
    assert out["t1000"]["banner"] == "", out
    assert out["t2500"]["status"] == "connecting", out
    assert out["t2500"]["bucket"] == "long", out
    assert out["t2500"]["banner"] == "正在连接服务器…", out
    assert out["live"]["status"] == "live", out
    assert out["live"]["banner"] == "", out


def test_history_500_retry_then_exhaustion_then_self_heal() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
const seen = [];
h.app.showApp();
for (let i = 0; i < 6; i++) {
  h.takeHistory('web%3Aa').resolve({ ok: false, status: 500 });
  await h.clock.advance(0);
  seen.push(h.app.connState.status);
  await h.clock.advance(30000);
}
seen.push(h.app.connState.status);
const bannerWhileOffline = h.snap('offline').banner;
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);
const recovered = h.snap('recovered');
h.session.close();
process.stdout.write(JSON.stringify({ seen, bannerWhileOffline, recovered }));
"""
    )
    assert out["seen"][:2] == ["retry", "retry"], out
    assert out["seen"][5] == "offline", out
    assert out["seen"][6] == "offline", out
    assert out["bannerWhileOffline"] == "已断线，正在自动重连…", out
    assert out["recovered"]["status"] == "live", out
    assert out["recovered"]["banner"] == "", out


def test_sse_error_and_silent_watchdog_report_offline_and_recover() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);

// Real SSE error -> offline turns/steps + retry banner after 2s.
h.net.sources.at(-1).onerror();
const errNow = h.snap('sse_error');
await h.clock.advance(2100);
const errBanner = h.snap('sse_error_t2100');
// Backoff reconnect opens a silent socket; 15s watchdog must catch it.
await h.clock.advance(1500);
const silentCount = h.net.sources.length;
await h.clock.advance(15000);
const watchdog = h.snap('watchdog');
await h.clock.advance(3000);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);
const healed = h.snap('healed');
h.session.close();
process.stdout.write(JSON.stringify({
  errNow, errBanner, silentCount, watchdog, healed,
}));
"""
    )
    assert out["errNow"]["status"] == "retry", out
    assert out["errNow"]["feedStatus"] == "offline", out
    assert any(
        "连接中断，待重连同步" in t for t in out["errNow"]["stepTexts"]
    ), out
    assert "连接中断，待同步" in out["errNow"]["lastRunning"], out
    assert out["errBanner"]["banner"] == "连接中断，正在重连…", out
    assert out["silentCount"] == 2, out
    assert out["watchdog"]["status"] == "retry", out
    assert out["healed"]["status"] == "live", out
    assert out["healed"]["feedStatus"] == "live", out
    assert out["healed"]["banner"] == "", out


def test_missing_thread_during_retry_preserves_failure_state() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);

// 1. Real SSE failure -> retry + reconnect banner.
h.net.sources.at(-1).onerror();
await h.clock.advance(2100);
const beforeSwitch = h.snap('retry_before_404_switch');

// 2. User switches to an unsaved/deleted thread while server stream is down.
const pGone = h.session.open('web:unsaved', h.handlers);
h.takeHistory('web%3Aunsaved').resolve({ ok: false, status: 404 });
await pGone;
const afterSwitch = h.snap('after_404_during_retry');

// 3. Background revalidate 404 arriving while transport is in retry phase.
const h2 = makeAppHarness();
h2.session.cache.put('web:c', {
  epoch: 'e1', latest_seq: 5, turns: [], events: [],
}, '"v1"');
const pCached = h2.session.open('web:c', h2.handlers);
await h2.clock.advance(0);
h2.net.sources.at(-1).onerror();
await h2.clock.advance(2100);
h2.takeHistory('web%3Ac').resolve({ ok: false, status: 410 });
await pCached;
const afterRevalidate = h2.snap('after_revalidate_410_in_retry');
h.session.close();
h2.session.close();
process.stdout.write(JSON.stringify({
  beforeSwitch, afterSwitch, afterRevalidate,
}));
"""
    )
    assert out["beforeSwitch"]["status"] == "retry", out
    assert out["afterSwitch"]["status"] == "retry", out
    assert out["afterSwitch"]["banner"] == "连接中断，正在重连…", out
    assert out["afterRevalidate"]["status"] == "retry", out


def test_cold_boot_missing_thread_proves_server_reachable() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.takeHistory('web%3Aa').resolve({ ok: false, status: 404 });
await h.clock.advance(3000);
const frame = h.snap('cold_boot_404_t3000');
h.session.close();
process.stdout.write(JSON.stringify({ frame }));
"""
    )
    assert out["frame"]["status"] == "live", out
    assert out["frame"]["banner"] == "", out
    assert out["frame"]["health"] == "就绪", out


def test_show_app_reentry_when_live_keeps_live_without_timer() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.takeHistory('web%3Aa').resolve(h.okJson(h.runningPayload('ta', 10)));
await h.clock.advance(0);
h.net.sources.at(-1).onopen();
await h.clock.advance(0);
const timerBefore = h.app.connTimer;
// Re-entering showApp while already live must not reset to connecting.
h.app.showApp();
const frame = h.snap('reentry');
const timerAfter = h.app.connTimer;
await h.clock.advance(3000);
const later = h.snap('reentry_t3000');
h.session.close();
process.stdout.write(JSON.stringify({
  timerBefore, timerAfter, disconnectedAt: h.app.connState.disconnectedAt,
  frame, later,
}));
"""
    )
    assert out["timerBefore"] is None, out
    assert out["timerAfter"] is None, out
    assert out["disconnectedAt"] == 0, out
    assert out["frame"]["status"] == "live", out
    assert out["later"]["status"] == "live", out
    assert out["later"]["banner"] == "", out


def test_history_retry_timer_does_not_displace_healthy_sse() -> None:
    out = run_web_module(
        _HARNESS_JS
        + """
const h = makeAppHarness();
h.app.showApp();
h.session.noteSeq(12);
h.takeHistory('web%3Aa').resolve({ ok: false, status: 503 });
await h.clock.advance(0);
const sourcesBefore = h.net.sources.length;
// Suppose a healthy SSE stream is already attached before the stale
// history retry timer fires (e.g. catch-up reconnected in the meantime).
const existing = { url: 'existing', closed: false, close() { this.closed = true; } };
h.session.source = existing;
await h.clock.advance(5000);
const sourcesAfter = h.net.sources.length;
const stillCurrent = h.session.source === existing && !existing.closed;
const existingClosed = existing.closed;
h.session.close();
process.stdout.write(JSON.stringify({
  sourcesBefore, sourcesAfter, stillCurrent, existingClosed,
}));
"""
    )
    assert out["sourcesAfter"] == out["sourcesBefore"], out
    assert out["stillCurrent"] is True, out
    assert out["existingClosed"] is False, out


def test_production_transport_fsm_has_no_mutant_switches() -> None:
    from pathlib import Path

    src = STATIC_URI.removeprefix("file://") + "connection_state.js"

    text = Path(src).read_text(encoding="utf-8")
    for flag in (
        "legacyConnectingOnOpen",
        "legacyBlankOnMissing",
        "muteErrors",
        "noRetry",
    ):
        assert flag not in text, flag


_BFS_JS = f"""
import {{
  createConnectionState,
  stepConnection,
  describeConnectionUi,
  createTransportState,
  stepTransport,
}} from '{STATIC_URI}connection_state.js';

const CLOCKS = [10000, 11000, 12500, 14000, 26000];
const MAX_NOW = CLOCKS[CLOCKS.length - 1];
const bumpClock = (now, dt) => {{
  const target = now + dt;
  return CLOCKS.find((c) => c >= target) ?? MAX_NOW;
}};
const REAL_ERRORS = new Set(['history_err', 'sse_error', 'sse_timeout']);
const EVENTS = [
  'boot', 'switch', 'history_ok', 'history_err', 'retry_fire',
  'sse_open', 'sse_error', 'sse_timeout', 'missing', 'tick_1s', 'tick_2_5s',
];

// Test-side mutants wrap the real production stepTransport; production code
// carries zero mutant switches.
function mutantStep(kind) {{
  return (state, event) => {{
    const res = stepTransport(state, event);
    if (kind === 'legacy_open_connecting' && event?.type === 'open') {{
      return {{ ...res, effect: {{ ...res.effect, connState: 'connecting…' }} }};
    }}
    if (kind === 'legacy_missing_live' && event?.type === 'missing') {{
      return {{ ...res, effect: {{ ...res.effect, connState: 'live' }} }};
    }}
    if (kind === 'legacy_missing_blank' && event?.type === 'missing') {{
      return {{ ...res, effect: {{ ...res.effect, connState: '' }} }};
    }}
    if (kind === 'muted_errors' && res.effect.connState
      && res.effect.connState !== 'live') {{
      return {{ ...res, effect: {{ ...res.effect, connState: null }} }};
    }}
    if (kind === 'no_retry' && res.effect.retry) {{
      return {{ ...res, effect: {{ ...res.effect, retry: null }} }};
    }}
    return res;
  }};
}}

function initialWorld() {{
  return {{
    started: false,
    wm: false,
    healthy: false,
    pending: 'none',
    now: CLOCKS[0],
    tr: createTransportState(),
    conn: createConnectionState(),
  }};
}}

function allowed(w, ev) {{
  if (ev === 'boot') return !w.started;
  if (!w.started) return false;
  if (ev === 'history_ok' || ev === 'history_err') return w.pending === 'history';
  if (ev === 'missing') return w.pending !== 'retry_history';
  if (ev === 'retry_fire') return w.pending.startsWith('retry_');
  if (ev === 'sse_open' || ev === 'sse_timeout') return w.pending === 'sse';
  if (ev === 'sse_error') return w.pending === 'sse' || w.pending === 'none';
  return true;
}}

// Joint step drives ONLY the production transport + connection reducers.
function stepWorld(w, ev, step = stepTransport) {{
  let now = w.now;
  if (ev === 'tick_1s') now = bumpClock(now, 1000);
  if (ev === 'tick_2_5s') now = bumpClock(now, 2500);
  if (ev === 'tick_1s' || ev === 'tick_2_5s') {{
    return {{
      world: {{
        ...w, now,
        conn: stepConnection(w.conn, {{ type: 'tick', now }}),
      }},
      effect: {{ connState: null, retry: null }},
    }};
  }}
  let pending = w.pending;
  if (ev === 'boot' || ev === 'switch') pending = 'history';
  else if (ev === 'history_ok') pending = 'sse';
  else if (ev === 'history_err') pending = w.wm ? 'retry_sse' : 'retry_history';
  else if (ev === 'retry_fire') pending = w.pending === 'retry_sse' ? 'sse' : 'history';
  else if (ev === 'sse_open' || ev === 'missing') pending = 'none';
  else if (ev === 'sse_error' || ev === 'sse_timeout') pending = 'retry_sse';

  let tr = w.tr;
  let effect = {{ connState: null, retry: null }};
  if (ev === 'boot') {{
    effect = {{ connState: 'connecting', retry: null }};
    tr = step(tr, {{ type: 'open' }}).state;
  }} else {{
    const TR_EVENTS = {{
      switch: {{ type: 'open' }},
      history_ok: {{ type: 'history_ok' }},
      history_err: {{ type: 'history_error', hasSeq: w.wm }},
      retry_fire: {{ type: 'retry_fire', hasSeq: w.wm }},
      sse_open: {{ type: 'sse_open' }},
      sse_error: {{ type: 'sse_error' }},
      sse_timeout: {{ type: 'sse_timeout' }},
      missing: {{ type: 'missing' }},
    }};
    ({{ state: tr, effect }} = step(tr, TR_EVENTS[ev]));
  }}
  let conn = w.conn;
  if (effect.connState != null) {{
    conn = stepConnection(conn, {{
      type: 'sse', status: effect.connState, now,
    }});
  }}
  const wm = ev === 'switch' ? false : (ev === 'sse_open' ? true : w.wm);
  let healthy = w.healthy;
  if (REAL_ERRORS.has(ev)) healthy = false;
  else if (ev === 'sse_open' || (ev === 'missing' && conn.status === 'live')) {{
    healthy = true;
  }}
  return {{
    world: {{ started: true, wm, healthy, pending, now, tr, conn }},
    effect,
  }};
}}

const keyOf = (w) => JSON.stringify([
  w.started, w.wm, w.healthy, w.pending, w.now,
  w.tr.phase, w.tr.historyFailures, w.tr.sseFailures,
  w.conn.status, w.conn.disconnectedAt, w.conn.durationBucket,
]);

function isFullyLive(w) {{
  return w.tr.phase === 'live' && w.conn.status === 'live'
    && w.conn.disconnectedAt === 0 && w.conn.durationBucket === 'short';
}}

function recoveryDistance(start, step) {{
  const queue = [{{ w: start, d: 0 }}];
  const seen = new Set([keyOf(start)]);
  for (let qi = 0; qi < queue.length; qi++) {{
    const {{ w, d }} = queue[qi];
    if (isFullyLive(w)) return d;
    if (d >= 4) continue;
    for (const ev of ['switch', 'history_ok', 'retry_fire', 'sse_open']) {{
      if (!allowed(w, ev)) continue;
      const {{ world: w2 }} = stepWorld(w, ev, step);
      const k = keyOf(w2);
      if (!seen.has(k)) {{
        seen.add(k);
        queue.push({{ w: w2, d: d + 1 }});
      }}
    }}
  }}
  return Infinity;
}}

function verifyFsm(step = stepTransport) {{
  const violations = [];
  const record = (inv, detail) => {{
    if (violations.length < 12) violations.push({{ inv, ...detail }});
  }};
  const w0 = initialWorld();
  const visited = new Map([[keyOf(w0), w0]]);
  const queue = [w0];
  let edges = 0;
  let maxRecovery = 0;
  for (let qi = 0; qi < queue.length; qi++) {{
    const w = queue[qi];
    if (w.started && !isFullyLive(w)) {{
      const dist = recoveryDistance(w, step);
      if (!Number.isFinite(dist)) {{
        record('L3_no_bounded_recovery', {{
          phase: w.tr.phase, status: w.conn.status, pending: w.pending,
        }});
      }} else if (dist > maxRecovery) {{
        maxRecovery = dist;
      }}
    }}
    for (const ev of EVENTS) {{
      if (!allowed(w, ev)) continue;
      edges++;
      const {{ world: w2, effect }} = stepWorld(w, ev, step);
      const ui2 = describeConnectionUi(w2.conn, {{ viewportWidth: 1440 }});
      // S1: healthy live session must NEVER degrade on switch/history/tick.
      if (w.healthy && !REAL_ERRORS.has(ev)) {{
        if (w2.conn.status !== 'live' || ui2.bannerVisible
          || w2.conn.durationBucket !== 'short' || ui2.healthText !== '就绪') {{
          record('S1_false_disconnect', {{
            ev, from: w.conn.status, to: w2.conn.status,
            bucket: w2.conn.durationBucket, banner: ui2.bannerText,
          }});
        }}
      }}
      // S2: missing (404/410) must NEVER upgrade an active retry/offline state.
      if (ev === 'missing' && w.tr.phase === 'retry') {{
        if (effect.connState !== null || w2.conn.status === 'live'
          || w2.conn.status !== w.conn.status) {{
          record('S2_missing_erased_retry', {{
            phase: w.tr.phase, from: w.conn.status, to: w2.conn.status,
          }});
        }}
      }}
      // L1: real transport failures must emit retry/offline + bounded backoff.
      if (REAL_ERRORS.has(ev)) {{
        const okSignal = effect.connState === 'retry…'
          || (ev === 'history_err' && effect.connState === 'offline');
        const delay = effect.retry?.delayMs;
        if (!okSignal || w2.conn.status === 'live') {{
          record('L1_error_not_surfaced', {{ ev, effect }});
        }}
        if (!Number.isFinite(delay) || delay < 1500 || delay > 30000) {{
          record('L1_unbounded_retry', {{ ev, delay }});
        }}
      }}
      // L2: genuine unconnected >=2s must surface banner on tick.
      if ((ev === 'tick_1s' || ev === 'tick_2_5s')
        && w.conn.status !== 'live' && w.conn.disconnectedAt > 0
        && w2.now - w.conn.disconnectedAt >= 2000) {{
        if (w2.conn.durationBucket !== 'long' || !ui2.bannerVisible) {{
          record('L2_missing_offline_banner', {{ ev, status: w2.conn.status }});
        }}
      }}
      // L4: retry_fire must advance the pending operation out of backoff.
      if (ev === 'retry_fire' && w2.pending.startsWith('retry_')) {{
        record('L4_retry_stuck', {{ pending: w2.pending }});
      }}
      const k = keyOf(w2);
      if (!visited.has(k)) {{
        visited.set(k, w2);
        queue.push(w2);
      }}
    }}
  }}
  return {{ states: visited.size, edges, maxRecovery, violations }};
}}

const production = verifyFsm();
const mutants = {{
  legacy_open_connecting: verifyFsm(mutantStep('legacy_open_connecting')),
  legacy_missing_live: verifyFsm(mutantStep('legacy_missing_live')),
  legacy_missing_blank: verifyFsm(mutantStep('legacy_missing_blank')),
  muted_errors: verifyFsm(mutantStep('muted_errors')),
  no_retry: verifyFsm(mutantStep('no_retry')),
}};
process.stdout.write(JSON.stringify({{ production, mutants }}));
"""


def test_bfs_transport_connection_invariants_and_mutants() -> None:
    out = run_web_module(_BFS_JS)
    prod = out["production"]
    assert prod["violations"] == [], prod
    assert prod["states"] > 500, prod
    assert 1 <= prod["maxRecovery"] <= 3, prod

    mutants = out["mutants"]
    for name, result in mutants.items():
        assert result["violations"], (name, result)
    legacy_invs = {
        v["inv"] for v in mutants["legacy_open_connecting"]["violations"]
    }
    assert "S1_false_disconnect" in legacy_invs, mutants
    missing_live_invs = {
        v["inv"] for v in mutants["legacy_missing_live"]["violations"]
    }
    assert "S2_missing_erased_retry" in missing_live_invs, mutants
    missing_invs = {
        v["inv"] for v in mutants["legacy_missing_blank"]["violations"]
    }
    assert "S1_false_disconnect" in missing_invs, mutants
    muted_invs = {v["inv"] for v in mutants["muted_errors"]["violations"]}
    assert "L1_error_not_surfaced" in muted_invs, mutants
    noretry_invs = {v["inv"] for v in mutants["no_retry"]["violations"]}
    assert "L1_unbounded_retry" in noretry_invs, mutants
