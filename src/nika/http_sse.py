"""Server-Sent Events streaming and paginated output-history reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from starlette.requests import Request

from .db import NikaLedger
from .events import _SSE_REPLAY_PAGE_SIZE, OutputEventBus
from .webhook_ingress import _parse_ascii_uint

SSE_HEARTBEAT_SECONDS = 15.0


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


async def _replay_since(
    bus: OutputEventBus,
    thread_key: str,
    *,
    after_seq: int,
    remaining: int,
) -> tuple[list[bytes], int]:
    chunks: list[bytes] = []
    cursor = after_seq
    while not remaining or len(chunks) < remaining:
        page = await bus.replay(
            thread_key, after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
        )
        for ev in page:
            cursor = ev.seq
            chunks.append(_format_sse_event(ev.seq, _event_wire_dict(ev)))
            if remaining and len(chunks) >= remaining:
                return chunks, cursor
        if len(page) < _SSE_REPLAY_PAGE_SIZE:
            break
    return chunks, cursor


async def _drain_overflow(
    bus: OutputEventBus,
    thread_key: str,
    queue: asyncio.Queue[Any],
    *,
    cursor: int,
    sent: int,
    max_events: int,
) -> tuple[list[bytes], int] | None:
    if not bus.consume_overflow(queue):
        return None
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
) -> AsyncIterator[bytes]:
    sent = 0
    cursor = last_seq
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
            chunks, cursor = replayed
            sent += len(chunks)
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
            chunks, cursor = replayed
            sent += len(chunks)
            for chunk in chunks:
                yield chunk
            continue
        cursor = ev.seq
        sent += 1
        yield _format_sse_event(ev.seq, _event_wire_dict(ev))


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
        chunks, cursor = await _replay_since(
            bus, thread_key, after_seq=after_seq, remaining=max_events
        )
        for chunk in chunks:
            yield chunk
        if max_events and len(chunks) >= max_events:
            return
        remaining = max_events - len(chunks) if max_events else 0
        async for chunk in _live_sse_event_stream(
            bus,
            thread_key,
            request,
            queue,
            last_seq=cursor,
            max_events=remaining,
        ):
            yield chunk


async def _read_history_events(
    ledger: NikaLedger, thread_key: str, *, after_seq: int
) -> list[Any]:
    events: list[Any] = []
    cursor = after_seq
    while True:
        page = await ledger.list_output_events(
            thread_key, after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
        )
        events.extend(page)
        if len(page) < _SSE_REPLAY_PAGE_SIZE:
            return events
        cursor = page[-1].seq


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
    while (
        cursor < until_seq
        and (not max_events or sent < max_events)
    ):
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
