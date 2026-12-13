"""Server-Sent Events streaming and paginated output-history reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from starlette.requests import Request

from .contracts import OutputEvent
from .db import NikaLedger
from .events import _SSE_REPLAY_PAGE_SIZE, OutputEventBus
from .webhook_ingress import _parse_ascii_uint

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


def _event_wire_dict(ev: Any) -> dict[str, Any]:
    return {
        "seq": ev.seq,
        "thread_key": ev.thread_key,
        "task_id": ev.task_id,
        "session_id": ev.session_id,
        "specialist": ev.specialist,
        "kind": ev.kind,
        "payload": dict(ev.payload),
        "created_at": ev.created_at,
    }


def _same_delta_stream(prev: OutputEvent, ev: OutputEvent) -> bool:
    return (
        prev.kind == "text_delta"
        and ev.kind == "text_delta"
        and prev.task_id == ev.task_id
        and prev.session_id == ev.session_id
        and prev.specialist == ev.specialist
        and prev.payload.get("step") is not None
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


@dataclass
class _ReplayCursor:
    """Mutable replay position shared between paged generator and caller."""

    seq: int
    scanned: int = 0


def _consume_replay_event(
    ev: OutputEvent,
    run: list[OutputEvent],
    initial_run_bytes: int,
) -> tuple[list[bytes], int]:
    """Advance delta-run state for one event; return any ready SSE frames."""
    run_bytes = initial_run_bytes
    nbytes = _delta_nbytes(ev) if ev.kind == "text_delta" else 0
    frames: list[bytes] = []
    if run and (
        not _same_delta_stream(run[-1], ev)
        or len(run) >= _DELTA_COALESCE_MAX_EVENTS
        or run_bytes + nbytes > _DELTA_COALESCE_MAX_BYTES
    ):
        frames.append(_format_merged_run(run))
        run.clear()
        run_bytes = 0
    if ev.kind == "text_delta":
        run.append(ev)
        run_bytes += nbytes
    else:
        frames.append(_format_sse_event(ev.seq, _event_wire_dict(ev)))
    return frames, run_bytes


async def _iter_replay_since(
    bus: OutputEventBus,
    thread_key: str,
    *,
    state: _ReplayCursor,
    remaining: int,
) -> AsyncIterator[bytes]:
    """Yield SSE frames incrementally, one SQLite page at a time.

    Memory stays bounded by one page (_SSE_REPLAY_PAGE_SIZE events) plus one
    coalesced delta run. `remaining` caps source events consumed so
    Last-Event-ID resumes from the exact last consumed seq.
    """
    run: list[OutputEvent] = []
    run_bytes = 0
    while not remaining or state.scanned < remaining:
        page = await bus.replay(
            thread_key, after_seq=state.seq, limit=_SSE_REPLAY_PAGE_SIZE
        )
        for ev in page:
            state.seq = ev.seq
            state.scanned += 1
            frames, run_bytes = _consume_replay_event(ev, run, run_bytes)
            for frame in frames:
                yield frame
            if remaining and state.scanned >= remaining:
                break
        if len(page) < _SSE_REPLAY_PAGE_SIZE or (
            remaining and state.scanned >= remaining
        ):
            break
    if run:
        yield _format_merged_run(run)


async def _replay_since(
    bus: OutputEventBus,
    thread_key: str,
    *,
    after_seq: int,
    remaining: int,
) -> tuple[list[bytes], int, int]:
    """Buffered wrapper retained for callers/tests needing a materialized list."""
    state = _ReplayCursor(seq=after_seq)
    chunks = [
        chunk
        async for chunk in _iter_replay_since(
            bus, thread_key, state=state, remaining=remaining
        )
    ]
    return chunks, state.seq, state.scanned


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
    rem = max_events - sent if max_events else 0
    return await _replay_since(bus, thread_key, after_seq=cursor, remaining=rem)


async def _live_sse_event_stream(
    bus: OutputEventBus,
    thread_key: str,
    request: Request,
    queue: asyncio.Queue[Any],
    *,
    last_seq: int,
    max_events: int,
) -> AsyncIterator[bytes]:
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
) -> AsyncIterator[bytes]:
    yield b": ping\n\n"
    async with bus.subscribe(thread_key) as queue:
        state = _ReplayCursor(seq=after_seq)
        async for chunk in _iter_replay_since(
            bus, thread_key, state=state, remaining=max_events
        ):
            yield chunk
        if max_events and state.scanned >= max_events:
            return
        remaining = max_events - state.scanned if max_events else 0
        async for chunk in _live_sse_event_stream(
            bus,
            thread_key,
            request,
            queue,
            last_seq=state.seq,
            max_events=remaining,
        ):
            yield chunk


_GLOBAL_LIFECYCLE_KINDS = frozenset(
    {"task_started", "final", "need_decision", "error", "state_sync"}
)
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


async def _replay_global_lifecycle(
    ledger: NikaLedger,
    *,
    cursor: int,
    until_seq: int,
    sent: int,
    max_events: int,
) -> tuple[list[bytes], int, int]:
    chunks: list[bytes] = []
    while cursor < until_seq and (not max_events or sent < max_events):
        page = await ledger.list_recent_output_events(
            after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
        )
        for ev in page:
            if ev.seq > until_seq:
                break
            cursor = ev.seq
            if ev.kind in _GLOBAL_LIFECYCLE_KINDS:
                chunks.append(
                    _format_sse_event(ev.seq, _global_event_wire_dict(ev))
                )
                sent += 1
                if max_events and sent >= max_events:
                    break
        if len(page) < _SSE_REPLAY_PAGE_SIZE or cursor >= until_seq:
            break
    return chunks, cursor, sent


async def _global_sse_event_stream(
    bus: OutputEventBus,
    ledger: NikaLedger,
    request: Request,
    *,
    after_seq: int,
    max_events: int,
) -> AsyncIterator[bytes]:
    yield b": ping\n\n"
    sent = 0
    async with bus.subscribe(None) as queue:
        # Subscribe BEFORE reading MAX(seq) so no concurrent event is lost.
        snapshot_seq = await ledger.max_global_output_seq()
        # If client cursor exceeds server MAX(seq) (DB restore/purge), reset
        # to server epoch instead of stalling on a permanently ahead cursor.
        cursor = snapshot_seq
        if after_seq > 0 and after_seq < snapshot_seq:
            chunks, cursor, sent = await _replay_global_lifecycle(
                ledger,
                cursor=after_seq,
                until_seq=snapshot_seq,
                sent=sent,
                max_events=max_events,
            )
            for chunk in chunks:
                yield chunk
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
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                ahead.clear()
                until = await ledger.max_global_output_seq()
                chunks, cursor, sent = await _replay_global_lifecycle(
                    ledger,
                    cursor=cursor,
                    until_seq=until,
                    sent=sent,
                    max_events=max_events,
                )
                for chunk in chunks:
                    yield chunk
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
                yield _format_sse_event(ev.seq, _global_event_wire_dict(ev))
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
                    chunks, cursor, sent = await _replay_global_lifecycle(
                        ledger,
                        cursor=cursor,
                        until_seq=until,
                        sent=sent,
                        max_events=max_events,
                    )
                    for chunk in chunks:
                        yield chunk
                    cursor = max(cursor, until)
