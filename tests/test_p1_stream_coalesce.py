"""P1 Slice 1 T1-T6: adaptive streaming batching and lossless event ordering."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from nextloop import (
    EventType,
    NewEvent,
    PreviewEvent,
    PreviewKind,
    SurfaceOp,
)

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
from nika.storage.db import NikaLedger
from tests.support import build_ledger_store

_REPO_ROOT = Path(__file__).resolve().parents[1]


async def _seed_bridge(
    tmp_path: Path, *, with_store: bool = False, db_name: str = "bridge.db"
):
    storage = build_ledger_store(tmp_path / db_name)
    dec = await storage.ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev_{db_name}",
            source="web",
            thread_key=f"web:{db_name}",
            prompt="hello",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    bus = OutputEventBus(storage.ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="main",
        store=storage.store if with_store else None,
    )
    return storage, task, bus, bridge


def _preview(
    task: Any,
    kind: PreviewKind,
    *,
    seq: int,
    step: int = 1,
    delta: dict[str, Any] | None = None,
) -> PreviewEvent:
    return PreviewEvent(
        stream_id=f"stream_{task.task_id}",
        seq=seq,
        session_id=task.session_id,
        turn=1,
        step=step,
        attempt=1,
        kind=kind,
        delta=delta or {},
    )


async def test_t1_continuous_delta_coalesces_write_transactions(
    tmp_path: Path,
) -> None:
    storage, task, _bus, bridge = await _seed_bridge(tmp_path)
    ledger = storage.ledger
    before = await ledger.get_thread(task.thread_key)
    assert before is not None
    real_batch = ledger.append_output_events_batch
    batch_calls: list[int] = []

    async def _spy_batch(*args: Any, **kwargs: Any) -> Any:
        items = kwargs.get("items")
        if items is None and len(args) >= 4:
            items = args[3]
        batch_calls.append(len(items) if items is not None else 1)
        return await real_batch(*args, **kwargs)

    ledger.append_output_events_batch = (
        _spy_batch
    )
    try:
        for i in range(200):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=i + 1,
                    delta={"channel": "content", "delta": f"tok-{i:03d} "},
                )
            )
            await asyncio.sleep(0.002)
        await bridge.flush()

        assert 1 <= len(batch_calls) <= 16, (
            f"expected coalesced write tx count <=16, got {len(batch_calls)} "
            f"({batch_calls})"
        )
        assert sum(batch_calls) == 200
        after = await ledger.get_thread(task.thread_key)
        assert after is not None
        assert after.updated_at == before.updated_at
        stored = await ledger.list_output_events(task.thread_key, limit=500)
        assert len(stored) == 200
        assert [e.payload["delta"] for e in stored] == [
            f"tok-{i:03d} " for i in range(200)
        ]
        assert after.last_output_seq == stored[-1].seq
    finally:
        await bridge.flush()
        await storage.close()


async def test_t2_idle_bridge_fast_path_preserves_ttft(
    tmp_path: Path,
) -> None:
    storage, task, bus, bridge = await _seed_bridge(tmp_path)
    try:
        async with bus.subscribe(task.thread_key) as sub:
            t0 = time.perf_counter()
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=1,
                    delta={"channel": "content", "delta": "first-token"},
                )
            )
            # The long wait_for budget only turns a stalled loop into a clear
            # assertion diff instead of a bare TimeoutError; the discriminating
            # bound is that an idle bridge beats its own 50ms coalescing window
            # (_DELTA_FLUSH_INTERVAL_S). Local ~= 0.7ms, i.e. 57x headroom.
            item = await asyncio.wait_for(sub.get(), timeout=1.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert item.kind == "text_delta"
            assert item.payload["delta"] == "first-token"
            assert elapsed_ms < 40.0
            stored = await storage.ledger.list_output_events(
                task.thread_key, limit=10
            )
            assert [e.seq for e in stored] == [item.seq]
        await bridge.flush()
    finally:
        await bridge.flush()
        await storage.close()


async def test_t3_barrier_preemption_and_seq_ordering(
    tmp_path: Path,
) -> None:
    storage, task, bus, bridge = await _seed_bridge(tmp_path)
    loop = asyncio.get_running_loop()
    try:
        async with bus.subscribe(task.thread_key) as sub:
            for i in range(10):
                bridge.publish(
                    _preview(
                        task,
                        PreviewKind.DELTA,
                        seq=i + 1,
                        delta={"channel": "content", "delta": f"d{i}"},
                    )
                )
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.ATTEMPT_STARTED,
                    seq=11,
                    step=2,
                )
            )
            received: list[Any] = []
            t0 = loop.time()
            while len(received) < 11:
                remaining = 0.05 - (loop.time() - t0)
                assert remaining > 0, "barrier failed to preempt 50ms window"
                received.append(
                    await asyncio.wait_for(sub.get(), timeout=remaining)
                )
            assert [r.kind for r in received] == ["text_delta"] * 10 + ["step"]
        await bridge.flush()
        final = await bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            kind="final",
            payload={"text": "done"},
        )
        stored = await storage.ledger.list_output_events(
            task.thread_key, limit=100
        )
        delta_seqs = [e.seq for e in stored if e.kind == "text_delta"]
        step_seqs = [e.seq for e in stored if e.kind == "step"]
        assert max(delta_seqs) < min(step_seqs) < final.seq
        assert bridge._drainer is None
    finally:
        await bridge.flush()
        await storage.close()


async def test_t4_settled_tool_steps_do_not_overtake_pending_deltas(
    tmp_path: Path,
) -> None:
    storage, task, bus, bridge = await _seed_bridge(tmp_path, with_store=True)
    epoch, seq, _ = await storage.store.attach_writer(
        task.session_id, force=True
    )
    await storage.store.append(
        task.session_id,
        epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "name": "bash",
                    "arguments": json.dumps({"command": "echo ok"}),
                    "call_id": "call_1",
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_1",
                    "message": {
                        "role": "tool",
                        "content": "ok",
                        "name": "bash",
                        "tool_call_id": "call_1",
                        "tool_calls": [],
                        "provider_data": {},
                    },
                    "outcome": {"kind": "completed", "content": "ok"},
                },
            ),
            NewEvent(EventType.STEP_END, 1, 1, payload={"status": "next_step"}),
            NewEvent(EventType.TURN_END, 1, 1),
        ],
    )
    gate = asyncio.Event()
    real_load = storage.store.load_surface

    def _gated_load(*args: Any, **kwargs: Any) -> Any:
        res = real_load(*args, **kwargs)
        if bridge._trace_task is not None:
            gate.set()
        return res

    storage.store.load_surface = _gated_load
    try:
        bridge.publish(
            _preview(task, PreviewKind.ATTEMPT_STARTED, seq=1, step=1)
        )
        for i in range(20):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=2 + i,
                    step=1,
                    delta={"channel": "content", "delta": f"s1-{i} "},
                )
            )
        bridge.publish(
            _preview(task, PreviewKind.ATTEMPT_STARTED, seq=22, step=2)
        )
        await asyncio.wait_for(gate.wait(), timeout=2.0)
        bridge.publish(
            _preview(
                task,
                PreviewKind.DELTA,
                seq=23,
                step=2,
                delta={"channel": "content", "delta": "s2-tail"},
            )
        )
        await bridge.flush()
        final = await bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            kind="final",
            payload={"text": "end"},
        )
        stored = await storage.ledger.list_output_events(
            task.thread_key, limit=200
        )
        delta_seqs = [e.seq for e in stored if e.kind == "text_delta"]
        tool_steps = [
            e for e in stored if e.kind == "step" and e.payload.get("tools")
        ]
        assert len(tool_steps) == 1
        assert max(delta_seqs) < tool_steps[0].seq < final.seq
    finally:
        await bridge.flush()
        await storage.close()


async def test_t5_overflow_replay_lossless_and_read_watermark_clamp(
    tmp_path: Path,
) -> None:
    storage, task, bus, bridge = await _seed_bridge(tmp_path)
    expected_deltas = [f"chunk-{i:04d}|" for i in range(300)]
    try:
        async with bus.subscribe(task.thread_key) as slow_sub:
            for i, chunk in enumerate(expected_deltas):
                bridge.publish(
                    _preview(
                        task,
                        PreviewKind.DELTA,
                        seq=i + 1,
                        delta={"channel": "content", "delta": chunk},
                    )
                )
            await bridge.flush()
            final = await bus.emit(
                thread_key=task.thread_key,
                task_id=task.task_id,
                session_id=task.session_id,
                specialist="main",
                kind="final",
                payload={"text": "END"},
            )
            assert bus.consume_overflow(slow_sub) is True

        all_events = await storage.ledger.list_output_events(
            task.thread_key, limit=500
        )
        split_seq = all_events[150].seq
        cursor = split_seq
        replayed: list[Any] = []
        while True:
            page = await bus.replay(task.thread_key, after_seq=cursor, limit=50)
            if not page:
                break
            replayed.extend(page)
            cursor = page[-1].seq
        assert [e.seq for e in replayed] == [
            e.seq for e in all_events if e.seq > split_seq
        ]
        rebuilt = "".join(
            str(e.payload["delta"])
            if e.kind == "text_delta"
            else str(e.payload["text"])
            for e in replayed
        )
        assert rebuilt == "".join(expected_deltas[151:]) + "END"
        last_delta_seq = all_events[-2].seq
        before = await storage.ledger.get_thread(task.thread_key)
        assert before is not None
        clamped = await storage.ledger.mark_thread_read(
            task.thread_key, last_delta_seq
        )
        assert clamped == last_delta_seq < final.seq
        thread = await storage.ledger.get_thread(task.thread_key)
        assert thread is not None
        assert thread.updated_at == before.updated_at
    finally:
        await bridge.flush()
        await storage.close()


async def test_t6_kill9_keeps_contiguous_committed_prefix_and_integrity(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "kill9.db"
    src_root = _REPO_ROOT
    script = """
