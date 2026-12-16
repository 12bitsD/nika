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
import contextlib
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
        assert ledger._read_conns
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
const delays = [];
const origSetTimeout = globalThis.setTimeout;
let recovered = false;
let historyLoaded = 0;
let abortedCount = 0;
const fetchImpl = (_url, opts) => {{
  if (recovered) {{
    return Promise.resolve({{
      ok: true,
      json: async () => ({{ events: [], turns: [], latest_seq: 7 }}),
    }});
  }}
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
  eventSourceFactory: () => {{
    const s = {{ close() {{}} }};
    queueMicrotask(() => s.onopen?.());
    return s;
  }},
}});
const origError = console.error;
console.error = () => {{}};
session.open('web:hang', {{
  onConnState: (s) => states.push(s),
  onLoadingChange: (v) => loading.push(v),
  onError: (m) => errors.push(m),
  onHistory: () => {{ historyLoaded += 1; }},
  onEvent: () => {{}},
}});
const flush = async () => {{
  for (let i = 0; i < 4; i += 1) await Promise.resolve();
}};
for (let i = 0; i < 9; i += 1) {{
  timers.advance(16000);
  await flush();
  if (session.reconnectTimer !== null) {{
    // Advance to the scheduled retry (or cap check).
    timers.advance(30000);
    await flush();
  }}
}}
const loadingAfterBurst = loading.slice();
const abortedAfterBurst = abortedCount;
recovered = true;
timers.advance(20000);
await flush();
timers.advance(35000);
await flush();
console.error = origError;
console.log(JSON.stringify({{
  abortedCount: abortedAfterBurst, states, loading: loadingAfterBurst,
  errors, historyLoaded,
}}));
"""
    )
    assert out["abortedCount"] >= 8, (
        "Retries stopped permanently instead of continuing with capped backoff"
    )
    assert out["loading"] == [True, False]
    assert out["historyLoaded"] == 1, "Session did not self-heal after recovery"
    assert out["states"][-1] == "live"


def test_history_retry_with_prior_seq_ends_loading_before_reconnect() -> None:
    out = _run_node(
        f"""
