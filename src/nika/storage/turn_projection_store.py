"""SQLite window reads and batch backfill over materialized turn projections."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nika.contracts import TASK_TERMINAL_STATUSES, OutputEvent
from nika.core.event_wire import _event_wire_dict
from nika.core.history_compaction import (
    compact_history_events,
    is_transient_replay_event,
)
from nika.storage.turn_projection import (
    BuiltProjection,
    build_task_projection,
    read_task_projection_sync,
    task_turn_ordinal_sync,
    turn_wire_dict,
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
    thread_epoch: str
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


def read_task_rev_sync(conn: sqlite3.Connection, thread_key: str) -> int:
    """Return the persistent per-thread tasks revision watermark."""
    row = conn.execute(
        "SELECT rev FROM thread_task_watermarks WHERE thread_key = ?",
        (thread_key,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _task_max_seqs(
    conn: sqlite3.Connection, thread_key: str, task_ids: Sequence[str]
) -> dict[str, int]:
    if not task_ids:
        return {}
    out: dict[str, int] = {}
    # Correlated scalar MAX() lets SQLite jump straight to the rightmost index
    # leaf per task (O(log N)) instead of scanning every index entry in a JOIN.
    for start in range(0, len(task_ids), 400):
        chunk = task_ids[start : start + 400]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT t.task_id, (SELECT MAX(e.seq) FROM output_events e "
            "WHERE e.thread_key = t.thread_key AND e.task_id = t.task_id) AS max_seq "
            f"FROM tasks t WHERE t.thread_key = ? AND t.task_id IN ({marks})",
            (thread_key, *chunk),
        ).fetchall()
        for r in rows:
            out[str(r["task_id"])] = int(r["max_seq"] or 0)
    return out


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


_THREAD_VISIBLE_TARGET = 64
_THREAD_VISIBLE_BATCH = 256


def _read_thread_visible_events(
    conn: sqlite3.Connection, thread_key: str
) -> list[dict[str, Any]]:
    """Scan thread-level events backwards in bounded pages until 64 visible frames."""
    kept: list[OutputEvent] = []
    cursor: int | None = None
    while len(kept) < _THREAD_VISIBLE_TARGET:
        if cursor is None:
            rows = conn.execute(
                "SELECT * FROM output_events "
                "WHERE thread_key = ? AND task_id = '' "
                "ORDER BY seq DESC LIMIT ?",
                (thread_key, _THREAD_VISIBLE_BATCH),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM output_events "
                "WHERE thread_key = ? AND task_id = '' AND seq < ? "
                "ORDER BY seq DESC LIMIT ?",
                (thread_key, cursor, _THREAD_VISIBLE_BATCH),
            ).fetchall()
        if not rows:
            break
        cursor = int(rows[-1]["seq"])
        for r in rows:
            ev = _row_to_output(r)
            if not is_transient_replay_event(ev):
                kept.append(ev)
        if len(rows) < _THREAD_VISIBLE_BATCH:
            break
    if not kept:
        return []
    kept.reverse()
    return [_event_wire_dict(e) for e in compact_history_events(kept)]


def _thread_epoch_sync(conn: sqlite3.Connection, thread_key: str) -> str:
    row = conn.execute(
        "SELECT epoch FROM threads WHERE thread_key = ?", (thread_key,)
    ).fetchone()
    return str(row["epoch"] or "") if row is not None else ""


def _thread_purged_sync(conn: sqlite3.Connection, thread_key: str) -> bool:
    row = conn.execute(
        "SELECT purged_at FROM threads WHERE thread_key = ?", (thread_key,)
    ).fetchone()
    return bool(row is not None and row["purged_at"])


def _pending_for(
    task: TaskRecord, built: BuiltProjection, thread_epoch: str
) -> PendingProjection:
    return PendingProjection(
        thread_key=task.thread_key,
        thread_epoch=thread_epoch,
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
    thread_epoch: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    terminal = task.status in TASK_TERMINAL_STATUSES
    if proj_row is not None:
        proj_terminal = bool(proj_row["is_terminal"])
        proj_last_seq = int(proj_row["last_seq"])
        fresh_stamp = str(proj_row["task_updated_at"]) == task.updated_at
        if fresh_stamp and proj_last_seq == max_seq and (
            (terminal and proj_terminal) or (not terminal and not proj_terminal)
        ):
            turn = json.loads(str(proj_row["turn_json"]))
            events = json.loads(str(proj_row["events_json"]))
            return turn, events
        # Active turn with an existing checkpoint: read only the suffix when
        # the backlog since the checkpoint is modest.
        delta_count = 0
        if not terminal and not proj_terminal and proj_last_seq > 0 and max_seq > proj_last_seq:
            cnt_row = conn.execute(
                "SELECT COUNT(*) FROM output_events "
                "WHERE thread_key = ? AND task_id = ? AND seq > ?",
                (thread_key, task.task_id, proj_last_seq),
            ).fetchone()
            delta_count = int(cnt_row[0]) if cnt_row is not None else 0
        if (
            not terminal
            and not proj_terminal
            and proj_last_seq > 0
            and max_seq > proj_last_seq
            and delta_count <= ACTIVE_CHECKPOINT_MIN_DELTA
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
        pending.append(_pending_for(task, built, thread_epoch))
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
    if _thread_purged_sync(conn, thread_key):
        # Purged threads expose task metadata only; never resurrect event bodies.
        meta_rows = conn.execute(
            "SELECT * FROM tasks WHERE thread_key = ? "
            "ORDER BY created_at ASC, rowid ASC LIMIT ? OFFSET ?",
            (thread_key, window_size, lo),
        ).fetchall()
        meta_turns = [
            turn_wire_dict(_row_to_task(r), first_seq=None, last_seq=None)
            for r in meta_rows
        ]
        return ProjectedWindow(
            turns=meta_turns,
            events=[],
            total_turns=total_turns,
            has_more=lo > 0,
            window_start_ordinal=lo,
            next_before_ordinal=lo if lo > 0 else None,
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
            "SELECT t.task_id, t.updated_at, t.status, "
            "(SELECT MAX(e.seq) FROM output_events e "
            "WHERE e.thread_key = t.thread_key AND e.task_id = t.task_id) AS max_seq "
            f"FROM tasks t WHERE t.thread_key = ? AND t.task_id IN ({marks})",
            (thread_key, *ids),
        ).fetchall()
        live_by_id = {str(r["task_id"]): r for r in live_rows}
        all_valid = len(live_by_id) == window_size and all(
            str(live_by_id[tid]["updated_at"]) == str(r["task_updated_at"])
            and str(live_by_id[tid]["status"])
            in ("done", "failed", "interrupted", "blocked")
            and int(r["last_seq"]) == int(live_by_id[tid]["max_seq"] or 0)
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
    thread_epoch = _thread_epoch_sync(conn, thread_key)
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
            thread_epoch,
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
    """Write read-through projections; skip if the task or thread epoch moved on."""
    written = 0
    for item in items:
        cur = conn.execute(
            "SELECT t.updated_at, t.status, "
            "(SELECT epoch FROM threads WHERE thread_key = t.thread_key "
            "AND purged_at IS NULL) AS epoch "
            "FROM tasks t WHERE t.task_id = ?",
            (item.task_id,),
        ).fetchone()
        if (
            cur is None
            or str(cur["updated_at"]) != item.task_updated_at
            or str(cur["epoch"] or "") != item.thread_epoch
        ):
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
    deleted_task_ids: list[str]
    over_budget: bool = False


def read_older_open_tasks_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    before_ordinal: int,
    existing_ids: set[str],
    pending: list[PendingProjection],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Include active turns older than the tail window so live work stays visible."""
    if before_ordinal <= 0 or _thread_purged_sync(conn, thread_key):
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
    thread_epoch = _thread_epoch_sync(conn, thread_key)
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
            conn,
            thread_key,
            task,
            proj_row,
            int(max_row[0] or 0) if max_row else 0,
            pending,
            thread_epoch,
        )
        turns.append(turn)
        events.extend(task_evs)
    return turns, events