import asyncio
import sys
from nextloop import PreviewEvent, PreviewKind
from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.storage.db import NikaLedger
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge

async def main() -> None:
    ledger = NikaLedger(sys.argv[1])
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_k9",
            source="web",
            thread_key="web:k9",
            prompt="go",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    task = dec.task
    bus = OutputEventBus(ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="main",
    )
    announced = False
    for i in range(500):
        bridge.publish(
            PreviewEvent(
                stream_id="s",
                seq=i + 1,
                session_id=task.session_id,
                turn=1,
                step=1,
                attempt=1,
                kind=PreviewKind.DELTA,
                delta={"channel": "content", "delta": f"k{i} "},
            )
        )
        if not announced:
            rows = await ledger.list_output_events(task.thread_key, limit=10)
            if len(rows) >= 5:
                print("READY", flush=True)
                announced = True
        await asyncio.sleep(0.002)
    await bridge.flush()
    await ledger.close()

asyncio.run(main())
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{src_root / 'src'}:{src_root / 'tests'}"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(db_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        assert proc.stdout is not None
        raw = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
        assert raw.decode().strip() == "READY"
        await asyncio.sleep(0.015)
        proc.send_signal(signal.SIGKILL)
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    finally:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    ledger = NikaLedger(db_path)
    try:

        def _integrity(conn: sqlite3.Connection) -> tuple[str, list[int], int]:
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            seqs = [
                int(r[0])
                for r in conn.execute(
                    "SELECT seq FROM output_events "
                    "WHERE thread_key = 'web:k9' ORDER BY seq ASC"
                ).fetchall()
            ]
            last_seq = int(
                conn.execute(
                    "SELECT last_output_seq FROM threads "
                    "WHERE thread_key = 'web:k9'"
                ).fetchone()[0]
            )
            return str(ok), seqs, last_seq

        ok, seqs, last_seq = await ledger._read_fast(_integrity)
        assert ok == "ok"
        assert len(seqs) >= 5
        assert seqs == list(range(1, len(seqs) + 1))
        assert last_seq == seqs[-1]
    finally:
        await ledger.close()


