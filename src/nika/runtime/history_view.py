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
from dataclasses import dataclass, replace
from typing import Any

from nika.contracts import (
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    OutputEvent,
    TaskKind,
)
from nika.storage.ledger_records import TaskRecord, _row_to_task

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

    def get(self, task_id: str, updated_at: str) -> list[dict[str, Any]] | None:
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
            (i for i, t in enumerate(visible) if t.task_id == before_turn),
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


_VISIBLE_KIND_VALUES = tuple(sorted(k.value for k in _VISIBLE_KINDS))
_ACTIVE_STATUS_VALUES = tuple(sorted(s.value for s in _ACTIVE_STATUSES))
_ACTIVE_STATUS_SQL = (
    "status IN (" + ",".join("?" for _ in _ACTIVE_STATUS_VALUES) + ")"
)
_VISIBLE_KIND_SQL = (
    "kind IN (" + ",".join("?" for _ in _VISIBLE_KIND_VALUES) + ")"
)


def _read_visible_tasks(conn: Any, tk: str) -> list[TaskRecord]:
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE thread_key = ? AND {_VISIBLE_KIND_SQL} "
        "ORDER BY created_at ASC, rowid ASC",
        (tk, *_VISIBLE_KIND_VALUES),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


def _task_anchor(conn: Any, tk: str, task_id: str) -> tuple[str, int] | None:
    row = conn.execute(
        "SELECT created_at, rowid FROM tasks "
        "WHERE thread_key = ? AND task_id = ?",
        (tk, task_id),
    ).fetchone()
    if row is None:
        return None
    return str(row["created_at"]), int(row["rowid"])


def _has_visible_before(conn: Any, tk: str, anchor: tuple[str, int]) -> bool:
    row = conn.execute(
        f"SELECT 1 FROM tasks WHERE thread_key = ? AND {_VISIBLE_KIND_SQL} "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?)) LIMIT 1",
        (tk, *_VISIBLE_KIND_VALUES, anchor[0], anchor[0], anchor[1]),
    ).fetchone()
    return row is not None


def _fetch_visible_before(
    conn: Any, tk: str, anchor: tuple[str, int], limit: int
) -> list[TaskRecord]:
    rows = conn.execute(
        "SELECT * FROM (SELECT rowid AS _rid, * FROM tasks "
        f"WHERE thread_key = ? AND {_VISIBLE_KIND_SQL} "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?)) "
        "ORDER BY created_at DESC, _rid DESC LIMIT ?) "
        "ORDER BY created_at ASC, _rid ASC",
        (tk, *_VISIBLE_KIND_VALUES, anchor[0], anchor[0], anchor[1], limit),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


def _fetch_latest_visible(conn: Any, tk: str, limit: int) -> list[TaskRecord]:
    rows = conn.execute(
        "SELECT * FROM (SELECT rowid AS _rid, * FROM tasks "
        f"WHERE thread_key = ? AND {_VISIBLE_KIND_SQL} "
        "ORDER BY created_at DESC, _rid DESC LIMIT ?) "
        "ORDER BY created_at ASC, _rid ASC",
        (tk, *_VISIBLE_KIND_VALUES, limit),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


def _fetch_active_before(
    conn: Any, tk: str, anchor: tuple[str, int]
) -> list[TaskRecord]:
    active_sql = _ACTIVE_STATUS_SQL
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE thread_key = ? AND {_VISIBLE_KIND_SQL} "
        f"AND {active_sql} "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?)) "
        "ORDER BY created_at ASC, rowid ASC",
        (
            tk,
            *_VISIBLE_KIND_VALUES,
            *_ACTIVE_STATUS_VALUES,
            anchor[0],
            anchor[0],
            anchor[1],
        ),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


@dataclass(frozen=True)
class TurnPage:
    """One window of visible turns plus a chronological pagination cursor.

    ``next_before_turn`` is anchored on the regular chronological window
    (never on older active turns prepended for display), so paging backwards
    from a thread with pinned active turns cannot skip completed turns in
    between.
    """

    kept: list[TaskRecord]
    total: int
    has_more: bool
    next_before_turn: str = ""


def _select_before_cursor(
    conn: Any, tk: str, before_turn: str, turn_limit: int, total: int
) -> TurnPage:
    anchor = _task_anchor(conn, tk, before_turn)
    if anchor is None:
        return TurnPage([], total, False, "")
    kept = _fetch_visible_before(conn, tk, anchor, turn_limit)
    if not kept:
        return TurnPage([], total, False, "")
    oldest = _task_anchor(conn, tk, kept[0].task_id)
    has_more = (
        _has_visible_before(conn, tk, oldest) if oldest is not None else False
    )
    return TurnPage(kept, total, has_more, kept[0].task_id if has_more else "")


