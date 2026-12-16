"""SQLite window reads and batch backfill over materialized turn projections."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from nika.contracts import TASK_TERMINAL_STATUSES
from nika.runtime.events import _event_wire_dict
from nika.runtime.history_view import compact_history_events
from nika.runtime.turn_projection import (
    BuiltProjection,
    build_task_projection,
    read_task_projection_sync,
    task_turn_ordinal_sync,
    upsert_turn_projection_sync,
    wire_to_output_event,
)

from .ledger_records import TaskRecord, _row_to_output, _row_to_task

# Active-turn checkpoints are refreshed once at least this many new events
# have arrived for the task since the stored checkpoint.
ACTIVE_CHECKPOINT_MIN_DELTA = 2000
_ACTIVE_CHECKPOINT_MIN_EVENTS = 400

_VISIBLE_THREAD_EVENTS_WHERE = (
    "thread_key = ? AND task_id = '' AND ("
    "kind != 'state_sync' OR COALESCE(json_extract(payload_json, '$.state'), '') "
    "NOT IN ('queue_updated', 'running'))"
)


@dataclass(frozen=True)
class PendingProjection:
    """Computed projection awaiting asynchronous read-through persistence."""

    thread_key: str
    task_id: str
    task_updated_at: str
    is_terminal: bool
    built: BuiltProjection


@dataclass(frozen=True)
class ProjectedWindow:
    """Materialized tail/page window plus any read-through writes."""

    turns: list[dict[str, Any]]
    events: list[dict[str, Any]]
    total_turns: int
    has_more: bool
    window_start_ordinal: int
    next_before_ordinal: int | None
    pending: list[PendingProjection]


def _task_max_seqs(
    conn: sqlite3.Connection, thread_key: str, task_ids: Sequence[str]
) -> dict[str, int]:
    if not task_ids:
        return {}
    marks = ",".join("?" for _ in task_ids)
    rows = conn.execute(
        "SELECT task_id, MAX(seq) AS max_seq FROM output_events "
        f"WHERE thread_key = ? AND task_id IN ({marks}) GROUP BY task_id",
        (thread_key, *task_ids),
    ).fetchall()
    return {str(r["task_id"]): int(r["max_seq"] or 0) for r in rows}


def _resolve_before_ordinal(
    conn: sqlite3.Connection,
    thread_key: str,
    *,
    before_ordinal: int | None,
    before_turn: str,
    total_turns: int,
) -> int:
    if before_ordinal is not None:
        return max(0, min(total_turns, before_ordinal))
    if before_turn:
        return task_turn_ordinal_sync(conn, thread_key, before_turn)
    return total_turns


def _read_thread_visible_events(
    conn: sqlite3.Connection, thread_key: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM output_events "
        f"WHERE {_VISIBLE_THREAD_EVENTS_WHERE} ORDER BY seq ASC",
        (thread_key,),
    ).fetchall()
    if not rows:
        return []
    evs = [_row_to_output(r) for r in rows]
    return [_event_wire_dict(e) for e in compact_history_events(evs)]


def _pending_for(task: TaskRecord, built: BuiltProjection) -> PendingProjection:
    return PendingProjection(
        thread_key=task.thread_key,
        task_id=task.task_id,
        task_updated_at=task.updated_at,
        is_terminal=task.status in TASK_TERMINAL_STATUSES,
        built=built,
    )


def _load_or_build_task(
    conn: sqlite3.Connection,
    thread_key: str,
    task: TaskRecord,
    proj_row: Any,
    max_seq: int,
    pending: list[PendingProjection],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    terminal = task.status in TASK_TERMINAL_STATUSES
    if proj_row is not None:
        proj_terminal = bool(proj_row["is_terminal"])
        proj_last_seq = int(proj_row["last_seq"])
        fresh_stamp = str(proj_row["task_updated_at"]) == task.updated_at
        if fresh_stamp and proj_last_seq >= max_seq and (
            (terminal and proj_terminal) or (not terminal and not proj_terminal)
        ):
            turn = json.loads(str(proj_row["turn_json"]))
            events = json.loads(str(proj_row["events_json"]))
            return turn, events
        # Active turn with an existing checkpoint: read only the suffix when
        # the backlog since the checkpoint is modest.
        if (
            not terminal
            and not proj_terminal
            and proj_last_seq > 0
            and max_seq - proj_last_seq <= ACTIVE_CHECKPOINT_MIN_DELTA
        ):
            prior_wire: list[dict[str, Any]] = json.loads(
                str(proj_row["events_json"])
            )
            prior_evs = [wire_to_output_event(w) for w in prior_wire]
            delta_evs, parent_spec = read_task_projection_sync(
                conn, task, after_seq=proj_last_seq
            )
            # Recover task_started/started_at context from the checkpoint turn
            # by seeding synthetic context only via turn merge below.
            built = build_task_projection(
                task, delta_evs, parent_specialist=parent_spec, prior_events=prior_evs
            )
            old_turn = json.loads(str(proj_row["turn_json"]))
            for key in ("sender_specialist", "dispatch", "started_at", "first_seq"):
                if old_turn.get(key) not in (None, "") and built.turn.get(key) in (
                    None,
                    "",
                ):
                    built.turn[key] = old_turn[key]
            return built.turn, built.events

    events, parent_spec = read_task_projection_sync(conn, task)
    built = build_task_projection(task, events, parent_specialist=parent_spec)
    if terminal or len(events) >= _ACTIVE_CHECKPOINT_MIN_EVENTS:
        pending.append(_pending_for(task, built))
    return built.turn, built.events


def read_projected_window_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    *,
    turn_limit: int,
    before_ordinal: int | None = None,
    before_turn: str = "",
) -> ProjectedWindow:
    """Read one bounded turn window in O(log N + W + A) when materialized."""
    bounded = max(1, min(int(turn_limit), 200))
    total_row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE thread_key = ?", (thread_key,)
    ).fetchone()
    total_turns = int(total_row[0]) if total_row is not None else 0
    if total_turns == 0:
        thread_evs = (
            _read_thread_visible_events(conn, thread_key)
            if before_ordinal is None and not before_turn
            else []
        )
        return ProjectedWindow(
            turns=[],
            events=thread_evs,
            total_turns=0,
            has_more=False,
            window_start_ordinal=0,
            next_before_ordinal=None,
            pending=[],
        )

    hi = _resolve_before_ordinal(
        conn,
        thread_key,
        before_ordinal=before_ordinal,
        before_turn=before_turn,
        total_turns=total_turns,
    )
    lo = max(0, hi - bounded)
    window_size = hi - lo
    pending: list[PendingProjection] = []
    if window_size <= 0:
        return ProjectedWindow(
            turns=[],
            events=[],
            total_turns=total_turns,
            has_more=False,
            window_start_ordinal=hi,
            next_before_ordinal=hi if hi > 0 else None,
            pending=[],
        )

    proj_rows = conn.execute(
        "SELECT turn_ordinal, task_id, last_seq, task_updated_at, "
        "is_terminal, turn_json, events_json FROM turn_projections "
        "WHERE thread_key = ? AND turn_ordinal >= ? AND turn_ordinal < ? "
        "ORDER BY turn_ordinal ASC",
        (thread_key, lo, hi),
    ).fetchall()
    by_task: dict[str, sqlite3.Row] = {
        str(r["task_id"]): r for r in proj_rows
    }

    # Fast path: every ordinal in [lo, hi) has a terminal projection; validate
    # against live task stamps + MAX(event seq) in O(W log N) before trusting.
    if len(proj_rows) == window_size and all(
        bool(r["is_terminal"]) for r in proj_rows
    ):
        ids = [str(r["task_id"]) for r in proj_rows]
        marks = ",".join("?" for _ in ids)
        live_rows = conn.execute(
            "SELECT t.task_id, t.updated_at, t.status, MAX(e.seq) AS max_seq "
            "FROM tasks t LEFT JOIN output_events e "
            "ON e.thread_key = t.thread_key AND e.task_id = t.task_id "
            f"WHERE t.thread_key = ? AND t.task_id IN ({marks}) "
            "GROUP BY t.task_id",
            (thread_key, *ids),
        ).fetchall()
        live_by_id = {str(r["task_id"]): r for r in live_rows}
        all_valid = len(live_by_id) == window_size and all(
            str(live_by_id[tid]["updated_at"]) == str(r["task_updated_at"])
            and str(live_by_id[tid]["status"])
            in ("done", "failed", "interrupted", "blocked")
            and int(r["last_seq"]) >= int(live_by_id[tid]["max_seq"] or 0)
            for r in proj_rows
            for tid in (str(r["task_id"]),)
        )
        if all_valid:
            turns = [json.loads(str(r["turn_json"])) for r in proj_rows]
            events: list[dict[str, Any]] = []
            for r in proj_rows:
                events.extend(json.loads(str(r["events_json"])))
            if before_ordinal is None and not before_turn:
                events.extend(_read_thread_visible_events(conn, thread_key))
            events.sort(key=lambda e: int(e["seq"]))
            return ProjectedWindow(
                turns=turns,
                events=events,
                total_turns=total_turns,
                has_more=lo > 0,
                window_start_ordinal=lo,
                next_before_ordinal=lo if lo > 0 else None,
                pending=[],
            )

    # Targeted fallback: fetch only the W tasks in [lo, hi).
    if hi == total_turns:
        task_rows = conn.execute(
            "SELECT * FROM tasks WHERE thread_key = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (thread_key, window_size),
        ).fetchall()
        task_rows.reverse()
    else:
        task_rows = conn.execute(
            "SELECT * FROM tasks WHERE thread_key = ? "
            "ORDER BY created_at ASC, rowid ASC LIMIT ? OFFSET ?",
            (thread_key, window_size, lo),
        ).fetchall()
    tasks = [_row_to_task(r) for r in task_rows]
    max_seqs = _task_max_seqs(conn, thread_key, [t.task_id for t in tasks])
    turns = []
    events = []
    for task in tasks:
        turn, task_evs = _load_or_build_task(
            conn,
            thread_key,
            task,
            by_task.get(task.task_id),
            max_seqs.get(task.task_id, 0),
            pending,
        )
        turns.append(turn)
        events.extend(task_evs)
    if before_ordinal is None and not before_turn:
        events.extend(_read_thread_visible_events(conn, thread_key))
    events.sort(key=lambda e: int(e["seq"]))
    return ProjectedWindow(
        turns=turns,
        events=events,
        total_turns=total_turns,
        has_more=lo > 0,
        window_start_ordinal=lo,
        next_before_ordinal=lo if lo > 0 else None,
        pending=pending,
    )


def persist_pending_projections_sync(
    conn: sqlite3.Connection, items: Sequence[PendingProjection]
) -> int:
    """Write read-through projections; skip if the task has moved on."""
    written = 0
    for item in items:
        cur = conn.execute(
            "SELECT updated_at, status FROM tasks WHERE task_id = ?",
            (item.task_id,),
        ).fetchone()
        if cur is None or str(cur["updated_at"]) != item.task_updated_at:
            continue
        terminal_now = str(cur["status"]) in (
            "done",
            "failed",
            "interrupted",
            "blocked",
        )
        ordinal = task_turn_ordinal_sync(conn, item.thread_key, item.task_id)
        upsert_turn_projection_sync(
            conn,
            thread_key=item.thread_key,
            turn_ordinal=ordinal,
            task_updated_at=item.task_updated_at,
            is_terminal=terminal_now and item.is_terminal,
            built=item.built,
        )
        written += 1
    return written


@dataclass(frozen=True)
class IncrementalSync:
    """Delta payload for /history/sync within an unchanged thread epoch."""

    events: list[dict[str, Any]]
    turns: list[dict[str, Any]]
    replace_events: dict[str, list[dict[str, Any]]]
    pending: list[PendingProjection]


def read_older_open_tasks_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    before_ordinal: int,
    existing_ids: set[str],
    pending: list[PendingProjection],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Include active turns older than the tail window so live work stays visible."""
    if before_ordinal <= 0:
        return [], []
    rows = conn.execute(
        "SELECT t.*, p.turn_ordinal AS proj_ord, p.is_terminal AS proj_term, "
        "p.last_seq AS proj_seq, p.task_updated_at AS proj_stamp, "
        "p.turn_json AS proj_turn, p.events_json AS proj_events "
        "FROM tasks t LEFT JOIN turn_projections p ON p.task_id = t.task_id "
        "WHERE t.thread_key = ? AND t.status NOT IN "
        "('done', 'failed', 'interrupted', 'blocked') "
        "ORDER BY t.created_at ASC, t.rowid ASC",
        (thread_key,),
    ).fetchall()
    turns: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for row in rows:
        if str(row["task_id"]) in existing_ids:
            continue
        task = _row_to_task(row)
        ord_val = (
            int(row["proj_ord"])
            if row["proj_ord"] is not None
            else task_turn_ordinal_sync(conn, thread_key, task.task_id)
        )
        if ord_val >= before_ordinal:
            continue
        proj_row: dict[str, Any] | None = (
            {
                "is_terminal": row["proj_term"],
                "last_seq": row["proj_seq"],
                "task_updated_at": row["proj_stamp"],
                "turn_json": row["proj_turn"],
                "events_json": row["proj_events"],
            }
            if row["proj_turn"] is not None
            else None
        )
        max_row = conn.execute(
            "SELECT MAX(seq) FROM output_events WHERE thread_key = ? AND task_id = ?",
            (thread_key, task.task_id),
        ).fetchone()
        turn, task_evs = _load_or_build_task(
            conn, thread_key, task, proj_row, int(max_row[0] or 0) if max_row else 0, pending
        )
        turns.append(turn)
        events.extend(task_evs)
    return turns, events