async def test_t3b_delta_batch_size_byte_cap_and_1000_stream_budget(
    tmp_path: Path,
) -> None:
    storage, task, _bus, bridge = await _seed_bridge(
        tmp_path, db_name="caps.db"
    )
    ledger = storage.ledger
    real_batch = ledger.append_output_events_batch
    batch_sizes: list[int] = []

    async def _spy_batch(*args: Any, **kwargs: Any) -> Any:
        items = kwargs.get("items")
        if items is None and len(args) >= 4:
            items = args[3]
        batch_sizes.append(len(items) if items is not None else 1)
        return await real_batch(*args, **kwargs)

    ledger.append_output_events_batch = (
        _spy_batch
    )
    try:
        # 1KB chunks: 32KB byte cap splits a continuous stream to <=32/batch.
        chunk_1k = "x" * 1024
        for i in range(100):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=i + 1,
                    delta={"channel": "content", "delta": chunk_1k},
                )
            )
            await asyncio.sleep(0.001)
        await bridge.flush()
        assert len(batch_sizes) >= 4
        assert max(batch_sizes) <= 64
        assert sum(batch_sizes) == 100

        # Small chunks: 1000 continuous deltas obey <= max(20, 1000//64) tx.
        storage2, task2, _bus2, bridge2 = await _seed_bridge(
            tmp_path, db_name="caps1000.db"
        )
        ledger2 = storage2.ledger
        real_batch2 = ledger2.append_output_events_batch

        async def _spy_batch2(*args: Any, **kwargs: Any) -> Any:
            items = kwargs.get("items")
            if items is None and len(args) >= 4:
                items = args[3]
            batch_sizes.append(len(items) if items is not None else 1)
            return await real_batch2(*args, **kwargs)

        ledger2.append_output_events_batch = (
            _spy_batch2
        )
        batch_sizes.clear()
        bridge = bridge2
        task = task2
        storage = storage2
        for i in range(1000):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=101 + i,
                    delta={"channel": "content", "delta": "ab"},
                )
            )
            if i % 50 == 0:
                await asyncio.sleep(0)
        await bridge.flush()
        assert len(batch_sizes) <= max(20, 1000 // 64)
        assert sum(batch_sizes) == 1000
    finally:
        await bridge.flush()
        await storage.close()


async def test_t4b_flush_cancel_drainer_zero_unfinished_and_no_deadlock(
    tmp_path: Path,
) -> None:
    storage, task, bus, bridge = await _seed_bridge(
        tmp_path, with_store=True, db_name="cancel_drain.db"
    )
    try:
        async with bus.subscribe(task.thread_key) as sub:
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=1,
                    delta={"channel": "content", "delta": "warmup "},
                )
            )
            await asyncio.wait_for(sub.get(), timeout=1.0)
            for i in range(5):
                bridge.publish(
                    _preview(
                        task,
                        PreviewKind.DELTA,
                        seq=2 + i,
                        delta={"channel": "content", "delta": f"tail-{i} "},
                    )
                )
            # Deterministically park the drainer inside the coalesce window
            # (_emit_batch_safely is shielded, so gating emit would block cancel).
            parked = asyncio.Event()
            close_started = asyncio.Event()
            real_collect = bridge._collect_batch
            real_signal_close = bridge._signal_close

            async def _spy_collect(
                batch: list[tuple[Any, Any]], last_delta_at: float
            ) -> bool:
                if batch:
                    parked.set()
                return bool(await real_collect(batch, last_delta_at))

            def _spy_signal_close() -> None:
                close_started.set()
                real_signal_close()

            bridge._collect_batch = _spy_collect
            bridge._signal_close = _spy_signal_close
            try:
                await asyncio.wait_for(parked.wait(), timeout=1.0)
                assert bridge._drainer is not None
                assert not bridge._drainer.done()

                flush_task = asyncio.create_task(bridge.flush())
                await asyncio.wait_for(close_started.wait(), timeout=1.0)
                await asyncio.sleep(0)
                flush_task.cancel()
            finally:
                bridge._collect_batch = real_collect
                bridge._signal_close = real_signal_close
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(flush_task, timeout=0.5)

            assert bridge._queue._unfinished_tasks == 0, (
                f"leaked unfinished={bridge._queue._unfinished_tasks}"
            )
            await asyncio.wait_for(bridge._queue.join(), timeout=0.2)
            try:
                await asyncio.wait_for(
                    bridge._wait_pending_deltas(), timeout=0.2
                )
            except RuntimeError:
                pass
            else:
                raise AssertionError(
                    "_wait_pending_deltas must surface cancelled drainer"
                )
            try:
                await asyncio.wait_for(bridge.flush(), timeout=0.5)
            except RuntimeError:
                pass
            else:
                raise AssertionError(
                    "second flush must surface cancelled drainer, not hang"
                )
    finally:
        await storage.close()


