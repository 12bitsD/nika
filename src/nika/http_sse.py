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
