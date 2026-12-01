"""Server-Sent Events streaming and paginated output-history reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from starlette.requests import Request

from .contracts import OutputEvent
from .db import NikaLedger
from .events import _SSE_REPLAY_PAGE_SIZE, OutputEventBus
from .http_io import _parse_ascii_uint

SSE_HEARTBEAT_SECONDS = 15.0


def _format_sse_event(seq: int, data: Mapping[str, Any]) -> bytes:
    encoded = json.dumps(dict(data), ensure_ascii=False)
    return f"id: {seq}\ndata: {encoded}\n\n".encode()


def _parse_after_seq(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get(
        "after_seq", "0"
    )
    return _parse_ascii_uint(raw) or 0


def _event_wire_dict(ev: OutputEvent) -> dict[str, Any]:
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


async def _live_sse_event_stream(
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
        try:
            ev = await asyncio.wait_for(
                queue.get(), timeout=SSE_HEARTBEAT_SECONDS
            )
        except TimeoutError:
            yield b": ping\n\n"
            continue
        if ev.seq <= cursor:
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
    sent = 0
    cursor = after_seq
    yield b": ping\n\n"
    async with bus.subscribe(thread_key) as queue:
        while True:
            page = await bus.replay(
                thread_key, after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
            )
            for ev in page:
                cursor = ev.seq
                sent += 1
                yield _format_sse_event(ev.seq, _event_wire_dict(ev))
                if max_events and sent >= max_events:
                    return
            if len(page) < _SSE_REPLAY_PAGE_SIZE:
                break
        remaining = max_events - sent if max_events else 0
        async for chunk in _live_sse_event_stream(
            request, queue, last_seq=cursor, max_events=remaining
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