async def test_t4c_flush_cancel_mid_emit_persists_popped_batch(
    tmp_path: Path,
) -> None:
    """Cancelling flush() while the drainer is persisting a popped batch must
    still persist every dequeued delta (no silent batch loss) and release
    queue task counts."""
    storage, task, bus, bridge = await _seed_bridge(
        tmp_path, with_store=True, db_name="cancel_mid_emit.db"
    )
    try:
        async with bus.subscribe(task.thread_key) as sub:
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=1,
                    delta={"channel": "content", "delta": "warmup "},
                )
            )
            await asyncio.wait_for(sub.get(), timeout=1.0)
            emit_entered = asyncio.Event()
            emit_release = asyncio.Event()
            close_started = asyncio.Event()
            real_emit_batch = bus.emit_batch
            real_signal_close = bridge._signal_close

            async def _gated_emit_batch(**kwargs: Any) -> Any:
                emit_entered.set()
                await emit_release.wait()
                return await real_emit_batch(**kwargs)

            def _spy_signal_close() -> None:
                close_started.set()
                real_signal_close()

            bus.emit_batch = _gated_emit_batch
            bridge._signal_close = _spy_signal_close
            try:
                for i in range(5):
                    bridge.publish(
                        _preview(
                            task,
                            PreviewKind.DELTA,
                            seq=2 + i,
                            delta={"channel": "content", "delta": f"tail-{i} "},
                        )
                    )
                await asyncio.wait_for(emit_entered.wait(), timeout=1.0)
                flush_task = asyncio.create_task(bridge.flush())
                await asyncio.wait_for(close_started.wait(), timeout=1.0)
                await asyncio.sleep(0)
                flush_task.cancel()
                await asyncio.sleep(0)
                emit_release.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(flush_task, timeout=0.5)
            finally:
                emit_release.set()
                bus.emit_batch = real_emit_batch
                bridge._signal_close = real_signal_close

            assert bridge._queue._unfinished_tasks == 0
            persisted = await storage.ledger.list_output_events(
                task.thread_key, limit=100
            )
            text = "".join(str(e.payload.get("delta", "")) for e in persisted)
            assert "warmup " in text
            for i in range(5):
                assert f"tail-{i} " in text, f"lost tail-{i}: {text!r}"
    finally:
        await storage.close()


