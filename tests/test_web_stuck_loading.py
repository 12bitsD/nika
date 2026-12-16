"""Regressions for Web Studio hanging on connecting / loading session.

Covers:
- NikaLedger synchronous SQLite reads starving the asyncio event loop.
- Global / thread SSE replay decoding non-lifecycle payloads and leaving stale
  overflow queues full.
- ThreadSession hanging forever when /history or EventSource never settles.
- NotificationController resuming global SSE from a stale cursor or ignoring
  events after a server epoch/seq reset.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.http_sse import _global_sse_event_stream, _live_sse_event_stream
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _fake_request() -> Any:
    async def _not_disconnected() -> bool:
        return False

    return cast(Any, SimpleNamespace(is_disconnected=_not_disconnected))


def _seed_raw_events(db_path: Path, rows: list[tuple[Any, ...]]) -> None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO output_events("
            "thread_key, task_id, session_id, specialist, kind, "
            "payload_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


async def test_read_fast_and_locked_reads_run_off_event_loop(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "offloop.db")
    try:
        assert ledger._read_conn is not None
        runners: list[
            Callable[[Callable[[Any], int]], Coroutine[Any, Any, int]]
        ] = [
            lambda fn: ledger._read_fast(fn),
            lambda fn: ledger._locked(lambda: fn(ledger._conn)),
        ]
        for runner in runners:
            entered = threading.Event()
            release = threading.Event()

            def _slow_read(
                conn: Any,
                entered: threading.Event = entered,
                release: threading.Event = release,
            ) -> int:
                entered.set()
                release.wait(0.4)
                return int(conn.execute("SELECT 1").fetchone()[0])

            task = asyncio.create_task(runner(_slow_read))
            t0 = time.perf_counter()
            await asyncio.sleep(0)
            stalled_inline = entered.is_set() and not task.done()
            elapsed = time.perf_counter() - t0
            release.set()
            assert await task == 1
            assert stalled_inline, (
                "SQLite read executed inline on the asyncio event loop"
            )
            assert elapsed < 0.1
    finally:
        await ledger.close()


async def test_global_sse_replay_ignores_non_lifecycle_payload_json(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "global.db"
    ledger = NikaLedger(db_path)
    try:
        await ledger.ensure_thread("web:g", "web")
        rows: list[tuple[Any, ...]] = [
            (
                "web:g",
                "t1",
                "s1",
                "coder",
                "step",
                "{not-valid-json-payload",
                "2026-01-01T00:00:00+00:00",
            )
            for _ in range(450)
        ]
        rows.append(
            (
                "web:g",
                "t1",
                "s1",
                "coder",
                "final",
                json.dumps({"text": "secret body", "alert_reason": "done"}),
                "2026-01-01T00:00:01+00:00",
            )
        )
        _seed_raw_events(db_path, rows)
        bus = OutputEventBus(ledger)
        gen = _global_sse_event_stream(
            bus, ledger, _fake_request(), after_seq=1, max_events=2
        )
        frames: list[str] = []
        try:
            async for chunk in gen:
                frames.append(chunk.decode())
                if "activity_snapshot" in chunk.decode():
                    break
        finally:
            await gen.aclose()
        joined = "".join(frames)
        assert '"kind": "final"' in joined
        assert "secret body" not in joined
    finally:
        await ledger.close()


async def test_thread_overflow_replay_purges_stale_queue(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "overflow.db")
    bus = OutputEventBus(ledger)
    try:
        async with bus.subscribe("web:busy") as queue:
            for i in range(300):
                await bus.emit(
                    thread_key="web:busy",
                    task_id="t1",
                    session_id="s1",
                    specialist="coder",
                    kind="step",
                    payload={"step": 1, "i": i},
                )
            assert queue.full()
            chunks: list[bytes] = []
            async for chunk in _live_sse_event_stream(
                bus,
                "web:busy",
                _fake_request(),
                queue,
                last_seq=0,
                max_events=10,
            ):
                chunks.append(chunk)
            assert len(chunks) == 10
            assert queue.empty(), (
                "Overflow replay left 256 stale events in the subscriber "
                "queue, forcing immediate re-overflow"
            )
    finally:
        await ledger.close()


_FAKE_TIMERS_JS = """
function installFakeTimers() {
  let now = 1000;
  let nextId = 1;
  const timers = new Map();
  globalThis.setTimeout = (fn, ms = 0) => {
    const id = nextId++;
    timers.set(id, { fn, at: now + Number(ms || 0) });
    return id;
  };
  globalThis.clearTimeout = (id) => { timers.delete(id); };
  globalThis.setInterval = (fn, ms = 0) => {
    const id = nextId++;
    timers.set(id, { fn, at: now + Number(ms || 0), every: Number(ms || 1) });
    return id;
  };
  globalThis.clearInterval = (id) => { timers.delete(id); };
  return {
    advance(ms) {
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
        if (best.every) best.at = now + best.every;
        else timers.delete(bestId);
        best.fn();
      }
      now = target;
    },
  };
}
"""


def test_history_fetch_timeout_schedules_retry_and_ends_loading() -> None:
    out = _run_node(
        f"""