def read_incremental_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    *,
    since_seq: int,
) -> IncrementalSync:
    """Read compacted events in (since_seq, latest] + full projections of settled turns.

    Newly settled turns also ship their complete compacted event list in
    ``replace_events`` so clients can ReplaceTurn and drop pre-cursor deltas
    that were superseded by ``final``/``agent_report``.
    """
    rows = conn.execute(
        "SELECT * FROM output_events "
        "WHERE thread_key = ? AND seq > ? AND ("
        "kind != 'state_sync' OR COALESCE(json_extract(payload_json, '$.state'), '') "
        "NOT IN ('queue_updated', 'running')) "
        "ORDER BY seq ASC",
        (thread_key, since_seq),
    ).fetchall()
    raw_evs = [_row_to_output(r) for r in rows]
    delta_tids = list(dict.fromkeys(e.task_id for e in raw_evs if e.task_id))
    turns_by_id: dict[str, dict[str, Any]] = {}
    replace_events: dict[str, list[dict[str, Any]]] = {}
    settled_ids: set[str] = set()
    pending: list[PendingProjection] = []

    if delta_tids:
        marks = ",".join("?" for _ in delta_tids)
        task_rows = conn.execute(
            "SELECT t.*, p.is_terminal AS proj_term, p.task_updated_at AS proj_stamp, "
            "p.last_seq AS proj_seq, p.turn_json AS proj_turn, "
            "p.events_json AS proj_events "
            "FROM tasks t LEFT JOIN turn_projections p ON p.task_id = t.task_id "
            f"WHERE t.thread_key = ? AND t.task_id IN ({marks}) "
            "ORDER BY t.created_at ASC, t.rowid ASC",
            (thread_key, *delta_tids),
        ).fetchall()
        for row in task_rows:
            task = _row_to_task(row)
            if task.status in TASK_TERMINAL_STATUSES:
                proj_row = (
                    {
                        "is_terminal": row["proj_term"],
                        "task_updated_at": row["proj_stamp"],
                        "last_seq": row["proj_seq"],
                        "turn_json": row["proj_turn"],
                        "events_json": row["proj_events"],
                    }
                    if row["proj_turn"] is not None
                    else None
                )
                turn, full_evs = _load_or_build_task(
                    conn, thread_key, task, proj_row, 0, pending
                )
                turns_by_id[task.task_id] = turn
                replace_events[task.task_id] = full_evs
                settled_ids.add(task.task_id)
            else:
                active_raw = [e for e in raw_evs if e.task_id == task.task_id]
                built = build_task_projection(task, active_raw)
                turns_by_id[task.task_id] = built.turn

    live_evs = [e for e in raw_evs if e.task_id not in settled_ids]
    events = [_event_wire_dict(e) for e in compact_history_events(live_evs)]
    for tid in settled_ids:
        events.extend(replace_events[tid])
    events.sort(key=lambda e: int(e["seq"]))
    turns = [turns_by_id[tid] for tid in delta_tids if tid in turns_by_id]
    return IncrementalSync(
        events=events,
        turns=turns,
        replace_events=replace_events,
        pending=pending,
    )