def paginate_turn_window_sql(
    conn: Any,
    tk: str,
    *,
    turn_limit: int = HISTORY_TURN_WINDOW,
    before_turn: str = "",
) -> TurnPage:
    """Window visible turns in SQL on the caller's snapshot connection.

    Cursor pagination is anchored on (created_at, rowid) of ``before_turn``;
    older active turns are prepended for display only and never used as the
    pagination cursor.
    """
    total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM tasks WHERE thread_key = ? "
            f"AND {_VISIBLE_KIND_SQL}",
            (tk, *_VISIBLE_KIND_VALUES),
        ).fetchone()[0]
    )
    if turn_limit <= 0:
        kept, tot, has_more = select_turn_window(
            _read_visible_tasks(conn, tk),
            turn_limit=turn_limit,
            before_turn=before_turn,
        )
        return TurnPage(kept, tot, has_more, "")
    if before_turn:
        return _select_before_cursor(conn, tk, before_turn, turn_limit, total)
    tail = _fetch_latest_visible(conn, tk, turn_limit)
    if len(tail) >= total or not tail:
        return TurnPage(tail, total, False, "")
    oldest = _task_anchor(conn, tk, tail[0].task_id)
    active_older = (
        _fetch_active_before(conn, tk, oldest) if oldest is not None else []
    )
    return TurnPage([*active_older, *tail], total, True, tail[0].task_id)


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
    entries: list[tuple[OutputEvent, list[str]]],
) -> OutputEvent:
    last_ev = entries[-1][0]
    parts = ["".join(chunks).rstrip("\n") for _ev, chunks in entries]
    body = "\n\n".join(p for p in parts if p)
    return replace(
        last_ev,
        payload={"step": int(last_ev.payload.get("step") or 0), "delta": body},
    )


def _merged_deltas(
    deltas: dict[tuple[str, int], tuple[OutputEvent, list[str]]],
) -> list[OutputEvent]:
    by_task: dict[str, list[tuple[OutputEvent, list[str]]]] = {}
    for (tid, _step), entry in deltas.items():
        by_task.setdefault(tid, []).append(entry)
    merged = [_merged_task_deltas(entries) for entries in by_task.values()]
    return [ev for ev in merged if ev.payload["delta"]]


class _EventCompactor:
    def __init__(self) -> None:
        self.kept: list[OutputEvent] = []
        self.tool_steps: dict[tuple[str, int, int], OutputEvent] = {}
        self.state_steps: dict[tuple[str, int], OutputEvent] = {}
        self.deltas: dict[tuple[str, int], tuple[OutputEvent, list[str]]] = {}

    def add_step(self, ev: OutputEvent) -> None:
        p = ev.payload
        snum = int(p.get("step") or 0)
        if p.get("channel") == "tool_call" and not p.get("tools"):
            idx = int(p.get("index") or 0)
            self.tool_steps[(ev.task_id, snum, idx)] = ev
        else:
            key = (ev.task_id, snum)
            prev = self.state_steps.get(key)
            if (
                prev is not None
                and prev.payload.get("tools")
                and not p.get("tools")
            ):
                ev = replace(ev, payload={**p, "tools": prev.payload["tools"]})
            self.state_steps[key] = ev

    def add_delta(self, ev: OutputEvent) -> None:
        snum = int(ev.payload.get("step") or 0)
        key = (ev.task_id, snum)
        _prev, chunks = self.deltas.get(key, (ev, []))
        chunks.append(str(ev.payload.get("delta") or ""))
        self.deltas[key] = (ev, chunks)

    def add(self, ev: OutputEvent) -> None:
        if ev.kind == "step":
            self.add_step(ev)
        elif ev.kind == "text_delta":
            self.add_delta(ev)
        else:
            self.kept.append(ev)

    def finish(self) -> list[OutputEvent]:
        out = list(self.kept)
        for (tid, snum, _idx), ev in self.tool_steps.items():
            state_ev = self.state_steps.get((tid, snum))
            if state_ev is None or ev.seq > state_ev.seq:
                out.append(ev)
        out.extend(_merged_deltas(self.deltas))
        out.extend(self.state_steps.values())
        out.sort(key=lambda e: e.seq)
        return out


def compact_history_events(
    events: Sequence[OutputEvent],
    *,
    kept_task_ids: frozenset[str] | None = None,
) -> list[OutputEvent]:
    """Coalesce redundant replay events while preserving rendered output."""
    final_body_tasks = _final_body_task_ids(events)
    compactor = _EventCompactor()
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
        compacted = compact_history_events(evs, kept_task_ids=frozenset({tid}))
        HISTORY_CACHE.put(tid, by_id[tid].updated_at, compacted)
        cached.extend(_event_wire_dict(e) for e in compacted)
    live_wire = [_event_wire_dict(e) for e in compact_history_events(live)]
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
        if (
            ev.kind in ("final", "agent_report")
            and str(ev.payload.get("text") or "").strip()
        ):
            self._has_final_body = True
        if ev.kind in ("task_started", "title_updated"):
            return
        self._compactor.add(ev)

    def finish(self) -> list[OutputEvent]:
        if self._has_final_body:
            self._compactor.deltas.clear()
        return self._compactor.finish()