async def test_bridge_queue_bounded_under_write_stall_lossless(
    tmp_path: Path,
) -> None:
    """PR #90 R1 P2: bounded queue coalesces under write stalls losslessly."""
    storage, task, bus, bridge = await _seed_bridge(
        tmp_path, db_name="bounded.db"
    )
    ledger = storage.ledger
    real_batch = ledger.append_output_events_batch
    gate = asyncio.Event()
    entered = asyncio.Event()
    block = False

    async def _gated_batch(*args: Any, **kwargs: Any) -> Any:
        if block:
            entered.set()
            await gate.wait()
        return await real_batch(*args, **kwargs)

    ledger.append_output_events_batch = (
        _gated_batch
    )
    expected = "".join(f"q{i:05d}|" for i in range(6000))
    try:
        bridge.publish(
            _preview(
                task,
                PreviewKind.DELTA,
                seq=1,
                delta={"channel": "content", "delta": "warmup|"},
            )
        )
        block = True
        for i in range(6000):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=2 + i,
                    delta={"channel": "content", "delta": f"q{i:05d}|"},
                )
            )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        assert bridge._queue.maxsize > 0, "bridge queue must be bounded"
        assert bridge._queue.qsize() <= bridge._queue.maxsize
        gate.set()
        await bridge.flush()
        final = await bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            kind="final",
            payload={"text": "END"},
        )
        stored = await ledger.list_output_events(task.thread_key, limit=7000)
        deltas = [
            str(e.payload["delta"]) for e in stored if e.kind == "text_delta"
        ]
        assert "".join(deltas) == "warmup|" + expected
        seqs = [e.seq for e in stored]
        assert seqs == list(range(1, len(seqs) + 1))
        assert stored[-1].seq == final.seq
        th = await ledger.get_thread(task.thread_key)
        assert th is not None and th.last_output_seq == final.seq
    finally:
        gate.set()
        await bridge.flush()
        await storage.close()