def backfill_thread_projections_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    *,
    only_missing: bool = True,
) -> tuple[int, int]:
    """Materialize terminal turns of one thread in created_at order.

    Returns ``(materialized, skipped)``. Intended to run in short batches so
    the writer lock is never held while reading raw events on a live DB.
    """
    from nika.runtime.turn_projection import materialize_task_sync

    task_rows = conn.execute(
        "SELECT * FROM tasks WHERE thread_key = ? "
        "ORDER BY created_at ASC, rowid ASC",
        (thread_key,),
    ).fetchall()
    tasks = [_row_to_task(r) for r in task_rows]
    terminal_tasks = [
        (idx, t)
        for idx, t in enumerate(tasks)
        if t.status in TASK_TERMINAL_STATUSES
    ]
    existing: dict[str, sqlite3.Row] = {}
    max_seqs: dict[str, int] = {}
    if only_missing and terminal_tasks:
        ids = [t.task_id for _, t in terminal_tasks]
        marks = ",".join("?" for _ in ids)
        existing = {
            str(r["task_id"]): r
            for r in conn.execute(
                "SELECT task_id, last_seq, task_updated_at, is_terminal "
                f"FROM turn_projections WHERE thread_key = ? AND task_id IN ({marks})",
                (thread_key, *ids),
            ).fetchall()
        }
        max_seqs = _task_max_seqs(conn, thread_key, ids)
    materialized = 0
    skipped = 0
    for ordinal, task in terminal_tasks:
        if only_missing:
            row = existing.get(task.task_id)
            if (
                row is not None
                and bool(row["is_terminal"])
                and str(row["task_updated_at"]) == task.updated_at
                and int(row["last_seq"]) >= max_seqs.get(task.task_id, 0)
            ):
                skipped += 1
                continue
        materialize_task_sync(conn, task, turn_ordinal=ordinal)
        materialized += 1
    return materialized, skipped