SYNC_MAX_RAW_EVENTS = 2000
SYNC_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
SYNC_MAX_TASK_REVISIONS = 500


def _active_turn_context_sync(
    conn: sqlite3.Connection, thread_key: str, task_id: str
) -> tuple[int | None, int | None, str, Mapping[str, Any] | None]:
    """Fetch true (first_seq, last_seq), started_at, and task_started payload."""
    min_row = conn.execute(
        "SELECT MIN(seq) FROM output_events WHERE thread_key = ? AND task_id = ?",
        (thread_key, task_id),
    ).fetchone()
    max_row = conn.execute(
        "SELECT MAX(seq) FROM output_events WHERE thread_key = ? AND task_id = ?",
        (thread_key, task_id),
    ).fetchone()
    first_seq = int(min_row[0]) if min_row and min_row[0] is not None else None
    last_seq = int(max_row[0]) if max_row and max_row[0] is not None else None
    started_row = conn.execute(
        "SELECT payload_json FROM output_events "
        "WHERE thread_key = ? AND task_id = ? AND kind = 'task_started' "
        "ORDER BY seq ASC LIMIT 1",
        (thread_key, task_id),
    ).fetchone()
    started = (
        json.loads(str(started_row["payload_json"]))
        if started_row is not None
        else None
    )
    run_row = conn.execute(
        "SELECT payload_json, created_at FROM output_events "
        "WHERE thread_key = ? AND task_id = ? AND kind = 'state_sync' "
        "AND json_extract(payload_json, '$.state') = 'running' "
        "ORDER BY seq ASC LIMIT 1",
        (thread_key, task_id),
    ).fetchone()
    started_at = ""
    if run_row is not None:
        rp = json.loads(str(run_row["payload_json"]))
        started_at = str(rp.get("started_at") or run_row["created_at"] or "")
    return first_seq, last_seq, started_at, started