import {{ ThreadSession }} from '{_STATIC}session.js';
{_FAKE_TIMERS_JS}
const timers = installFakeTimers();
const states = [];
const loading = [];
const errors = [];
let abortedCount = 0;
let calls = 0;
const fetchImpl = (_url, opts) => {{
  calls += 1;
  return new Promise((_resolve, reject) => {{
    opts.signal.addEventListener('abort', () => {{
      abortedCount += 1;
      const err = new Error('aborted');
      err.name = 'AbortError';
      reject(err);
    }});
  }});
}};
const session = new ThreadSession({{
  fetchImpl,
  eventSourceFactory: () => ({{ close() {{}} }}),
}});
const origError = console.error;
console.error = () => {{}};
session.open('web:hang', {{
  onConnState: (s) => states.push(s),
  onLoadingChange: (v) => loading.push(v),
  onError: (m) => errors.push(m),
  onHistory: () => {{}},
  onEvent: () => {{}},
}});
const p = (async () => {{
  for (let i = 0; i < 6; i += 1) {{
    timers.advance(40000);
    await Promise.resolve();
    await Promise.resolve();
  }}
}})();
await p;
console.error = origError;
console.log(JSON.stringify({{ calls, abortedCount, states, loading, errors }}));
"""
    )
    assert out["abortedCount"] >= 1, "Hung /history fetch was never timed out"
    assert out["loading"] == [True, False]
    assert "连接失败" in out["states"]


def test_sse_connect_watchdog_recovers_from_silent_socket() -> None:
    out = _run_node(
        f"""
import {{ ThreadSession }} from '{_STATIC}session.js';
{_FAKE_TIMERS_JS}
const timers = installFakeTimers();
const states = [];
const sources = [];
const fetchImpl = async () => ({{
  ok: true,
  json: async () => ({{ events: [], turns: [], latest_seq: 5 }}),
}});
const session = new ThreadSession({{
  fetchImpl,
  eventSourceFactory: (url) => {{
    const src = {{ url, closed: false, close() {{ this.closed = true; }} }};
    sources.push(src);
    return src;
  }},
}});
session.open('web:silent', {{
  onConnState: (s) => states.push(s),
  onLoadingChange: () => {{}},
  onError: () => {{}},
  onHistory: () => {{}},
  onEvent: () => {{}},
}});
await Promise.resolve();
await Promise.resolve();
await Promise.resolve();
timers.advance(20000);
await Promise.resolve();
const firstClosed = sources[0]?.closed === true;
const count = sources.length;
if (sources[1]) sources[1].onopen?.();
console.log(JSON.stringify({{ count, firstClosed, states }}));
"""
    )
    assert out["firstClosed"], "Silent EventSource was never closed by watchdog"
    assert out["count"] >= 2, "Session never reconnected after silent SSE"
    assert out["states"][-1] == "live"


def test_notifications_leader_skips_stale_cursor_and_resets_on_seq_rewind() -> (
    None
):
    out = _run_node(
        f"""
import {{ NotificationController }} from '{_STATIC}notifications.js';
const store = new Map([
  ['nika.notify.last_seq', '9000000'],
  ['nika.notify.last_ts', String(Date.now() - 3600_000)],
]);
const urls = [];
const sources = [];
const win = {{
  localStorage: {{
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
  }},
  addEventListener() {{}},
  navigator: {{ locks: {{ request: (_n, fn) => {{ void fn(); }} }} }},
  EventSource: class {{
    constructor(url) {{ this.url = url; this.listeners = {{}}; sources.push(this); urls.push(url); }}
    addEventListener(k, fn) {{ this.listeners[k] = fn; }}
    close() {{}}
  }},
}};
const doc = {{ getElementById: () => null, addEventListener() {{}}, visibilityState: 'visible', hasFocus: () => true }};
const ctrl = new NotificationController({{ doc, win, getCurrentThread: () => '' }});
ctrl.start();
ctrl.cursor = 9000000;
ctrl.closeStream();
void ctrl.runLeader();
const url = urls[urls.length - 1];
const snapHandler = sources[sources.length - 1].listeners.activity_snapshot;
snapHandler({{ data: JSON.stringify({{ epoch: 'new-epoch', cursor: 42, tasks: [] }}) }});
sources[sources.length - 1].onmessage({{ data: JSON.stringify({{ seq: 43, thread_key: 'web:x', task_id: 't1', kind: 'task_started', specialist: 'main', payload: {{}} }}) }});
console.log(JSON.stringify({{ url, cursor: ctrl.cursor, running: ctrl.state.cards.get('web:x')?.running.size || 0 }}));
"""
    )
    assert "after_seq=9000000" not in out["url"]
    assert out["cursor"] == 43
    assert out["running"] == 1
