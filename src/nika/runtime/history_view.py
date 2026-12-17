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
from collections.abc import Mapping, Sequence
from typing import Any

from nika.contracts import (
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    OutputEvent,
    TaskKind,
)
from nika.core.event_wire import _event_wire_dict
from nika.core.history_compaction import (
    TaskReplayCompactor as TaskReplayCompactor,
)
from nika.core.history_compaction import (
    compact_history_events as compact_history_events,
)
from nika.core.history_compaction import (
    is_transient_replay_event as is_transient_replay_event,
)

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
    bounded = HISTORY_TURN_WINDOW if turn_limit <= 0 else turn_limit
    if before_turn:
        idx = next(
            (
                i
                for i, t in enumerate(visible)
                if t.task_id == before_turn
            ),
            0,
        )
        start = max(0, idx - bounded)
        kept = visible[start:idx]
        return kept, total, idx > len(kept)
    if total <= bounded:
        return list(visible), total, False
    tail = visible[-bounded:]
    keep_ids = {t.task_id for t in tail}
    for t in visible[:-bounded]:
        if t.status in _ACTIVE_STATUSES:
            keep_ids.add(t.task_id)
    kept = [t for t in visible if t.task_id in keep_ids]
    return kept, total, len(kept) < total


def _turn_field(turn: Any, field: str) -> Any:
    if isinstance(turn, Mapping):
        return turn.get(field)
    return getattr(turn, field)


def select_tail_turn_ids(
    turns: Sequence[Any],
    *,
    turn_limit: int = HISTORY_TURN_WINDOW,
    before_turn: str = "",
) -> list[str]:
    """Ids of the contiguous tail window served fresh by `/history`.

    Accepts task records or wire turn dicts. Pinned ancient active turns (and
    earlier paginated pages) are excluded so the client anchors its window on
    the fresh tail only.
    """
    visible = [t for t in turns if _turn_field(t, "kind") in _VISIBLE_KINDS]
    if before_turn:
        bounded = HISTORY_TURN_WINDOW if turn_limit <= 0 else turn_limit
        idx = next(
            (
                i
                for i, t in enumerate(visible)
                if _turn_field(t, "task_id") == before_turn
            ),
            0,
        )
        return [
            str(_turn_field(t, "task_id"))
            for t in visible[max(0, idx - bounded):idx]
        ]
    if turn_limit <= 0 or len(visible) <= turn_limit:
        return [str(_turn_field(t, "task_id")) for t in visible]
    return [str(_turn_field(t, "task_id")) for t in visible[-turn_limit:]]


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