def read_incremental_sync(
    conn: sqlite3.Connection,
    thread_key: str,
    *,
    since_seq: int,
    since_task_rev: int = 0,
) -> IncrementalSync:
    """Read bounded compacted events in (since_seq, latest] + task_rev changes."""
    empty = IncrementalSync(
        events=[], turns=[], replace_events={}, pending=[], deleted_task_ids=[]
    )
    over = IncrementalSync(
        events=[], turns=[], replace_events={}, pending=[],
        deleted_task_ids=[], over_budget=True,
    )
    if since_seq <= 0 or _thread_purged_sync(conn, thread_key):
        return over
    event_rows = conn.execute(
        "SELECT * FROM output_events "
        "WHERE thread_key = ? AND seq > ? AND ("
        "kind != 'state_sync' OR COALESCE(json_extract(payload_json, '$.state'), '') "
        "NOT IN ('queue_updated', 'running')) "
        "ORDER BY seq ASC LIMIT ?",
        (thread_key, since_seq, SYNC_MAX_RAW_EVENTS + 1),
    ).fetchall()
    if len(event_rows) > SYNC_MAX_RAW_EVENTS:
        return over
    total_bytes = 0
    for r in event_rows:
        total_bytes += len(str(r["payload_json"] or "").encode("utf-8"))
        if total_bytes > SYNC_MAX_PAYLOAD_BYTES:
            return over
    raw_evs = [_row_to_output(r) for r in event_rows]
    rev_tids = [
        str(r["task_id"])
        for r in conn.execute(
            "SELECT task_id FROM tasks WHERE thread_key = ? AND rev > ? "
            "ORDER BY rev ASC LIMIT ?",
            (thread_key, since_task_rev, SYNC_MAX_TASK_REVISIONS + 1),
        ).fetchall()
    ]
    deleted_ids = [
        str(r["task_id"])
        for r in conn.execute(
            "SELECT task_id FROM task_delete_log WHERE thread_key = ? AND rev > ? "
            "ORDER BY rev ASC LIMIT ?",
            (thread_key, since_task_rev, SYNC_MAX_TASK_REVISIONS + 1),
        ).fetchall()
    ]
    if len(rev_tids) + len(deleted_ids) > SYNC_MAX_TASK_REVISIONS:
        return over
    delta_tids = list(
        dict.fromkeys([*rev_tids, *(e.task_id for e in raw_evs if e.task_id)])
    )
    turns_by_id: dict[str, dict[str, Any]] = {}
    replace_events: dict[str, list[dict[str, Any]]] = {}
    settled_ids: set[str] = set()
    pending: list[PendingProjection] = []

    if delta_tids:
        max_seqs = _task_max_seqs(conn, thread_key, delta_tids)
        thread_epoch = _thread_epoch_sync(conn, thread_key)
        task_rows: list[sqlite3.Row] = []
        for start in range(0, len(delta_tids), 400):
            chunk = delta_tids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            task_rows.extend(
                conn.execute(
                    "SELECT t.*, p.is_terminal AS proj_term, p.task_updated_at AS proj_stamp, "
                    "p.last_seq AS proj_seq, p.turn_json AS proj_turn, "
                    "p.events_json AS proj_events "
                    "FROM tasks t LEFT JOIN turn_projections p ON p.task_id = t.task_id "
                    f"WHERE t.thread_key = ? AND t.task_id IN ({marks}) "
                    "ORDER BY t.created_at ASC, t.rowid ASC",
                    (thread_key, *chunk),
                ).fetchall()
            )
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
                max_seq = max_seqs.get(task.task_id, 0)
                needs_replace = (
                    max_seq > since_seq
                    or proj_row is None
                    or not bool(proj_row["is_terminal"])
                )
                turn, full_evs = _load_or_build_task(
                    conn, thread_key, task, proj_row,
                    max_seq, pending, thread_epoch,
                )
                turns_by_id[task.task_id] = turn
                if needs_replace:
                    replace_events[task.task_id] = full_evs
                    settled_ids.add(task.task_id)
            else:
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
                turn, _ = _load_or_build_task(
                    conn, thread_key, task, proj_row,
                    max_seqs.get(task.task_id, 0), pending, thread_epoch,
                )
                f_seq, l_seq, started_at, started = _active_turn_context_sync(
                    conn, thread_key, task.task_id
                )
                if f_seq is not None:
                    turn["first_seq"] = f_seq
                if l_seq is not None:
                    turn["last_seq"] = l_seq
                if started_at and not turn.get("started_at"):
                    turn["started_at"] = started_at
                if turn.get("first_seq") is None:
                    parent_spec = ""
                    if task.parent_task_id:
                        pr = conn.execute(
                            "SELECT specialist FROM tasks WHERE task_id = ?",
                            (task.parent_task_id,),
                        ).fetchone()
                        if pr is not None:
                            parent_spec = str(pr["specialist"] or "")
                    turn = turn_wire_dict(
                        task,
                        started=started,
                        parent_specialist=parent_spec,
                        started_at=started_at,
                        first_seq=f_seq,
                        last_seq=l_seq,
                    )
                turns_by_id[task.task_id] = turn

    live_evs = [e for e in raw_evs if e.task_id not in settled_ids]
    events = [_event_wire_dict(e) for e in compact_history_events(live_evs)]
    turns = [turns_by_id[tid] for tid in delta_tids if tid in turns_by_id]
    if not events and not turns and not deleted_ids:
        return empty
    return IncrementalSync(
        events=events,
        turns=turns,
        replace_events=replace_events,
        pending=pending,
        deleted_task_ids=deleted_ids,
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
    from nika.storage.turn_projection import materialize_task_sync

    if _thread_purged_sync(conn, thread_key):
        return 0, 0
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
