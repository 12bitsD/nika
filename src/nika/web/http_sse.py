"""Server-Sent Events streaming and paginated output-history reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from starlette.requests import Request

from nika.contracts import OutputEvent
from nika.im.webhook_ingress import _parse_ascii_uint
from nika.runtime.events import _SSE_REPLAY_PAGE_SIZE, OutputEventBus
from nika.runtime.events import _event_wire_dict as _event_wire_dict
from nika.storage.db import NikaLedger

SSE_HEARTBEAT_SECONDS = 15.0
_DELTA_COALESCE_MAX_EVENTS = 64
_DELTA_COALESCE_MAX_BYTES = 32 * 1024
_LIVE_COALESCE_MAX_EVENTS = 32


def _format_sse_event(seq: int, data: Mapping[str, Any]) -> bytes:
    encoded = json.dumps(dict(data), ensure_ascii=False)
    return f"id: {seq}\ndata: {encoded}\n\n".encode()


def _parse_after_seq(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get(
        "after_seq", "0"
    )
    return _parse_ascii_uint(raw) or 0



def _same_delta_stream(prev: OutputEvent, ev: OutputEvent) -> bool:
    return (
        prev.kind == "text_delta"
        and ev.kind == "text_delta"
        and prev.task_id == ev.task_id
        and prev.session_id == ev.session_id
        and prev.specialist == ev.specialist
        and prev.payload.get("step") == ev.payload.get("step")
        and prev.payload.get("channel") == ev.payload.get("channel")
    )


def _delta_nbytes(ev: OutputEvent) -> int:
    return len(str(ev.payload.get("delta") or "").encode("utf-8"))


def _merge_delta_run(run: Sequence[OutputEvent]) -> OutputEvent:
    if len(run) == 1:
        return run[0]
    first = run[0]
    last = run[-1]
    delta = "".join(str(ev.payload.get("delta") or "") for ev in run)
    return replace(
        first,
        seq=last.seq,
        created_at=last.created_at,
        payload={**first.payload, "delta": delta},
    )


def _format_merged_run(run: Sequence[OutputEvent]) -> bytes:
    merged = _merge_delta_run(run)
    return _format_sse_event(merged.seq, _event_wire_dict(merged))


async def _iter_replay_since(
    bus: OutputEventBus,
    thread_key: str,
    *,
    after_seq: int,
    remaining: int,
) -> AsyncIterator[tuple[bytes, int, int]]:
    """Stream persisted events page by page, coalescing same-stream deltas.

    `remaining` caps source events consumed, not coalesced SSE frames, so
    `Last-Event-ID` / `?limit=N` resume from the exact last consumed seq.
    Yields `(frame, cursor, scanned)` without buffering the full replay.
    """
    cursor = after_seq
    scanned = 0
    run: list[OutputEvent] = []
    run_bytes = 0

    def flush_run() -> bytes | None:
        nonlocal run, run_bytes
        if not run:
            return None
        frame = _format_merged_run(run)
        run = []
        run_bytes = 0
        return frame

    while not remaining or scanned < remaining:
        page = await bus.replay(
            thread_key, after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
        )
        for ev in page:
            cursor = ev.seq
            scanned += 1
            nbytes = _delta_nbytes(ev) if ev.kind == "text_delta" else 0
            if run and (
                not _same_delta_stream(run[-1], ev)
                or len(run) >= _DELTA_COALESCE_MAX_EVENTS
                or run_bytes + nbytes > _DELTA_COALESCE_MAX_BYTES
            ):
                frame = flush_run()
                if frame is not None:
                    yield frame, cursor, scanned
            if ev.kind == "text_delta":
                run.append(ev)
                run_bytes += nbytes
            else:
                yield (
                    _format_sse_event(ev.seq, _event_wire_dict(ev)),
                    cursor,
                    scanned,
                )
            if remaining and scanned >= remaining:
                frame = flush_run()
                if frame is not None:
                    yield frame, cursor, scanned
                return
        if len(page) < _SSE_REPLAY_PAGE_SIZE:
            break
    frame = flush_run()
    if frame is not None:
        yield frame, cursor, scanned


async def _replay_since(
    bus: OutputEventBus,
    thread_key: str,
    *,
    after_seq: int,
    remaining: int,
) -> tuple[list[bytes], int, int]:
    """Collect `_iter_replay_since` into `(chunks, cursor, scanned)`."""
    chunks: list[bytes] = []
    cursor = after_seq
    scanned = 0
    async for frame, cursor, scanned in _iter_replay_since(
        bus, thread_key, after_seq=after_seq, remaining=remaining
    ):
        chunks.append(frame)
    return chunks, cursor, scanned


def _purge_queue(queue: asyncio.Queue[Any]) -> None:
    while not queue.empty():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            break


async def _drain_overflow(
    bus: OutputEventBus,
    thread_key: str,
    queue: asyncio.Queue[Any],
    *,
    cursor: int,
    sent: int,
    max_events: int,
) -> tuple[list[bytes], int, int] | None:
    if not bus.consume_overflow(queue):
        return None
    # Drop already-superseded queued frames so the backlog does not
    # immediately re-overflow while replay catches up from SQLite.
    _purge_queue(queue)
    rem = max_events - sent if max_events else 0
    return await _replay_since(
        bus, thread_key, after_seq=cursor, remaining=rem
    )


async def _live_sse_event_stream(
    bus: OutputEventBus,
    thread_key: str,
    request: Request,
    queue: asyncio.Queue[Any],
    *,
    last_seq: int,
    max_events: int,
) -> AsyncGenerator[bytes, None]:
    sent = 0
    cursor = last_seq
    pending: OutputEvent | None = None
    while not max_events or sent < max_events:
        if await request.is_disconnected():
            return
        replayed = await _drain_overflow(
            bus,
            thread_key,
            queue,
            cursor=cursor,
            sent=sent,
            max_events=max_events,
        )
        if replayed is not None:
            chunks, cursor, consumed = replayed
            sent += consumed
            pending = None
            for chunk in chunks:
                yield chunk
            continue
        if pending is not None:
            ev, pending = pending, None
            if ev.seq <= cursor:
                continue
        else:
            try:
                ev = await asyncio.wait_for(
                    queue.get(), timeout=SSE_HEARTBEAT_SECONDS
                )
            except TimeoutError:
                yield b": ping\n\n"
                continue
            if ev.seq <= cursor:
                continue
            replayed = await _drain_overflow(
                bus,
                thread_key,
                queue,
                cursor=cursor,
                sent=sent,
                max_events=max_events,
            )
            if replayed is not None:
                chunks, cursor, consumed = replayed
                sent += consumed
                for chunk in chunks:
                    yield chunk
                continue
        if ev.kind != "text_delta" or (max_events and sent + 1 >= max_events):
            cursor = ev.seq
            sent += 1
            yield _format_sse_event(ev.seq, _event_wire_dict(ev))
            continue
        run = [ev]
        run_bytes = _delta_nbytes(ev)
        overflowed = False
        while (
            len(run) < _LIVE_COALESCE_MAX_EVENTS
            and run_bytes < _DELTA_COALESCE_MAX_BYTES
            and (not max_events or sent + len(run) < max_events)
        ):
            if bus.consume_overflow(queue):
                overflowed = True
                break
            try:
                nxt = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if bus.consume_overflow(queue):
                overflowed = True
                break
            if nxt.seq <= run[-1].seq:
                continue
            nbytes = _delta_nbytes(nxt) if nxt.kind == "text_delta" else 0
            if (
                not _same_delta_stream(run[-1], nxt)
                or run_bytes + nbytes > _DELTA_COALESCE_MAX_BYTES
            ):
                pending = nxt
                break
            run.append(nxt)
            run_bytes += nbytes
        if overflowed:
            pending = None
            _purge_queue(queue)
            rem = max_events - sent if max_events else 0
            chunks, cursor, consumed = await _replay_since(
                bus, thread_key, after_seq=cursor, remaining=rem
            )
            sent += consumed
            for chunk in chunks:
                yield chunk
            continue
        merged = _merge_delta_run(run)
        cursor = merged.seq
        sent += len(run)
        yield _format_sse_event(merged.seq, _event_wire_dict(merged))


async def _sse_event_stream(
    bus: OutputEventBus,
    request: Request,
    thread_key: str,
    *,
    after_seq: int,
    max_events: int,
) -> AsyncGenerator[bytes, None]:
    yield b": ping\n\n"
    async with bus.subscribe(thread_key) as queue:
        cursor = after_seq
        scanned = 0
        async for frame, cursor, scanned in _iter_replay_since(
            bus, thread_key, after_seq=after_seq, remaining=max_events
        ):
            yield frame
        if max_events and scanned >= max_events:
            return
        remaining = max_events - scanned if max_events else 0
        async for chunk in _live_sse_event_stream(
            bus,
            thread_key,
            request,
            queue,
            last_seq=cursor,
            max_events=remaining,
        ):
            yield chunk


_GLOBAL_LIFECYCLE_KINDS = tuple(sorted(
    {"task_started", "final", "need_decision", "error", "state_sync"}
))
# Initial global catch-up is bounded: `activity_snapshot` already carries the
# authoritative open-task set, so a cursor millions of step events behind
# (sleeping tab / stale localStorage) must not trigger a full-table scan.
_GLOBAL_REPLAY_MAX_SEQ_LAG = 100_000
_GLOBAL_PAYLOAD_KEYS = (
    "alert_reason",
    "state",
    "approval_id",
    "decision",
    "source",
    "kind",
)


def _global_event_wire_dict(ev: Any) -> dict[str, Any]:
    raw = ev.payload if isinstance(ev.payload, Mapping) else {}
    safe_payload = {
        k: str(raw[k])
        for k in _GLOBAL_PAYLOAD_KEYS
        if k in raw and isinstance(raw[k], (str, int, bool))
    }
    return {
        "seq": ev.seq,
        "thread_key": ev.thread_key,
        "task_id": ev.task_id,
        "session_id": ev.session_id,
        "specialist": ev.specialist,
        "kind": ev.kind,
        "payload": safe_payload,
        "created_at": ev.created_at,
    }


async def _global_activity_snapshot(
    ledger: NikaLedger, cursor: int
) -> dict[str, Any]:
    tasks = await ledger.list_attention_tasks()
    return {
        "epoch": ledger.get_db_epoch(),
        "seq": cursor,
        "kind": "activity_snapshot",
        "cursor": cursor,
        "tasks": [
            {
                "thread_key": t.thread_key,
                "task_id": t.task_id,
                "specialist": str(t.specialist),
                "status": str(t.status),
            }
            for t in tasks
        ],
    }


async def _iter_global_lifecycle(
    ledger: NikaLedger,
    *,
    cursor: int,
    until_seq: int,
    sent: int,
    max_events: int,
) -> AsyncIterator[tuple[bytes, int, int]]:
    while (
        cursor < until_seq
        and (not max_events or sent < max_events)
    ):
        page = await ledger.list_lifecycle_output_events(
            _GLOBAL_LIFECYCLE_KINDS,
            after_seq=cursor,
            until_seq=until_seq,
            limit=_SSE_REPLAY_PAGE_SIZE,
        )
        if not page:
            break
        for ev in page:
            cursor = ev.seq
            sent += 1
            yield (
                _format_sse_event(ev.seq, _global_event_wire_dict(ev)),
                cursor,
                sent,
            )
            if max_events and sent >= max_events:
                return
        if len(page) < _SSE_REPLAY_PAGE_SIZE:
            break


async def _global_sse_event_stream(
    bus: OutputEventBus,
    ledger: NikaLedger,
    request: Request,
    *,
    after_seq: int,
    max_events: int,
) -> AsyncGenerator[bytes, None]:
    yield b": ping\n\n"
    sent = 0
    async with bus.subscribe(None) as queue:
        # Subscribe BEFORE reading MAX(seq) so no concurrent event is lost.
        snapshot_seq = await ledger.max_global_output_seq()
        # If client cursor exceeds server MAX(seq) (DB restore/purge), reset
        # to server epoch instead of stalling on a permanently ahead cursor.
        cursor = snapshot_seq
        if after_seq > 0 and after_seq < snapshot_seq:
            start = max(after_seq, snapshot_seq - _GLOBAL_REPLAY_MAX_SEQ_LAG)
            cursor = start
            async for frame, cursor, sent in _iter_global_lifecycle(
                ledger,
                cursor=start,
                until_seq=snapshot_seq,
                sent=sent,
                max_events=max_events,
            ):
                yield frame
            if not (max_events and sent >= max_events):
                cursor = snapshot_seq
        snapshot = await _global_activity_snapshot(ledger, cursor)
        snap_bytes = _format_sse_event(cursor, snapshot)
        yield b"event: activity_snapshot\n" + snap_bytes
        # Contiguous watermark + reorder set: concurrent worker threads may
        # publish seq N+1 (delta) before seq N (final); cursor only advances
        # once every intermediate seq has been observed on the live queue.
        ahead: set[int] = set()
        while not max_events or sent < max_events:
            if await request.is_disconnected():
                return
            if bus.consume_overflow(queue):
                _purge_queue(queue)
                ahead.clear()
                until = await ledger.max_global_output_seq()
                async for frame, cursor, sent in _iter_global_lifecycle(
                    ledger,
                    cursor=cursor,
                    until_seq=until,
                    sent=sent,
                    max_events=max_events,
                ):
                    yield frame
                cursor = max(cursor, until)
                continue
            try:
                ev = await asyncio.wait_for(
                    queue.get(), timeout=SSE_HEARTBEAT_SECONDS
                )
            except TimeoutError:
                yield b": ping\n\n"
                continue
            if ev.seq <= cursor or ev.seq in ahead:
                continue
            if ev.kind in _GLOBAL_LIFECYCLE_KINDS:
                sent += 1
                yield _format_sse_event(
                    ev.seq, _global_event_wire_dict(ev)
                )
            if ev.seq == cursor + 1:
                cursor += 1
                while cursor + 1 in ahead:
                    cursor += 1
                    ahead.discard(cursor)
            else:
                ahead.add(ev.seq)
                if len(ahead) > 512:
                    ahead.clear()
                    until = await ledger.max_global_output_seq()
                    async for frame, cursor, sent in _iter_global_lifecycle(
                        ledger,
                        cursor=cursor,
                        until_seq=until,
                        sent=sent,
                        max_events=max_events,
                    ):
                        yield frame
                    cursor = max(cursor, until)