@dataclass(frozen=True)
class ComputedTerminalProjection:
    """Off-loop computed terminal projection ready for a short write tx."""

    thread_key: str
    task_id: str
    task_updated_at: str
    built: BuiltProjection


def compute_terminal_projections_sync(
    conn: sqlite3.Connection, pairs: Sequence[tuple[str, str]]
) -> list[ComputedTerminalProjection]:
    """Read raw events for newly terminal tasks and build their projections."""
    out: list[ComputedTerminalProjection] = []
    for tk, tid in pairs:
        row = conn.execute(
            "SELECT t.*, p.task_updated_at AS proj_stamp, "
            "p.last_seq AS proj_seq, p.is_terminal AS proj_term, "
            "(SELECT MAX(seq) FROM output_events e "
            "WHERE e.thread_key = t.thread_key AND e.task_id = t.task_id"
            ") AS max_seq "
            "FROM tasks t LEFT JOIN turn_projections p "
            "ON p.task_id = t.task_id WHERE t.task_id = ?",
            (tid,),
        ).fetchone()
        if row is None or tk != str(row["thread_key"]):
            continue
        task = _row_to_task(row)
        if task.status not in TASK_TERMINAL_STATUSES:
            continue
        max_seq = int(row["max_seq"] or 0)
        if (
            row["proj_term"]
            and str(row["proj_stamp"] or "") == task.updated_at
            and int(row["proj_seq"] or 0) >= max_seq
        ):
            continue
        evs, parent_spec = read_task_projection_sync(conn, task)
        built = build_task_projection(task, evs, parent_specialist=parent_spec)
        out.append(
            ComputedTerminalProjection(
                thread_key=tk,
                task_id=tid,
                task_updated_at=task.updated_at,
                built=built,
            )
        )
    return out


def persist_computed_projections_sync(
    conn: sqlite3.Connection, items: Sequence[ComputedTerminalProjection]
) -> None:
    """Persist computed terminal projections, skipping superseded task stamps."""
    for item in items:
        row = conn.execute(
            "SELECT updated_at FROM tasks WHERE task_id = ?", (item.task_id,)
        ).fetchone()
        if row is None or str(row["updated_at"]) != item.task_updated_at:
            continue
        ordinal = task_turn_ordinal_sync(conn, item.thread_key, item.task_id)
        upsert_turn_projection_sync(
            conn,
            thread_key=item.thread_key,
            turn_ordinal=ordinal,
            task_updated_at=item.task_updated_at,
            is_terminal=True,
            built=item.built,
        )