async def test_flush_hard_cancel_persists_coalesced_tail(
    tmp_path: Path,
) -> None:
    """PR #90 R1 P2: cancelling flush in the 50ms window must not drop tail."""
    storage, task, bus, bridge = await _seed_bridge(
        tmp_path, db_name="cancel_tail.db"
    )
    try:
        async with bus.subscribe(task.thread_key) as sub:
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=1,
                    delta={"channel": "content", "delta": "warmup|"},
                )
            )
            await asyncio.wait_for(sub.get(), timeout=1.0)
            for i in range(50):
                bridge.publish(
                    _preview(
                        task,
                        PreviewKind.DELTA,
                        seq=2 + i,
                        delta={"channel": "content", "delta": f"t{i:02d}|"},
                    )
                )
            await asyncio.sleep(0.01)
            assert bridge._drainer is not None
            assert not bridge._drainer.done()

            ft = asyncio.create_task(bridge.flush())
            await asyncio.sleep(0)
            ft.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(ft, timeout=1.0)
            await asyncio.sleep(0.03)

            stored = await storage.ledger.list_output_events(
                task.thread_key, limit=200
            )
            deltas = [
                str(e.payload["delta"])
                for e in stored
                if e.kind == "text_delta"
            ]
            expected_tail = "".join(f"t{i:02d}|" for i in range(50))
            assert "".join(deltas) == "warmup|" + expected_tail
            assert bridge._queue._unfinished_tasks == 0
    finally:
        await storage.close()


async def test_t4d_flush_cancel_inside_sqlite_await_persists_all_four_deltas(
    tmp_path: Path,
) -> None:
    """Gates the REAL SQLite persistence await (append_output_events_batch),
    not _collect_batch or pre-persistence emit_batch entry: cancelling flush()
    while the drainer is suspended inside the SQLite write of a coalesced
    3-delta tail must persist all 4/4 deltas (pre-shield code persisted 1/4).
    """
    storage, task, bus, bridge = await _seed_bridge(
        tmp_path, db_name="cancel_sqlite_await.db"
    )
    ledger = storage.ledger
    first_persisted = asyncio.Event()
    sqlite_await_entered = asyncio.Event()
    sqlite_await_release = asyncio.Event()
    close_signalled = asyncio.Event()
    real_append = ledger.append_output_events_batch
    real_signal_close = bridge._signal_close
    append_calls: list[int] = []

    async def _gated_sqlite_append(**kwargs: Any) -> Any:
        append_calls.append(len(kwargs["items"]))
        if len(append_calls) == 2:
            assert append_calls[-1] == 3
            sqlite_await_entered.set()
            await sqlite_await_release.wait()
        result = await real_append(**kwargs)
        if len(append_calls) == 1:
            first_persisted.set()
        return result

    def _spy_close() -> None:
        close_signalled.set()
        real_signal_close()

    ledger.append_output_events_batch = _gated_sqlite_append
    bridge._signal_close = _spy_close
    try:
        bridge.publish(
            _preview(
                task,
                PreviewKind.DELTA,
                seq=1,
                delta={"channel": "content", "delta": "d0 "},
            )
        )
        await asyncio.wait_for(first_persisted.wait(), timeout=2.0)
        for i in range(1, 4):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=1 + i,
                    delta={"channel": "content", "delta": f"d{i} "},
                )
            )
        await asyncio.wait_for(sqlite_await_entered.wait(), timeout=2.0)
        assert append_calls == [1, 3]

        flush_task = asyncio.create_task(bridge.flush())
        await asyncio.wait_for(close_signalled.wait(), timeout=1.0)
        await asyncio.sleep(0)
        flush_task.cancel()
        await asyncio.sleep(0)
        sqlite_await_release.set()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await asyncio.wait_for(flush_task, timeout=1.0)

        stored = await ledger.list_output_events(task.thread_key, limit=50)
        deltas = "".join(
            str(e.payload["delta"]) for e in stored if e.kind == "text_delta"
        )
        assert deltas == "d0 d1 d2 d3 ", deltas
        assert bridge._queue._unfinished_tasks == 0
    finally:
        await storage.close()