import {{ ThreadSession }} from '{_STATIC}session.js';
{_FAKE_TIMERS_JS}
const timers = installFakeTimers();
const loading = [];
let connected = false;
const session = new ThreadSession({{
  fetchImpl: async () => ({{ ok: false, status: 503 }}),
  eventSourceFactory: () => {{
    connected = true;
    return {{ close() {{}} }};
  }},
}});
session.open('web:prior', {{
  onConnState: () => {{}},
  onLoadingChange: (v) => loading.push(v),
  onError: () => {{}},
  onHistory: (d) => {{ session.noteSeq(d.latest_seq); }},
  onEvent: () => {{}},
}});
await Promise.resolve();
await Promise.resolve();
session.noteSeq(12);
timers.advance(5000);
await Promise.resolve();
console.log(JSON.stringify({{ loading, connected }}));
"""
    )
    assert out["connected"] is True
    assert out["loading"] == [True, False]


async def test_task_event_queries_use_composite_index_not_full_scans(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "idx.db")
    try:
        await ledger.ensure_thread("web:target", "web")
        rows: list[tuple[Any, ...]] = []
        for i in range(30_000):
            rows.append(
                (
                    f"web:t{i % 30}",
                    f"task_{i % 300}",
                    "s1",
                    "coder",
                    "step",
                    '{"step":1}',
                    "2026-01-01T00:00:00+00:00",
                )
            )
        dispatch_ids: list[str] = []
        for i in range(10):
            created = await ledger.create_card_agent_task(
                _child_spec("web:target", f"disp_{i}")
            )
            assert created is not None
            dispatch_ids.append(created.task_id)
            rows.append(
                (
                    "web:target",
                    created.task_id,
                    "s1",
                    "coder",
                    "task_started",
                    '{"kind":"dispatch"}',
                    "2026-01-01T00:00:01+00:00",
                )
            )
        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev-idx",
                "web",
                "web:target",
                "hi",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        target_tid = dec.task.task_id
        rows.append(
            (
                "web:target",
                target_tid,
                "s1",
                "main",
                "final",
                '{"alert_reason":"done"}',
                "2026-01-01T00:00:02+00:00",
            )
        )
        _seed_raw_events(tmp_path / "idx.db", rows)

        steps = {"has": 0, "started": 0, "ranges": 0}

        def _make_counter(key: str) -> Callable[[], int]:
            def _count() -> int:
                steps[key] += 1
                return 0

            return _count

        conns = [*ledger._read_conns, ledger._conn]
        for c in conns:
            c.set_progress_handler(_make_counter("has"), 100)
        try:
            assert await ledger.has_output_event(target_tid, "final")
        finally:
            for c in conns:
                c.set_progress_handler(None, 0)

        for c in conns:
            c.set_progress_handler(_make_counter("started"), 100)
        try:
            started = await ledger.get_task_started_map(
                "web:target", dispatch_ids
            )
            assert len(started) == 10
        finally:
            for c in conns:
                c.set_progress_handler(None, 0)

        for c in conns:
            c.set_progress_handler(_make_counter("ranges"), 100)
        try:
            ranges = await ledger.task_output_seq_ranges(
                "web:target", dispatch_ids
            )
            assert len(ranges) == 10
        finally:
            for c in conns:
                c.set_progress_handler(None, 0)

        # A full scan of 30k output_events costs >300k VM steps; composite
        # index seeks over 10 tasks cost well under 5k VM steps.
        assert steps["has"] < 5_000, f"has_output_event VM steps={steps['has']}"
        assert steps["started"] < 10_000, (
            f"get_task_started_map VM steps={steps['started']}"
        )
        assert steps["ranges"] < 15_000, (
            f"task_output_seq_ranges VM steps={steps['ranges']}"
        )
    finally:
        await ledger.close()


def _child_spec(thread_key: str, call_id: str) -> Any:
    from nika.contracts import TaskKind
    from nika.storage.ledger_records import ChildTaskSpec

    return ChildTaskSpec(
        parent_task_id="parent",
        origin_event_id="origin",
        origin_call_id=call_id,
        thread_key=thread_key,
        kind=TaskKind.DISPATCH,
        specialist="coder",
        depth=0,
        prompt="work",
    )


async def test_slow_read_does_not_head_of_line_block_other_reads(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "pool.db")
    try:
        await ledger.ensure_thread("web:pool", "web")
        entered = threading.Event()
        release = threading.Event()

        def _slow(_conn: Any) -> int:
            entered.set()
            release.wait(3.0)
            return 1

        slow_task = asyncio.create_task(ledger._read_fast(_slow))
        try:
            assert await asyncio.to_thread(entered.wait, 1.0)
            # Metadata reads and writes must proceed while one reader is stuck.
            await asyncio.wait_for(ledger.get_thread("web:pool"), timeout=0.5)
            await asyncio.wait_for(ledger.list_threads(), timeout=0.5)
            await asyncio.wait_for(
                ledger.list_attention_tasks(), timeout=0.5
            )
            await asyncio.wait_for(
                ledger.get_card_agents("web:pool"), timeout=0.5
            )
        finally:
            release.set()
            await slow_task
    finally:
        await ledger.close()


async def test_cancelled_queued_read_is_dequeued_and_close_is_prompt(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "cancel.db")
    entered = threading.Barrier(5)
    release = threading.Event()
    ran_queued = False

    def _blocker(_conn: Any) -> int:
        with contextlib.suppress(threading.BrokenBarrierError):
            entered.wait(timeout=2.0)
        release.wait(3.0)
        return 1

    blockers = [
        asyncio.create_task(ledger._read_fast(_blocker)) for _ in range(4)
    ]

    def _queued(_conn: Any) -> int:
        nonlocal ran_queued
        ran_queued = True
        return 2

    queued = asyncio.create_task(ledger._read_fast(_queued))
    try:
        # Wait until all 4 workers have started; queued task is now waiting.
        await asyncio.sleep(0.05)
        queued.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await queued
        release.set()
        await asyncio.gather(*blockers)
        assert not ran_queued, "Cancelled read still executed on worker"
    finally:
        release.set()
        entered.abort()
        await asyncio.gather(*blockers, return_exceptions=True)

    # Queued reads on close must not delay shutdown.
    release2 = threading.Event()

    def _slow_close(_conn: Any) -> int:
        release2.wait(2.0)
        return 1

    t_slow = asyncio.create_task(ledger._read_fast(_slow_close))
    await asyncio.sleep(0.05)
    release2.set()
    await asyncio.wait_for(ledger.close(), timeout=1.0)
    await asyncio.gather(t_slow, return_exceptions=True)


async def test_dispatch_started_at_filters_state_sync_in_sql(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "board.db"
    ledger = NikaLedger(db_path)
    try:
        from nika.runtime.dispatch_view import build_dispatch_board

        spec = _child_spec("web:board", "call-1")
        task = await ledger.create_card_agent_task(spec)
        await ledger.mark_task_running(task.task_id)
        _seed_raw_events(
            db_path,
            [
                (
                    "web:board",
                    task.task_id,
                    "s1",
                    "coder",
                    "step",
                    "{broken-step-json",
                    "2026-01-01T00:00:00+00:00",
                ),
                (
                    "web:board",
                    task.task_id,
                    "s1",
                    "coder",
                    "state_sync",
                    json.dumps(
                        {
                            "state": "running",
                            "started_at": "2026-01-01T00:00:01+00:00",
                        }
                    ),
                    "2026-01-01T00:00:01+00:00",
                ),
            ],
        )
        board = await build_dispatch_board(
            ledger, "web:board", include_started_at=True
        )
        assert board["dispatch_tasks"][0]["started_at"] == (
            "2026-01-01T00:00:01+00:00"
        )
    finally:
        await ledger.close()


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


async def test_close_with_queued_pending_reads_does_not_deadlock(
    tmp_path: Path,
) -> None:
    import faulthandler

    ledger = NikaLedger(tmp_path / "deadlock.db")
    started = threading.Barrier(4)
    release = threading.Event()

    def _occupy(_conn: Any) -> int:
        with contextlib.suppress(threading.BrokenBarrierError):
            started.wait(timeout=1.0)
        release.wait(2.0)
        return 1

    workers = [
        asyncio.create_task(ledger._read_fast(_occupy)) for _ in range(4)
    ]
    await asyncio.sleep(0.05)
    queued = [
        asyncio.create_task(ledger._read_fast(lambda _c: 2)) for _ in range(2)
    ]
    await asyncio.sleep(0.05)
    assert len(ledger._pending_reads) >= 2
    # If close() deadlocks on _pending_reads_lock, dump stacks and fail fast
    # instead of hanging the entire CI job.
    faulthandler.dump_traceback_later(5.0, exit=True)
    try:
        await asyncio.wait_for(ledger.close(), timeout=2.5)
    finally:
        faulthandler.cancel_dump_traceback_later()
        release.set()
        started.abort()
        await asyncio.gather(*workers, *queued, return_exceptions=True)


async def test_pooled_readers_open_wal_descriptors_upfront(
    tmp_path: Path,
) -> None:
    import os

    fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    ledger = NikaLedger(tmp_path / "fds.db")
    try:
        await ledger.ensure_thread("web:fd", "web")
        before = len(os.listdir(fd_dir))
        await asyncio.gather(*(ledger.get_thread("web:fd") for _ in range(24)))
        after = len(os.listdir(fd_dir))
        assert after - before <= 1, (
            f"Pooled readers opened {after - before} fds lazily on first "
            "concurrent read instead of at ledger init"
        )
    finally:
        await ledger.close()


async def test_history_bundle_uses_read_pool_and_concurrent_snapshots(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "hist_pool.db")
    try:
        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
        from nika.im.feishu import FeishuAdapter
        from nika.web.auth import SingleUserAuth
        from nika.web.http_app import HttpDaemonDeps, create_http_app

        await ledger.accept_ingress(
            IngressEnvelope(
                "ev-hp",
                "web",
                "web:hp",
                "hello",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        seen_threads: set[str] = set()
        barrier = threading.Barrier(3)

        orig_pin = ledger._pin_snapshot

        def _spy_pin(conn: Any, fn: Any) -> Any:
            seen_threads.add(threading.current_thread().name)
            return orig_pin(conn, fn)

        # Concurrent read_snapshot calls must be able to run in parallel on
        # separate pooled connections (no single _snapshot_lock).
        async def _snap(i: int) -> int:
            def _inside(conn: Any, seq: int) -> int:
                seen_threads.add(threading.current_thread().name)
                barrier.wait(timeout=2.0)
                return seq

            seq, out = await ledger.read_snapshot(_inside)
            return out

        await asyncio.gather(*(_snap(i) for i in range(3)))
        assert all(t.startswith("nika-ledger-read") for t in seen_threads)
        assert getattr(ledger, "_snapshot_conn", None) is None

        # /history HTTP path must use the pooled read_snapshot, not
        # read_snapshot_locked on a single serialized connection.
        auth = SingleUserAuth.from_plaintext("pw")
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=cast(Any, SimpleNamespace()),
                    allowlist=frozenset(),
                ),
                auth=auth,
                ledger=ledger,
            )
        )
        import httpx

        orig_locked = getattr(ledger, "read_snapshot_locked", None)
        called_locked = False

        async def _fail_locked(*_a: Any, **_k: Any) -> Any:
            nonlocal called_locked
            called_locked = True
            raise AssertionError("/history used serialized read_snapshot_locked")

        if orig_locked is not None:
            ledger.read_snapshot_locked = _fail_locked  # type: ignore[method-assign]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test.local"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r = await client.get("/api/threads/web:hp/history")
            assert r.status_code == 200
        assert not called_locked
    finally:
        await ledger.close()


async def test_has_output_event_unknown_task_returns_false_without_scan(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "unknown.db"
    ledger = NikaLedger(db_path)
    try:
        _seed_raw_events(
            db_path,
            [
                (
                    "web:u",
                    f"t_{i}",
                    "s1",
                    "main",
                    "final",
                    "{}",
                    "2026-01-01T00:00:00+00:00",
                )
                for i in range(5000)
            ],
        )
        steps = 0

        def _count() -> int:
            nonlocal steps
            steps += 1
            return 0

        conns = [*ledger._read_conns, ledger._conn]
        for c in conns:
            c.set_progress_handler(_count, 100)
        try:
            assert await ledger.has_output_event("missing_task", "final") is False
            assert await ledger.has_output_event("", "final") is False
        finally:
            for c in conns:
                c.set_progress_handler(None, 0)
        assert steps < 100, f"Unknown task_id scanned output_events ({steps} steps)"
    finally:
        await ledger.close()


def test_sse_reconnect_backs_off_exponentially_and_resets_on_open() -> None:
    out = _run_node(
        f"""
