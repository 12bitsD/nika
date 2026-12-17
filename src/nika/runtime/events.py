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
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any

from nextloop import EventType, PreviewEvent, PreviewKind, ToolCallTrace

from nika.contracts import OutputEvent, OutputEventKind
from nika.core.context_meter import CONTEXT_METERS
from nika.core.progress import PreviewProgressBridge
from nika.error_view import redact_display_text
from nika.storage.db import NikaLedger
from nika.workspace.workspace_browser import (
    WorkspaceActivityTracker,
    extract_tool_ws_hint,
)

_SUBSCRIBER_QUEUE_MAX = 256
_SSE_REPLAY_PAGE_SIZE = 200
_BRIDGE_BATCH_MAX = 128
_BRIDGE_QUEUE_MAX = 4096
_DELTA_FLUSH_INTERVAL_S = 0.05
_DELTA_BATCH_MAX = 64
_DELTA_BYTES_MAX = 32 * 1024

_PRE_SLICE_THRESHOLD = 32 * 1024
_PRE_SLICE_CHARS = 12 * 1024
_OFFLOAD_RAW_THRESHOLD = 8 * 1024
_TOOL_FIELD_CAP = 8 * 1024
_TOOL_FIELD_CAP_MANY = 2 * 1024
_EDIT_DIFF_CAP = 16 * 1024
_SEAM_TAIL_RE = re.compile(r"[A-Za-z0-9_+/=:.-]{3,1024}$")
_SEAM_HEAD_RE = re.compile(r"^[A-Za-z0-9_+/=:.-]{3,1024}")
_DANGLING_KV_RE = re.compile(
    r"(?i)(?:^|(?<=[\s;]))(?:export\s+)?"
    r"[A-Za-z_][A-Za-z0-9_]{0,127}[:=]\s*[\"']?[A-Za-z0-9_+/=-]{0,512}$"
)

logger = logging.getLogger(__name__)


