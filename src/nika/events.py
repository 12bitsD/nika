"""Unified real-time OutputEvent bus and nextloop PreviewSink adapter.

Spec / Ownership:
- Persist-before-broadcast: every OutputEvent is appended to SQLite WAL
  (output_events) before live subscribers receive it, guaranteeing zero-loss
  SSE Last-Event-ID resume and Feishu <-> Web state_sync.
- Bridges nextloop PreviewKind.DELTA (token streaming) and ATTEMPT_STARTED
  into unified OutputEvents without blocking slow subscribers.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from nextloop import PreviewEvent, PreviewKind

from .contracts import OutputEvent, OutputEventKind
from .db import NikaLedger
from .feishu import PreviewProgressBridge

_SUBSCRIBER_QUEUE_MAX = 256
_SSE_REPLAY_PAGE_SIZE = 200
_BRIDGE_BATCH_MAX = 128

logger = logging.getLogger(__name__)


class OutputEventBus:
    """SQLite-backed pub/sub bus for real-time cross-channel OutputEvents."""

    def __init__(self, ledger: NikaLedger) -> None:
        self._ledger = ledger
        self._thread_subs: dict[str, set[asyncio.Queue[OutputEvent]]] = {}
        self._global_subs: set[asyncio.Queue[OutputEvent]] = set()
        self._overflowed: set[asyncio.Queue[OutputEvent]] = set()

    def consume_overflow(self, queue: asyncio.Queue[OutputEvent]) -> bool:
        """Return and clear whether any event was dropped from queue."""
        if queue in self._overflowed:
            self._overflowed.discard(queue)
            return True
        return False

    @staticmethod
    def _offer(
        queue: asyncio.Queue[OutputEvent],
        event: OutputEvent,
        overflowed: set[asyncio.Queue[OutputEvent]] | None = None,
    ) -> None:
        if queue.full():
            dropped = queue.get_nowait()
            if overflowed is not None:
                overflowed.add(queue)
            logger.warning(
                "Dropping OutputEvent seq=%s kind=%s from full "
                "subscriber queue",
                dropped.seq,
                dropped.kind,
            )
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            if overflowed is not None:
                overflowed.add(queue)
            logger.warning(
                "Dropping OutputEvent seq=%s kind=%s from full "
                "subscriber queue",
                event.seq,
                event.kind,
            )

    def _broadcast(self, thread_key: str, event: OutputEvent) -> None:
        for q in tuple(self._thread_subs.get(thread_key, ())):
            self._offer(q, event, self._overflowed)
        for q in tuple(self._global_subs):
            self._offer(q, event, self._overflowed)

    async def emit(
        self,
        *,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        kind: OutputEventKind,
        payload: Mapping[str, Any],
    ) -> OutputEvent:
        """Persist event first, then notify thread and global subscribers."""
        event = await self._ledger.append_output_event(
            thread_key=thread_key,
            task_id=task_id,
            session_id=session_id,
            specialist=specialist,
            kind=kind,
            payload=payload,
        )
        self._broadcast(thread_key, event)
        return event

    async def emit_batch(
        self,
        *,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        items: list[tuple[OutputEventKind, Mapping[str, Any]]],
    ) -> tuple[OutputEvent, ...]:
        """Persist a batch of events in one SQLite transaction and broadcast."""
        if not items:
            return ()
        events = await self._ledger.append_output_events_batch(
            thread_key=thread_key,
            task_id=task_id,
            session_id=session_id,
            specialist=specialist,
            items=items,
        )
        for event in events:
            self._broadcast(thread_key, event)
        return events

    async def replay(
        self,
        thread_key: str,
        *,
        after_seq: int = 0,
        limit: int = _SSE_REPLAY_PAGE_SIZE,
    ) -> tuple[OutputEvent, ...]:
        """Fetch persisted events strictly after after_seq for SSE resume."""
        return await self._ledger.list_output_events(
            thread_key, after_seq=after_seq, limit=limit
        )

    @asynccontextmanager
    async def subscribe(
        self, thread_key: str | None = None
    ) -> AsyncIterator[asyncio.Queue[OutputEvent]]:
        """Subscribe to live OutputEvents for one thread or all threads."""
        q: asyncio.Queue[OutputEvent] = asyncio.Queue(
            maxsize=_SUBSCRIBER_QUEUE_MAX
        )
        if thread_key is None:
            self._global_subs.add(q)
        else:
            self._thread_subs.setdefault(thread_key, set()).add(q)
        try:
            yield q
        finally:
            self._overflowed.discard(q)
            if thread_key is None:
                self._global_subs.discard(q)
            else:
                bucket = self._thread_subs.get(thread_key)
                if bucket is not None:
                    bucket.discard(q)
                    if not bucket:
                        self._thread_subs.pop(thread_key, None)


class UnifiedPreviewBridge:
    """Forwards nextloop PreviewEvents to OutputEventBus and optional Feishu card."""

    def __init__(
        self,
        *,
        bus: OutputEventBus,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        card_bridge: PreviewProgressBridge | None = None,
        store: Any | None = None,
    ) -> None:
        self._bus = bus
        self._thread_key = thread_key
        self._task_id = task_id
        self._session_id = session_id
        self._specialist = specialist
        self.card_bridge = card_bridge
        self._store = store
        self._last_emitted_tool_step = 0
        self._requested_tool_step = 0
        self._trace_task: asyncio.Task[None] | None = None
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._flush_lock = asyncio.Lock()
        self._closed = False
        self._close_signalled = asyncio.Event()
        self._queue: asyncio.Queue[
            tuple[OutputEventKind, dict[str, Any]] | None
        ] = asyncio.Queue()
        self._drainer: asyncio.Task[None] | None = None

    def _enqueue(self, kind: OutputEventKind, payload: dict[str, Any]) -> None:
        if self._drainer is None:
            self._drainer = asyncio.create_task(self._drain())
        self._queue.put_nowait((kind, payload))

    def _signal_close(self) -> None:
        if self._drainer is not None:
            self._queue.put_nowait(None)
        self._close_signalled.set()

    def _pop_ready_batch(
        self, first: tuple[OutputEventKind, dict[str, Any]]
    ) -> tuple[list[tuple[OutputEventKind, Mapping[str, Any]]], int, bool]:
        batch: list[tuple[OutputEventKind, Mapping[str, Any]]] = [first]
        consumed = 1
        while consumed < _BRIDGE_BATCH_MAX:
            try:
                nxt = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            consumed += 1
            if nxt is None:
                return batch, consumed, True
            batch.append(nxt)
        return batch, consumed, False

    async def _emit_batch_safely(
        self, batch: list[tuple[OutputEventKind, Mapping[str, Any]]]
    ) -> None:
        try:
            if (
                len(batch) > 1
                and type(self._bus).emit is OutputEventBus.emit
            ):
                await self._bus.emit_batch(
                    thread_key=self._thread_key,
                    task_id=self._task_id,
                    session_id=self._session_id,
                    specialist=self._specialist,
                    items=batch,
                )
                return
            for kind, payload in batch:
                await self._bus.emit(
                    thread_key=self._thread_key,
                    task_id=self._task_id,
                    session_id=self._session_id,
                    specialist=self._specialist,
                    kind=kind,
                    payload=payload,
                )
        except Exception:
            logger.exception("Failed to emit bridged OutputEvent")

    async def _drain(self) -> None:
        while True:
            first = await self._queue.get()
            if first is None:
                self._queue.task_done()
                return
            batch, consumed, stop = self._pop_ready_batch(first)
            try:
                await self._emit_batch_safely(batch)
            finally:
                for _ in range(consumed):
                    self._queue.task_done()
            if stop:
                return

    async def _emit_settled_tools(self, upto_step: int) -> None:
        if self._store is None or upto_step <= self._last_emitted_tool_step:
            return
        from nextloop import ToolCallTrace, project_traces

        from .progress import latest_turn_events, summarize_tool_args

        try:
            events = latest_turn_events(
                await self._store.load_surface(self._session_id)
            )
            traces = project_traces(events)
        except Exception:  # noqa: BLE001
            logger.debug("Tool trace projection unavailable", exc_info=True)
            return
        by_step: dict[int, list[dict[str, Any]]] = {}
        for tr in traces:
            if not isinstance(tr, ToolCallTrace):
                continue
            if tr.step > upto_step or tr.step <= self._last_emitted_tool_step:
                continue
            bucket = by_step.setdefault(tr.step, [])
            bucket.append(
                {
                    "index": len(bucket),
                    "name": tr.name,
                    "args_summary": summarize_tool_args(tr.name, tr.arguments),
                    "done": True,
                    "is_error": tr.is_error,
                    "duration_ms": tr.duration_ms,
                }
            )
        for step in sorted(by_step):
            await self._bus.emit(
                thread_key=self._thread_key,
                task_id=self._task_id,
                session_id=self._session_id,
                specialist=self._specialist,
                kind="step",
                payload={"step": step, "tools": by_step[step]},
            )
        self._last_emitted_tool_step = max(
            self._last_emitted_tool_step, upto_step
        )

    def publish(self, event: PreviewEvent) -> None:
        """Translate nextloop token deltas and step starts into OutputEvents."""
        if self.card_bridge is not None:
            self.card_bridge.publish(event)
        if event.kind == PreviewKind.ATTEMPT_STARTED and event.step > 1:
            prev_step = event.step - 1
            self._loop.call_soon_threadsafe(
                self._spawn_settled_tools, prev_step
            )
        mapped = self._map_preview(event)
        if mapped is None:
            return
        kind, payload = mapped
        with self._lock:
            if self._closed:
                return
            self._loop.call_soon_threadsafe(self._enqueue, kind, payload)

    def _spawn_settled_tools(self, upto_step: int) -> None:
        with self._lock:
            if self._closed or self._loop.is_closed():
                return
        self._request_settled_tools(upto_step)

    def _request_settled_tools(self, upto_step: int) -> None:
        self._requested_tool_step = max(self._requested_tool_step, upto_step)
        if self._trace_task is not None and not self._trace_task.done():
            return
        self._trace_task = asyncio.create_task(self._drain_tool_steps())

    async def _drain_tool_steps(self) -> None:
        while self._last_emitted_tool_step < self._requested_tool_step:
            target = self._requested_tool_step
            try:
                await self._emit_settled_tools(target)
            except Exception:  # noqa: BLE001
                logger.debug("Settled tool step emit skipped", exc_info=True)
            finally:
                self._last_emitted_tool_step = max(
                    self._last_emitted_tool_step, target
                )

    @staticmethod
    def _map_preview(
        event: PreviewEvent,
    ) -> tuple[OutputEventKind, dict[str, Any]] | None:
        from .progress import summarize_tool_args

        if event.kind == PreviewKind.DELTA:
            channel = str(event.delta.get("channel", "content"))
            delta = str(event.delta.get("delta", ""))
            if channel == "content" and delta:
                return "text_delta", {
                    "step": event.step,
                    "delta": delta,
                }
            if channel == "tool_call":
                name = str(event.delta.get("name_delta", ""))
                args_delta = str(event.delta.get("arguments_delta", ""))
                return "step", {
                    "step": event.step,
                    "channel": "tool_call",
                    "index": int(event.delta.get("index", 0)),
                    "name": name,
                    "args_delta": args_delta,
                    "args_summary": summarize_tool_args(name, args_delta),
                }
            return None
        if event.kind == PreviewKind.ATTEMPT_STARTED:
            return "step", {"step": event.step, "status": "running"}
        is_retry = (
            event.kind == PreviewKind.ATTEMPT_ENDED
            and event.delta.get("will_retry")
        )
        if is_retry:
            return "step", {
                "step": event.step,
                "status": "retry",
                "attempt": event.attempt + 1,
            }
        if event.snapshot is not None and event.snapshot.tool_calls:
            return "step", {
                "step": event.step,
                "tools": [
                    {
                        "index": idx,
                        "name": call.name,
                        "args_summary": summarize_tool_args(
                            call.name, call.arguments
                        ),
                    }
                    for idx, call in enumerate(event.snapshot.tool_calls)
                ],
            }
        return None

    async def flush(self) -> None:
        """Drain pending event writes and flush optional Feishu card bridge."""
        async with self._flush_lock:
            with self._lock:
                if not self._closed:
                    self._closed = True
                    self._loop.call_soon_threadsafe(self._signal_close)
            await self._close_signalled.wait()
            drainer = self._drainer
            if drainer is not None:
                await drainer
                self._drainer = None
            if self.card_bridge is not None:
                await self.card_bridge.flush()
            self._request_settled_tools(10_000)
            if self._trace_task is not None:
                await self._trace_task