import {{ ThreadSession }} from '{_STATIC}session.js';
{_FAKE_TIMERS_JS}
const realSet = globalThis.setTimeout;
const scheduled = [];
globalThis.setTimeout = (fn, ms = 0) => {{
  scheduled.push({{ fn, ms }});
  return scheduled.length;
}};
globalThis.clearTimeout = () => {{}};
const sources = [];
const session = new ThreadSession({{
  fetchImpl: async () => ({{
    ok: true,
    json: async () => ({{ events: [], turns: [], latest_seq: 1 }}),
  }}),
  eventSourceFactory: () => {{
    const s = {{ close() {{}} }};
    sources.push(s);
    return s;
  }},
}});
session.open('web:backoff', {{
  onConnState: () => {{}},
  onLoadingChange: () => {{}},
  onError: () => {{}},
  onHistory: () => {{}},
  onEvent: () => {{}},
}});
await Promise.resolve();
await Promise.resolve();
await Promise.resolve();
const reconnectDelays = [];
for (let i = 0; i < 6; i += 1) {{
  const cur = sources[sources.length - 1];
  cur.onerror?.();
  const t = scheduled[scheduled.length - 1];
  reconnectDelays.push(t.ms);
  t.fn();
}}
// Now the 7th source opens; next error must restart from 1500ms.
sources[sources.length - 1].onopen?.();
sources[sources.length - 1].onerror?.();
reconnectDelays.push(scheduled[scheduled.length - 1].ms);
session.close();
console.log(JSON.stringify({{ reconnectDelays }}));
"""
    )
    assert out["reconnectDelays"] == [
        1500, 3000, 6000, 12000, 15000, 15000, 1500,
    ]