def _utf8_head(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    return raw[: max(0, max_bytes)].decode("utf-8", errors="ignore")


def _utf8_tail(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes or max_bytes <= 0:
        return text if max_bytes > 0 and len(raw) <= max_bytes else ""
    return raw[-max_bytes:].decode("utf-8", errors="ignore")


def _clip(text: str, cap_bytes: int = _TOOL_FIELD_CAP) -> tuple[str, bool, int]:
    """Redact before clipping; bound regex work on huge outputs to head+tail."""
    total = len(text)
    omitted: int | None = None
    if total > _PRE_SLICE_THRESHOLD:
        raw_head = text[:_PRE_SLICE_CHARS]
        cut_tail = _SEAM_TAIL_RE.sub("", raw_head[-1024:])
        head_src = (
            raw_head[:-1024] + cut_tail if len(raw_head) > 1024 else cut_tail
        )
        seam = _DANGLING_KV_RE.sub("", head_src[-640:])
        head_src = head_src[:-640] + seam if len(head_src) > 640 else seam
        tail_src = _SEAM_HEAD_RE.sub("", text[-_PRE_SLICE_CHARS:])
        omitted = max(0, total - len(head_src) - len(tail_src))
        head_red = redact_display_text(head_src)
        tail_red = redact_display_text(tail_src)
    else:
        red = redact_display_text(text)
        if len(red.encode("utf-8", errors="replace")) <= cap_bytes:
            return red, False, total
        head_red = red
        tail_red = red
    head_out = ""
    tail_out = ""
    for _ in range(2):
        note_n = (
            omitted
            if omitted is not None
            else max(0, total - len(head_out) - len(tail_out))
        )
        marker = f"\n… [truncated {note_n} chars] …\n"
        avail = max(0, cap_bytes - len(marker.encode("utf-8")))
        head_out = _utf8_head(head_red, (avail * 3) // 4)
        tail_budget = avail - len(head_out.encode("utf-8"))
        tail_out = _utf8_tail(tail_red, tail_budget)
        if omitted is None:
            omitted = max(0, total - len(head_out) - len(tail_out))
    marker = f"\n… [truncated {omitted} chars] …\n"
    avail = max(0, cap_bytes - len(marker.encode("utf-8")))
    head_out = _utf8_head(head_out, (avail * 3) // 4)
    tail_out = _utf8_tail(
        tail_out, max(0, avail - len(head_out.encode("utf-8")))
    )
    return head_out + marker + tail_out, True, total


def _format_tool_args(raw_args: str, cap_bytes: int) -> tuple[str, bool]:
    pretty = raw_args
    if len(raw_args) <= _PRE_SLICE_THRESHOLD and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
    clipped, truncated, _ = _clip(pretty, cap_bytes)
    return clipped, truncated


def _redact_edit_meta(raw: Mapping[str, Any]) -> dict[str, Any]:
    diff, clipped, _ = _clip(str(raw.get("diff") or ""), _EDIT_DIFF_CAP)
    return {
        "path": redact_display_text(str(raw.get("path") or ""))[:500],
        "diff": diff,
        "diff_truncated": bool(raw.get("diff_truncated")) or clipped,
        "added_lines": int(raw.get("added_lines") or 0),
        "removed_lines": int(raw.get("removed_lines") or 0),
        "stats_truncated": bool(raw.get("stats_truncated")),
    }


def _format_step_tools(
    items: Sequence[tuple[ToolCallTrace, Mapping[str, Any] | None]],
) -> list[dict[str, Any]]:
    from nika.core.progress import summarize_tool_args

    cap = _TOOL_FIELD_CAP_MANY if len(items) > 4 else _TOOL_FIELD_CAP
    out: list[dict[str, Any]] = []
    for idx, (tr, outcome) in enumerate(items):
        if isinstance(tr.result, str):
            raw_output = tr.result
        elif tr.result is None:
            raw_output = ""
        else:
            raw_output = json.dumps(tr.result, ensure_ascii=False, default=str)
        args_text, args_trunc = _format_tool_args(tr.arguments or "", cap)
        out_text, out_trunc, total_chars = _clip(raw_output, cap)
        summary = redact_display_text(
            summarize_tool_args(tr.name, tr.arguments or "")
        )
        entry: dict[str, Any] = {
            "index": idx,
            "call_id": tr.call_id,
            "name": tr.name,
            "args_summary": summary,
            "args": args_text,
            "args_truncated": args_trunc,
            "output": out_text,
            "output_truncated": out_trunc,
            "total_output_chars": total_chars,
            "done": True,
            "is_error": tr.is_error,
            "duration_ms": tr.duration_ms,
        }
        structured = (
            outcome.get("structured") if isinstance(outcome, Mapping) else None
        )
        edit = (
            structured.get("edit") if isinstance(structured, Mapping) else None
        )
        if isinstance(edit, Mapping):
            entry["edit"] = _redact_edit_meta(edit)
        if not tr.is_error:
            ws_hint = extract_tool_ws_hint(tr.name, tr.arguments or "")
            if ws_hint is None and isinstance(edit, Mapping):
                ws_hint = extract_tool_ws_hint(
                    tr.name if tr.name else "edit",
                    {"path": edit.get("path") or ""},
                )
            if ws_hint is not None:
                entry["ws"] = ws_hint
        out.append(entry)
    return out


def _is_tool_arg_step(
    kind: OutputEventKind, payload: Mapping[str, Any]
) -> bool:
    return (
        kind == "step"
        and payload.get("channel") == "tool_call"
        and not payload.get("tools")
    )


def _is_coalescable(kind: OutputEventKind, payload: Mapping[str, Any]) -> bool:
    return kind == "text_delta" or _is_tool_arg_step(kind, payload)


def _same_stream_item(
    prev: tuple[OutputEventKind, Mapping[str, Any]],
    nxt: tuple[OutputEventKind, Mapping[str, Any]],
) -> bool:
    pk, pp = prev
    nk, np_ = nxt
    if pk != nk or pp.get("step") != np_.get("step"):
        return False
    if pk == "text_delta":
        return pp.get("channel") == np_.get("channel")
    if _is_tool_arg_step(pk, pp) and _is_tool_arg_step(nk, np_):
        return pp.get("index") == np_.get("index")
    return False


def _stream_item_nbytes(
    kind: OutputEventKind, payload: Mapping[str, Any]
) -> int:
    if kind == "text_delta":
        return len(str(payload.get("delta", "")).encode("utf-8"))
    return len(str(payload.get("args_delta", "")).encode("utf-8"))


def _merge_tool_name(prev: str, delta: str) -> str:
    """Merge two already-accumulated tool-name snapshots (raw name_delta
    chunks are concatenated verbatim in publish(), never passed here)."""
    if delta.startswith(prev):
        return delta
    if prev.startswith(delta):
        return prev
    return prev + delta


def _merge_tool_arg_payload(
    prev: Mapping[str, Any], nxt: Mapping[str, Any]
) -> dict[str, Any]:
    from nika.core.progress import summarize_tool_args

    name = _merge_tool_name(str(prev.get("name", "")), str(nxt.get("name", "")))
    args = str(prev.get("args_delta", "")) + str(nxt.get("args_delta", ""))
    return {
        **prev,
        "name": name,
        "args_delta": args,
        "args_summary": redact_display_text(summarize_tool_args(name, args)),
    }


def _stream_window_barrier(
    first: tuple[OutputEventKind, Mapping[str, Any]],
    nxt: tuple[OutputEventKind, Mapping[str, Any]],
) -> bool:
    """Whether ``nxt`` must terminate the current coalescing window.

    Parallel tool calls interleave fragments across indices within the same
    step/attempt; only non-coalescable events, text-vs-tool switches, channel
    changes, or step/attempt boundaries cut the window.
    """
    fk, fp = first
    nk, np_ = nxt
    if not _is_coalescable(nk, np_):
        return True
    if fk == "text_delta":
        return nk != "text_delta" or fp.get("channel") != np_.get("channel")
    return (
        not _is_tool_arg_step(nk, np_)
        or fp.get("step") != np_.get("step")
        or fp.get("attempt") != np_.get("attempt")
    )


def _tool_segment_key(payload: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    return (payload.get("step"), payload.get("attempt"), payload.get("index"))


def _compact_tool_arg_items(
    items: Sequence[tuple[OutputEventKind, Mapping[str, Any]]],
) -> list[tuple[OutputEventKind, Mapping[str, Any]]]:
    """Coalesce same-(step, attempt, index) tool_call fragments per segment.

    Interleaved parallel tool calls merge into their own (step, attempt,
    index) segment within a barrier-delimited batch. Text deltas and barrier
    events (attempt start/end, retry, settled tools, final, close) are kept
    verbatim in order and reset all open segments, so coalescing never
    crosses task/step/index/retry/cancel boundaries. Each merged segment is
    capped at _DELTA_BATCH_MAX events / _DELTA_BYTES_MAX.
    """
    out: list[tuple[OutputEventKind, Mapping[str, Any]]] = []
    runs: dict[tuple[Any, Any, Any], tuple[int, int, int]] = {}
    for kind, payload in items:
        if not _is_tool_arg_step(kind, payload):
            runs.clear()
            out.append(
                (kind, payload if kind == "text_delta" else dict(payload))
            )
            continue
        nbytes = _stream_item_nbytes(kind, payload)
        key = _tool_segment_key(payload)
        active = runs.get(key)
        if (
            active is not None
            and active[1] < _DELTA_BATCH_MAX
            and active[2] + nbytes <= _DELTA_BYTES_MAX
        ):
            idx, count, run_bytes = active
            pk, pp = out[idx]
            out[idx] = (pk, _merge_tool_arg_payload(pp, payload))
            runs[key] = (idx, count + 1, run_bytes + nbytes)
            continue
        runs[key] = (len(out), 1, nbytes)
        out.append((kind, dict(payload)))
    return out


class OutputEventBus:
    """SQLite-backed pub/sub bus for real-time cross-channel OutputEvents."""

    def __init__(self, ledger: NikaLedger) -> None:
        self._ledger = ledger
        self._thread_subs: dict[str, set[asyncio.Queue[OutputEvent]]] = {}
        self._global_subs: set[asyncio.Queue[OutputEvent]] = set()
        self._overflowed: set[asyncio.Queue[OutputEvent]] = set()
        self.workspace_activity = WorkspaceActivityTracker()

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
        (event,) = await self._ledger.append_output_events_batch(
            thread_key=thread_key,
            task_id=task_id,
            session_id=session_id,
            specialist=specialist,
            items=((kind, payload),),
            touch_updated_at=(kind != "text_delta"),
        )
        if event.kind == "step":
            self.workspace_activity.record(
                thread_key,
                seq=event.seq,
                session_id=session_id,
                specialist=specialist,
                payload=event.payload,
                created_at=event.created_at,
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
            touch_updated_at=any(kind != "text_delta" for kind, _ in items),
        )
        for event in events:
            if event.kind == "step":
                self.workspace_activity.record(
                    thread_key,
                    seq=event.seq,
                    session_id=session_id,
                    specialist=specialist,
                    payload=event.payload,
                    created_at=event.created_at,
                )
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
        self._tool_names: dict[tuple[int, int], str] = {}
        self._tool_run_started_at: float | None = None
        self._trace_task: asyncio.Task[None] | None = None
        self._surface_task: asyncio.Task[None] | None = None
        self._meter = CONTEXT_METERS.meter_for(session_id)
        self._ttft_sent_steps: set[int] = set()
        self._last_ctx_mono = 0.0
        self._last_ctx_sig: tuple[int, int] = (-1, -1)
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._flush_lock = asyncio.Lock()
        self._closed = False
        self._close_signalled = asyncio.Event()
        self._queue: asyncio.Queue[
            tuple[OutputEventKind, dict[str, Any]] | None
        ] = asyncio.Queue(maxsize=_BRIDGE_QUEUE_MAX)
        self._overflow_items: deque[tuple[OutputEventKind, dict[str, Any]]] = (
            deque()
        )
        self._drainer: asyncio.Task[None] | None = None
        self._closing = False
        self._close_sentinel_queued = False

    def set_context_config(
        self,
        *,
        context_window: int,
        output_reserve: int,
        base_overhead_bytes: int,
    ) -> None:
        self._meter.set_config(
            context_window=context_window,
            output_reserve=output_reserve,
            base_overhead_bytes=base_overhead_bytes,
        )

    def _context_snapshot(self) -> dict[str, Any]:
        return self._meter.snapshot(
            session_id=self._session_id,
            specialist=self._specialist,
            can_compact=False,
        )

    def _throttled_context(
        self, *, force: bool = False
    ) -> dict[str, Any] | None:
        snap = self._context_snapshot()
        totals = snap["totals"]
        sig = (int(totals["steps"]), int(totals["compactions"]))
        now = time.monotonic()
        if (
            not force
            and sig == self._last_ctx_sig
            and now - self._last_ctx_mono < 1.0
        ):
            return None
        self._last_ctx_mono = now
        self._last_ctx_sig = sig
        return snap

    def _attach_ttft(
        self, event: PreviewEvent, payload: dict[str, Any], *, always: bool
    ) -> None:
        if not always and event.step in self._ttft_sent_steps:
            return
        step_ms, turn_ms = CONTEXT_METERS.ttft_for(
            self._session_id, event.turn, event.step
        )
        if step_ms is None:
            return
        self._ttft_sent_steps.add(event.step)
        payload["ttft_ms"] = step_ms
        if turn_ms is not None:
            payload["turn_ttft_ms"] = turn_ms

    def _enrich_preview(
        self,
        event: PreviewEvent,
        kind: OutputEventKind,
        payload: dict[str, Any],
    ) -> None:
        if event.kind == PreviewKind.DELTA:
            self._attach_ttft(event, payload, always=False)
            return
        if event.kind == PreviewKind.ATTEMPT_STARTED:
            payload["attempt"] = event.attempt
            ctx = self._throttled_context(force=event.step == 1)
            if ctx is not None:
                payload["context"] = ctx
            return
        if event.kind == PreviewKind.ATTEMPT_ENDED and payload.get("tools"):
            self._attach_ttft(event, payload, always=True)
            payload["context"] = self._context_snapshot()

    def _enqueue(self, kind: OutputEventKind, payload: dict[str, Any]) -> None:
        if self._drainer is not None and self._drainer.done():
            logger.warning("Dropping bridged %s: drainer stopped", kind)
            return
        if self._close_sentinel_queued:
            logger.warning("Dropping bridged %s: bridge is closing", kind)
            return
        if self._drainer is None:
            self._drainer = asyncio.create_task(self._drain())
        if self._queue.full() or self._overflow_items:
            self._coalesce_into_full_queue(kind, payload)
        else:
            self._queue.put_nowait((kind, payload))
        self._arm_close_sentinel()

    @staticmethod
    def _merge_delta_payload(
        prev: Mapping[str, Any], nxt: Mapping[str, Any]
    ) -> dict[str, Any]:
        merged = dict(prev)
        merged["delta"] = str(prev.get("delta", "")) + str(nxt.get("delta", ""))
        if "ttft_ms" in nxt and "ttft_ms" not in merged:
            merged["ttft_ms"] = nxt["ttft_ms"]
        return merged

    def _compact_full_queue(
        self, drained: list[tuple[OutputEventKind, dict[str, Any]] | None]
    ) -> list[tuple[OutputEventKind, dict[str, Any]] | None]:
        """Coalesce text deltas and per-(step, index) tool fragments between
        barrier events so interleaved parallel tool streams shrink in place."""
        out: list[tuple[OutputEventKind, dict[str, Any]] | None] = []
        runs: dict[tuple[Any, ...], tuple[int, int]] = {}
        for item in drained:
            if item is None or not _is_coalescable(item[0], item[1]):
                runs.clear()
                out.append(item)
                continue
            kind, payload = item
            key: tuple[Any, ...] = (
                ("text", payload.get("step"), payload.get("channel"))
                if kind == "text_delta"
                else ("tool", *_tool_segment_key(payload))
            )
            nbytes = _stream_item_nbytes(kind, payload)
            active = runs.get(key)
            if active is not None and active[1] + nbytes <= _DELTA_BYTES_MAX:
                idx, run_bytes = active
                pk, pp = out[idx]  # type: ignore[misc]
                merged = (
                    self._merge_delta_payload(pp, payload)
                    if pk == "text_delta"
                    else _merge_tool_arg_payload(pp, payload)
                )
                out[idx] = (pk, merged)
                runs[key] = (idx, run_bytes + nbytes)
                continue
            runs[key] = (len(out), nbytes)
            out.append((kind, dict(payload)))
        return out

    def _coalesce_into_full_queue(
        self, kind: OutputEventKind, payload: dict[str, Any]
    ) -> None:
        """Bound memory under SQLite stalls without spawning writer tasks."""
        if not self._overflow_items:
            if not self._close_sentinel_queued:
                drained: list[
                    tuple[OutputEventKind, dict[str, Any]] | None
                ] = []
                while True:
                    try:
                        item = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    self._queue.task_done()
                    drained.append(item)
                for surviving in self._compact_full_queue(drained):
                    self._queue.put_nowait(surviving)
            if not self._queue.full():
                self._queue.put_nowait((kind, payload))
                return
        self._overflow_items.append((kind, payload))
        if len(self._overflow_items) > 256:
            self._overflow_items = deque(
                self._compact_full_queue(list(self._overflow_items))  # type: ignore[arg-type]
            )

    def _refill_queue_from_overflow(self) -> None:
        """Feed older overflow items into the queue before newer items/sentinel."""
        while self._overflow_items and not self._queue.full():
            self._queue.put_nowait(self._overflow_items.popleft())

    def _arm_close_sentinel(self) -> None:
        if (
            not self._closing
            or self._close_sentinel_queued
            or self._overflow_items
            or self._drainer is None
            or self._drainer.done()
        ):
            return
        try:
            self._queue.put_nowait(None)
            self._close_sentinel_queued = True
        except asyncio.QueueFull:
            pass

    def _signal_close(self) -> None:
        self._closing = True
        self._arm_close_sentinel()
        self._close_signalled.set()

    def _pop_ready_batch(
        self, batch: list[tuple[OutputEventKind, Mapping[str, Any]]]
    ) -> bool:
        self._refill_queue_from_overflow()
        while len(batch) < _BRIDGE_BATCH_MAX:
            try:
                nxt = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return False
            if nxt is None:
                return True
            batch.append(nxt)
        return False

    async def _emit_batch_safely(
        self, batch: list[tuple[OutputEventKind, Mapping[str, Any]]]
    ) -> None:
        try:
            if len(batch) > 1 and type(self._bus).emit is OutputEventBus.emit:
                await self._bus.emit_batch(
                    thread_key=self._thread_key,
                    task_id=self._task_id,
                    session_id=self._session_id,
                    specialist=self._specialist,
                    items=_compact_tool_arg_items(batch),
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

    @staticmethod
    def _delta_nbytes(payload: Mapping[str, Any]) -> int:
        return len(str(payload.get("delta", "")).encode("utf-8"))

    async def _await_stream_more(
        self,
        batch: list[tuple[OutputEventKind, Mapping[str, Any]]],
        first_kind: OutputEventKind,
        initial_nbytes: int,
        deadline: float,
    ) -> bool:
        nbytes = initial_nbytes
        first_item = batch[0]
        while len(batch) < _DELTA_BATCH_MAX and nbytes < _DELTA_BYTES_MAX:
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                break
            try:
                nxt = await asyncio.wait_for(
                    self._queue.get(), timeout=remaining
                )
            except TimeoutError:
                break
            if nxt is None:
                return True
            batch.append(nxt)
            if _stream_window_barrier(first_item, nxt):
                break
            nbytes += _stream_item_nbytes(nxt[0], nxt[1])
        return False

    async def _collect_batch(
        self,
        batch: list[tuple[OutputEventKind, Mapping[str, Any]]],
        last_delta_at: float,
    ) -> bool:
        stop = self._pop_ready_batch(batch)
        first_kind = batch[0][0]
        if stop or any(
            kind != first_kind or not _is_coalescable(kind, payload)
            for kind, payload in batch
        ):
            return stop
        now = self._loop.time()
        if self._queue.full():
            return False
        if first_kind == "text_delta":
            if now - last_delta_at >= _DELTA_FLUSH_INTERVAL_S:
                return False
            deadline = now + _DELTA_FLUSH_INTERVAL_S
        else:
            run_start = self._tool_run_started_at
            deadline = (run_start if run_start is not None else now) + (
                _DELTA_FLUSH_INTERVAL_S
            )
            if deadline <= now:
                return False
        nbytes = sum(
            _stream_item_nbytes(kind, payload) for kind, payload in batch
        )
        return await self._await_stream_more(
            batch, first_kind, nbytes, deadline
        )

    async def _flush_unconsumed(self) -> None:
        pending: list[tuple[OutputEventKind, Mapping[str, Any]]] = list(
            self._overflow_items
        )
        self._overflow_items.clear()
        popped = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            popped += 1
            if item is not None:
                pending.append(item)
        try:
            if pending:
                await asyncio.shield(self._emit_batch_safely(pending))
        finally:
            for _ in range(popped):
                self._queue.task_done()

    async def _drain(self) -> None:
        last_delta_at = 0.0
        try:
            while True:
                batch: list[tuple[OutputEventKind, Mapping[str, Any]]] = []
                stop = False
                try:
                    self._refill_queue_from_overflow()
                    first = await self._queue.get()
                    if first is None:
                        self._queue.task_done()
                        self._refill_queue_from_overflow()
                        if self._overflow_items:
                            continue
                        return
                    batch.append(first)
                    try:
                        stop = await self._collect_batch(batch, last_delta_at)
                    except asyncio.CancelledError:
                        # Hard cancel during the coalesce window: persist the
                        # dequeued tail best-effort before unwinding.
                        await asyncio.shield(self._emit_batch_safely(batch))
                        raise
                    self._tool_run_started_at = None
                    if any(kind != "text_delta" for kind, _ in batch):
                        last_delta_at = 0.0
                    else:
                        last_delta_at = self._loop.time()
                    # Shield persistence of the already-dequeued batch: if
                    # flush() is cancelled mid-emit, the finally block below
                    # marks these items task_done(), so an interrupted write
                    # would silently drop them from both queue and ledger.
                    emit_task = asyncio.create_task(
                        self._emit_batch_safely(batch)
                    )
                    try:
                        await asyncio.shield(emit_task)
                    except asyncio.CancelledError:
                        with suppress(asyncio.CancelledError):
                            await emit_task
                        raise
                finally:
                    # +1 balances the None stop sentinel popped by
                    # _collect_batch/_pop_ready_batch but not added to batch.
                    for _ in range(len(batch) + (1 if stop else 0)):
                        self._queue.task_done()
                    self._refill_queue_from_overflow()
                    self._arm_close_sentinel()
                if stop:
                    return
        finally:
            await self._flush_unconsumed()

    async def _wait_pending_deltas(self) -> None:
        drainer = self._drainer
        if drainer is None:
            return
        join_task = asyncio.create_task(self._queue.join())
        try:
            if not drainer.done():
                await asyncio.wait(
                    (join_task, drainer),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if drainer.done():
                if drainer.cancelled():
                    raise RuntimeError("Preview bridge drainer was cancelled")
                exc = drainer.exception()
                if exc is not None:
                    raise RuntimeError("Preview bridge drainer failed") from exc
        finally:
            if not join_task.done():
                join_task.cancel()
                with suppress(asyncio.CancelledError):
                    await join_task

    async def _emit_settled_tools(self, upto_step: int) -> None:
        if self._store is None or upto_step <= self._last_emitted_tool_step:
            return
        from nextloop import project_traces

        from nika.core.progress import latest_turn_events

        try:
            surface = await self._store.load_surface(self._session_id)
            self._meter.feed_surface(surface)
            events = latest_turn_events(surface)
            traces = project_traces(events)
        except Exception:  # noqa: BLE001
            logger.debug("Tool trace projection unavailable", exc_info=True)
            return
        prev_step = self._last_emitted_tool_step
        outcomes: dict[str, Mapping[str, Any]] = {}
        for ev in events:
            if (
                ev.event_type == EventType.TOOL_RESULT
                and prev_step < ev.step <= upto_step
            ):
                cid = str(ev.payload.get("call_id") or "")
                outcome = ev.payload.get("outcome")
                if cid and isinstance(outcome, Mapping):
                    outcomes[cid] = outcome
        StepItem = tuple[ToolCallTrace, Mapping[str, Any] | None]
        by_step: dict[int, list[StepItem]] = {}
        for tr in traces:
            if not isinstance(tr, ToolCallTrace):
                continue
            if tr.step > upto_step or tr.step <= prev_step:
                continue
            by_step.setdefault(tr.step, []).append(
                (tr, outcomes.get(tr.call_id))
            )
        for step in sorted(by_step):
            items = by_step[step]
            raw_size = sum(
                len(tr.arguments or "")
                + (len(tr.result) if isinstance(tr.result, str) else 0)
                for tr, _ in items
            )
            if raw_size > _OFFLOAD_RAW_THRESHOLD:
                tools = await asyncio.to_thread(_format_step_tools, items)
            else:
                tools = _format_step_tools(items)
            await self._wait_pending_deltas()
            await self._bus.emit(
                thread_key=self._thread_key,
                task_id=self._task_id,
                session_id=self._session_id,
                specialist=self._specialist,
                kind="step",
                payload={
                    "step": step,
                    "tools": tools,
                    "context": self._context_snapshot(),
                },
            )
        self._last_emitted_tool_step = max(
            self._last_emitted_tool_step, upto_step
        )

    def _record_preview_meter(self, event: PreviewEvent) -> None:
        if event.kind in (
            PreviewKind.ATTEMPT_STARTED,
            PreviewKind.ATTEMPT_ENDED,
        ):
            # Attempt/retry boundary: never carry tool names across attempts.
            self._tool_names.clear()
        if event.kind == PreviewKind.ATTEMPT_STARTED:
            self._meter.record_live_step_start(event.turn, event.step)
            if event.step == 1:
                self._loop.call_soon_threadsafe(self._spawn_turn_surface)
            else:
                self._loop.call_soon_threadsafe(
                    self._spawn_settled_tools, event.step - 1
                )
        elif (
            event.kind == PreviewKind.ATTEMPT_ENDED
            and event.snapshot is not None
            and event.snapshot.usage is not None
        ):
            self._meter.record_live_usage(
                event.snapshot.usage,
                turn=event.turn,
                step=event.step,
                attempt=event.attempt,
                includes_cached=getattr(
                    event.snapshot.usage, "input_includes_cached", True
                ),
            )

    def publish(self, event: PreviewEvent) -> None:
        """Translate nextloop token deltas and step starts into OutputEvents."""
        if self.card_bridge is not None:
            self.card_bridge.publish(event)
        self._record_preview_meter(event)
        mapped = self._map_preview(event)
        if mapped is None:
            return
        kind, payload = mapped
        if _is_tool_arg_step(kind, payload):
            if self._queue.empty() and self._tool_run_started_at is None:
                self._tool_run_started_at = self._loop.time()
            key = (int(payload.get("step", 0)), int(payload.get("index", 0)))
            resolved = self._tool_names.get(key, "") + str(
                payload.get("name", "")
            )
            if resolved:
                if len(self._tool_names) >= 32:
                    self._tool_names.pop(next(iter(self._tool_names)))
                self._tool_names[key] = resolved
                payload["name"] = resolved
        self._enrich_preview(event, kind, payload)
        with self._lock:
            if self._closed:
                return
            self._loop.call_soon_threadsafe(self._enqueue, kind, payload)

    def _spawn_turn_surface(self) -> None:
        with self._lock:
            if self._closed or self._loop.is_closed() or self._store is None:
                return
            if self._surface_task is not None and not self._surface_task.done():
                return
            self._surface_task = self._loop.create_task(
                self._load_turn_surface()
            )

    async def _load_turn_surface(self) -> None:
        if self._store is None:
            return
        try:
            surface = await self._store.load_surface(self._session_id)
            self._meter.feed_surface(surface)
        except Exception:  # noqa: BLE001
            logger.debug("Turn surface meter refresh skipped", exc_info=True)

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
        from nika.core.progress import summarize_tool_args

        def _safe_summary(name: str, raw: str) -> str:
            return redact_display_text(summarize_tool_args(name, raw))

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
                    "attempt": event.attempt,
                    "channel": "tool_call",
                    "index": int(event.delta.get("index", 0)),
                    "name": name,
                    "args_delta": args_delta,
                    "args_summary": _safe_summary(name, args_delta),
                }
            return None
        if event.kind == PreviewKind.ATTEMPT_STARTED:
            return "step", {"step": event.step, "status": "running"}
        is_retry = event.kind == PreviewKind.ATTEMPT_ENDED and event.delta.get(
            "will_retry"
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
                        "args_summary": _safe_summary(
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
            try:
                await self._close_signalled.wait()
            except asyncio.CancelledError:
                drainer = self._drainer
                if drainer is not None and not drainer.done():
                    drainer.cancel()
                    with suppress(asyncio.CancelledError):
                        await drainer
                raise
            drainer = self._drainer
            if drainer is not None:
                if drainer.done():
                    if drainer.cancelled():
                        raise RuntimeError(
                            "Preview bridge drainer was cancelled"
                        )
                    exc = drainer.exception()
                    if exc is not None:
                        raise RuntimeError(
                            "Preview bridge drainer failed"
                        ) from exc
                else:
                    try:
                        await drainer
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if drainer.cancelled() and (
                            current is None or not current.cancelling()
                        ):
                            raise RuntimeError(
                                "Preview bridge drainer was cancelled"
                            ) from None
                        if not drainer.done():
                            drainer.cancel()
                            with suppress(asyncio.CancelledError):
                                await drainer
                        raise
                self._drainer = None
            if self.card_bridge is not None:
                await self.card_bridge.flush()
            self._request_settled_tools(10_000)
            if self._surface_task is not None:
                await self._surface_task
            if self._trace_task is not None:
                await self._trace_task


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
