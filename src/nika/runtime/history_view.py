"""Lossless history compaction and bounded initial turn windowing.

Only drops or coalesces OutputEvents whose rendered state is provably
overwritten or ignored by FeedView during history replay:
- `task_started`: prompts are already rendered from `/history` `turns`.
- `text_delta` for tasks with a non-empty `final`/`agent_report` body: replaced.
- Remaining `text_delta`s per task: concatenated within each step, separated by
  a blank line across model steps (matching live TurnView step breaks).
- `step` events: TurnSteps keeps only the latest state per step number and the
  latest tool-name delta per (step, tool index).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from nika.contracts import (
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    OutputEvent,
    TaskKind,
)

from .events import _event_wire_dict

HISTORY_TURN_WINDOW = 40
_VISIBLE_KINDS = frozenset(
    {TaskKind.INGRESS, TaskKind.DISPATCH, TaskKind.CONSULT}
)
_ACTIVE_STATUSES = TASK_OPEN_STATUSES
_TERMINAL_STATUSES = TASK_TERMINAL_STATUSES


class CompactedTaskCache:
    """LRU cache of compacted wire-dict events for immutable terminal tasks."""

    def __init__(self, maxsize: int = 512) -> None:
        self._maxsize = maxsize
        self._items: OrderedDict[tuple[str, str], list[dict[str, Any]]] = (
            OrderedDict()
        )
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self.hits = 0
            self.misses = 0

    def get(
        self, task_id: str, updated_at: str
    ) -> list[dict[str, Any]] | None:
        key = (task_id, updated_at)
        with self._lock:
            found = self._items.get(key)
            if found is None:
                self.misses += 1
                return None
            self.hits += 1
            self._items.move_to_end(key)
            return found

    def put(
        self, task_id: str, updated_at: str, events: list[OutputEvent]
    ) -> None:
        key = (task_id, updated_at)
        wire = [_event_wire_dict(e) for e in events]
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
            elif len(self._items) >= self._maxsize:
                self._items.popitem(last=False)
            self._items[key] = wire


HISTORY_CACHE = CompactedTaskCache()


def select_turn_window(
    tasks: Sequence[Any],
    *,
    turn_limit: int = HISTORY_TURN_WINDOW,
    before_turn: str = "",
) -> tuple[list[Any], int, bool]:
    """Return (kept_visible_tasks, total_visible, has_more)."""
    visible = [t for t in tasks if t.kind in _VISIBLE_KINDS]
    total = len(visible)
    if before_turn:
        idx = next(
            (
                i
                for i, t in enumerate(visible)
                if t.task_id == before_turn
            ),
            0,
        )
        start = 0 if turn_limit <= 0 else max(0, idx - turn_limit)
        kept = visible[start:idx]
        return kept, total, idx > len(kept)
    if turn_limit <= 0 or total <= turn_limit:
        return list(visible), total, False
    tail = visible[-turn_limit:]
    keep_ids = {t.task_id for t in tail}
    for t in visible[:-turn_limit]:
        if t.status in _ACTIVE_STATUSES:
            keep_ids.add(t.task_id)
    kept = [t for t in visible if t.task_id in keep_ids]
    return kept, total, len(kept) < total


def select_tail_turn_ids(
    tasks: Sequence[Any],
    *,
    turn_limit: int = HISTORY_TURN_WINDOW,
    before_turn: str = "",
) -> list[str]:
    """Ids of the contiguous tail window, excluding pinned ancient active turns."""
    visible = [t for t in tasks if t.kind in _VISIBLE_KINDS]
    if before_turn:
        kept, _total, _more = select_turn_window(
            tasks, turn_limit=turn_limit, before_turn=before_turn
        )
        return [t.task_id for t in kept]
    if turn_limit <= 0 or len(visible) <= turn_limit:
        return [t.task_id for t in visible]
    return [t.task_id for t in visible[-turn_limit:]]


def _final_body_task_ids(events: Sequence[OutputEvent]) -> set[str]:
    return {
        e.task_id
        for e in events
        if e.kind in ("final", "agent_report")
        and str(e.payload.get("text") or "").strip()
    }


def _skip_replay_event(
    ev: OutputEvent,
    *,
    kept_task_ids: frozenset[str] | None,
    final_body_tasks: set[str],
) -> bool:
    if kept_task_ids is not None and ev.task_id:
        if ev.task_id not in kept_task_ids:
            return True
    if ev.kind == "task_started":
        return True
    if ev.kind == "text_delta":
        return ev.task_id in final_body_tasks
    return False


def _merged_task_deltas(
    first_ev: OutputEvent,
    last_ev: OutputEvent,
    chunks: list[str],
) -> OutputEvent:
    body = "".join(chunks)
    # Preserve non-delta payload fields (ttft_ms / turn_ttft_ms / attempt) from
    # both the first chunk (where ttft lands) and the last chunk.
    payload: dict[str, Any] = {
        **first_ev.payload,
        **last_ev.payload,
        "step": int(last_ev.payload.get("step") or 0),
        "delta": body,
    }
    payload["first_seq"] = first_ev.seq
    return replace(last_ev, payload=payload)


def _merged_deltas(
    deltas: dict[tuple[str, int, int], tuple[OutputEvent, OutputEvent, list[str]]],
) -> list[OutputEvent]:
    # Keep each (task, step, attempt) stream as its own event: model steps
    # restart attempt at 1, so grouping across steps by attempt would reorder
    # interleaved retries (step1/att1 + step2/att1 jumping ahead of step1/att2).
    merged = [
        _merged_task_deltas(first_ev, last_ev, chunks)
        for first_ev, last_ev, chunks in deltas.values()
    ]
    return [ev for ev in merged if ev.payload["delta"]]


class _EventCompactor:
    def __init__(
        self, *, live_task_ids: frozenset[str] = frozenset()
    ) -> None:
        self.kept: list[OutputEvent] = []
        self.tool_steps: dict[tuple[str, int, int, int], OutputEvent] = {}
        self.state_steps: dict[tuple[str, int, int], OutputEvent] = {}
        self.deltas: dict[
            tuple[str, int, int],
            tuple[OutputEvent, OutputEvent, list[str]],
        ] = {}
        self.live_task_ids = live_task_ids
        self.live_deltas: dict[
            tuple[str, int, int], tuple[OutputEvent, OutputEvent, list[str]]
        ] = {}

    def add_step(self, ev: OutputEvent) -> None:
        p = ev.payload
        snum = int(p.get("step") or 0)
        attempt = int(p.get("attempt") or 0)
        if p.get("channel") == "tool_call" and not p.get("tools"):
            idx = int(p.get("index") or 0)
            self.tool_steps[(ev.task_id, snum, attempt, idx)] = ev
            return
        if not attempt:
            # Legacy frames without attempt: bind to the latest attempt seen
            # for this (task, step) in state or tool steps.
            seen_attempts: list[int] = [
                int(k[2])
                for k in (*self.state_steps.keys(), *self.tool_steps.keys())
                if k[0] == ev.task_id and k[1] == snum and k[2]
            ]
            if seen_attempts:
                attempt = max(seen_attempts)
        key = (ev.task_id, snum, attempt)
        prev = self.state_steps.get(key)
        merged_payload = dict(p)
        if prev is not None:
            if prev.payload.get("tools") and not p.get("tools"):
                merged_payload["tools"] = prev.payload["tools"]
        # Inherit TTFT metrics only within the same (task, step, attempt) and
        # only when this event carries none of its own (never overwrite).
        for field in ("ttft_ms", "turn_ttft_ms"):
            if p.get(field) is not None:
                continue
            inherited = prev.payload.get(field) if prev is not None else None
            if inherited is None:
                for (tid2, snum2, att2, _idx), tool_ev in self.tool_steps.items():
                    if (
                        tid2 == ev.task_id
                        and snum2 == snum
                        and (att2 == attempt or att2 == 0 or attempt == 0)
                        and tool_ev.payload.get(field) is not None
                    ):
                        inherited = tool_ev.payload.get(field)
                        break
            if inherited is not None:
                merged_payload[field] = inherited
        if merged_payload != dict(p):
            ev = replace(ev, payload=merged_payload)
        self.state_steps[key] = ev

    def add_delta(self, ev: OutputEvent) -> None:
        snum = int(ev.payload.get("step") or 0)
        chunk = str(ev.payload.get("delta") or "")
        if ev.task_id in self.live_task_ids:
            # Active turns still receive live SSE deltas: keep each
            # (task, step, attempt) stream separate with its true first_seq
            # and attempt so the client records an exact per-step prefix for
            # trimming straddling merged SSE replay frames.
            attempt = int(ev.payload.get("attempt") or 0)
            live_key = (ev.task_id, snum, attempt)
            first, _last, chunks = self.live_deltas.get(
                live_key, (ev, ev, [])
            )
            chunks.append(chunk)
            self.live_deltas[live_key] = (first, ev, chunks)
            return
        attempt = int(ev.payload.get("attempt") or 0)
        step_key = (ev.task_id, snum, attempt)
        prev = self.deltas.get(step_key)
        if prev is None:
            self.deltas[step_key] = (ev, ev, [chunk])
        else:
            self.deltas[step_key] = (prev[0], ev, [*prev[2], chunk])

    def add(self, ev: OutputEvent) -> None:
        if ev.kind == "step":
            self.add_step(ev)
        elif ev.kind == "text_delta":
            self.add_delta(ev)
        else:
            self.kept.append(ev)

    def finish(self) -> list[OutputEvent]:
        out = list(self.kept)
        for (tid, snum, attempt, _idx), ev in self.tool_steps.items():
            state_ev = self.state_steps.get((tid, snum, attempt))
            if state_ev is None and attempt == 0:
                state_ev = next(
                    (
                        se
                        for (t2, s2, a2), se in self.state_steps.items()
                        if t2 == tid and s2 == snum and a2
                    ),
                    None,
                )
            if state_ev is None or ev.seq > state_ev.seq:
                out.append(ev)
        out.extend(_merged_deltas(self.deltas))
        for first_ev, last_ev, chunks in self.live_deltas.values():
            body = "".join(chunks)
            if body:
                out.append(
                    replace(
                        last_ev,
                        payload={
                            **first_ev.payload,
                            **last_ev.payload,
                            "delta": body,
                            "first_seq": first_ev.seq,
                        },
                    )
                )
        out.extend(self.state_steps.values())
        out.sort(key=lambda e: e.seq)
        return out


def compact_history_events(
    events: Sequence[OutputEvent],
    *,
    kept_task_ids: frozenset[str] | None = None,
    live_task_ids: frozenset[str] = frozenset(),
) -> list[OutputEvent]:
    """Coalesce redundant replay events while preserving rendered output."""
    final_body_tasks = _final_body_task_ids(events)
    compactor = _EventCompactor(live_task_ids=live_task_ids)
    for ev in events:
        skip = _skip_replay_event(
            ev,
            kept_task_ids=kept_task_ids,
            final_body_tasks=final_body_tasks,
        )
        if not skip:
            compactor.add(ev)
    return compactor.finish()


def uncached_window_task_ids(kept_tasks: Sequence[Any]) -> list[str]:
    """Windowed task IDs not yet served from HISTORY_CACHE."""
    return [
        t.task_id
        for t in kept_tasks
        if not (
            t.status in _TERMINAL_STATUSES
            and HISTORY_CACHE.get(t.task_id, t.updated_at) is not None
        )
    ]


def merge_windowed_events(
    kept_tasks: Sequence[Any],
    raw: Sequence[OutputEvent],
) -> list[dict[str, Any]]:
    """Compact uncached/active tasks and merge with cached terminal turns."""
    by_id = {t.task_id: t for t in kept_tasks}
    cached: list[dict[str, Any]] = []
    for t in kept_tasks:
        hit = (
            HISTORY_CACHE.get(t.task_id, t.updated_at)
            if t.status in _TERMINAL_STATUSES
            else None
        )
        if hit is not None:
            cached.extend(hit)
    grouped: dict[str, list[OutputEvent]] = {}
    live: list[OutputEvent] = []
    for e in raw:
        t = by_id.get(e.task_id)
        if t is not None and t.status in _TERMINAL_STATUSES:
            grouped.setdefault(e.task_id, []).append(e)
        else:
            live.append(e)
    for tid, evs in grouped.items():
        compacted = compact_history_events(
            evs, kept_task_ids=frozenset({tid})
        )
        HISTORY_CACHE.put(tid, by_id[tid].updated_at, compacted)
        cached.extend(_event_wire_dict(e) for e in compacted)
    live_task_ids = frozenset(e.task_id for e in live if e.task_id)
    live_wire = [
        _event_wire_dict(e)
        for e in compact_history_events(live, live_task_ids=live_task_ids)
    ]
    merged = [*cached, *live_wire]
    merged.sort(key=lambda e: int(e["seq"]))
    return merged


async def load_windowed_events(
    ledger: Any,
    thread_key: str,
    kept_tasks: Sequence[Any],
    *,
    include_thread_events: bool = True,
) -> list[dict[str, Any]]:
    """Read only uncached/active tasks and merge with cached terminal turns."""
    need_ids = uncached_window_task_ids(kept_tasks)
    raw = await ledger.list_output_events_for_tasks(
        thread_key, need_ids, include_thread_events=include_thread_events
    )
    return merge_windowed_events(kept_tasks, raw)


class TaskReplayCompactor:
    """Streaming lossless replay compactor for a single terminal task.

    Produces the exact same events as `compact_history_events` restricted to
    one task, while buffering only per-step deltas and latest step frames.
    """

    def __init__(self) -> None:
        self._compactor = _EventCompactor()
        self._has_final_body = False

    def add(self, ev: OutputEvent) -> None:
        if ev.kind in ("final", "agent_report") and str(
            ev.payload.get("text") or ""
        ).strip():
            self._has_final_body = True
        if ev.kind in ("task_started", "title_updated"):
            return
        self._compactor.add(ev)

    def finish(self) -> list[OutputEvent]:
        if self._has_final_body:
            self._compactor.deltas.clear()
        return self._compactor.finish()
