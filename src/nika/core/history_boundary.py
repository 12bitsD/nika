"""Shared read-only history boundary helpers for fork and rewind operations.

Locates clean, paired tool-intent turn boundaries in session event logs and
selects the kept task/output prefix up to an anchor turn, without depending on
the fork write pipeline.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from nextloop import (
    EVENT_SCHEMA_VERSION,
    Event,
    EventType,
    InvariantViolation,
    SurfaceOp,
)
from nextloop.events.codec import is_surface_event
from nextloop.events.pending import pending_inputs
from nextloop.events.project import _require_paired_tool_intents

from nika.contracts import TASK_TERMINAL_STATUSES, TaskKind, TaskStatus

_VISIBLE_KINDS = frozenset(
    {TaskKind.INGRESS, TaskKind.DISPATCH, TaskKind.CONSULT}
)


DbTarget = str | Path | sqlite3.Connection


class ForkError(Exception):
    """Base error for session fork operations."""


class ForkNotFoundError(ForkError):
    """Source thread or anchor task does not exist (HTTP 404)."""


class ForkBusyError(ForkError):
    """Source thread or anchor task is active or changed mid-fork (HTTP 409)."""


class ForkBoundaryError(ForkError):
    """No clean, paired turn boundary exists at the anchor (HTTP 422)."""


class ForkValidationError(ForkError):
    """Invalid fork request parameters (HTTP 400)."""


@contextmanager
def connect_db(target: DbTarget, *, readonly: bool) -> Iterator[sqlite3.Connection]:
    if isinstance(target, sqlite3.Connection):
        target.row_factory = sqlite3.Row
        yield target
        return
    raw = str(target)
    if raw == ":memory:" or raw.startswith("file:"):
        conn = sqlite3.connect(
            raw,
            uri=raw.startswith("file:"),
            isolation_level=None,
        )
    elif readonly:
        uri = f"{Path(raw).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(raw, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
        yield conn
    finally:
        conn.close()


def row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        session_id=str(row["session_id"]),
        seq=int(row["seq"]),
        turn=int(row["turn"]),
        step=int(row["step"]),
        attempt=int(row["attempt"]),
        writer_epoch=int(row["writer_epoch"]),
        event_id=str(row["event_id"]),
        event_type=EventType(str(row["event_type"])),
        surface_op=SurfaceOp(str(row["surface_op"])),
        payload=json.loads(str(row["payload_json"])),
        occurred_at=str(row["occurred_at"]),
        schema_version=str(row["schema_version"] or EVENT_SCHEMA_VERSION),
    )


def _is_clean_prefix(events: Sequence[Event]) -> bool:
    epoch_seq = max(
        (e.seq for e in events if e.surface_op == SurfaceOp.EPOCH),
        default=0,
    )
    surface = [
        e
        for e in events
        if e.seq >= epoch_seq and is_surface_event(e.event_type, e.surface_op)
    ]
    try:
        _require_paired_tool_intents(surface)
        return pending_inputs(events) == ()
    except (InvariantViolation, KeyError, TypeError, ValueError):
        return False


def _task_input_ids(task: sqlite3.Row) -> tuple[str, ...]:
    """Candidate INPUT_ACCEPTED input_ids; consult uses task_id first."""
    keys = (
        ("task_id", "origin_call_id", "origin_event_id")
        if str(task["kind"]) == TaskKind.CONSULT.value
        else ("origin_call_id", "origin_event_id", "task_id")
    )
    ids: list[str] = []
    for key in keys:
        val = str(task[key] or "").strip()
        if val and val not in ids:
            ids.append(val)
    return tuple(ids)


def _accepted_turn(
    task: sqlite3.Row, accepted: Mapping[str, int]
) -> int | None:
    for iid in _task_input_ids(task):
        if iid in accepted:
            return accepted[iid]
    return None


def select_session_prefix(
    rows: Sequence[sqlite3.Row],
    session_tasks: Sequence[sqlite3.Row],
    *,
    is_anchor_session: bool,
    max_occurred_at: str | None = None,
) -> tuple[list[sqlite3.Row], tuple[str, int, str] | None]:
    if not rows:
        if is_anchor_session:
            raise ForkBoundaryError("anchor_turn_missing")
        return [], None
    accepted: dict[str, int] = {}
    max_turn = 0
    for row in rows:
        max_turn = max(max_turn, int(row["turn"]))
        if row["event_type"] == EventType.INPUT_ACCEPTED.value:
            payload = json.loads(str(row["payload_json"]))
            iid = str(payload.get("input_id") or "")
            if iid:
                accepted.setdefault(iid, int(row["turn"]))
    matched_turns = [
        turn
        for t in session_tasks
        if (turn := _accepted_turn(t, accepted)) is not None
    ]
    if not matched_turns:
        # Causal fallback: align kept tasks on this session to sequential
        # turns. Only the anchor session may reject the fork boundary.
        if not session_tasks:
            if is_anchor_session:
                raise ForkBoundaryError("session_turn_unmatched")
            return [], None
        matched_turns = [min(len(session_tasks), max_turn)]
    target_turn = max(matched_turns)
    turn_ends = sorted(
        (
            int(row["seq"])
            for row in rows
            if row["event_type"] == EventType.TURN_END.value
            and int(row["turn"]) <= target_turn
            and (
                max_occurred_at is None
                or str(row["occurred_at"]) <= max_occurred_at
            )
        ),
        reverse=True,
    )
    for cutoff in turn_ends:
        prefix = [row for row in rows if int(row["seq"]) <= cutoff]
        if _is_clean_prefix([row_to_event(row) for row in prefix]):
            fence = (
                str(prefix[-1]["session_id"]),
                cutoff,
                str(prefix[-1]["event_id"]),
            )
            return prefix, fence
    if is_anchor_session:
        raise ForkBoundaryError("no_clean_fork_boundary")
    return [], None


def is_top_level_turn(task: sqlite3.Row) -> bool:
    return (
        str(task["kind"]) == TaskKind.INGRESS.value
        and task["parent_task_id"] is None
    )


def _task_max_seq(
    conn: sqlite3.Connection, thread_key: str, task_id: str
) -> int | None:
    row = conn.execute(
        "SELECT MAX(seq) FROM output_events WHERE thread_key = ? AND task_id = ?",
        (thread_key, task_id),
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else None


def _within_watermark(
    seq: int | None, q_anchor: int | None, updated_at: str, anchor_ts: str
) -> bool:
    if seq is not None and q_anchor is not None:
        return seq <= q_anchor
    return updated_at <= anchor_ts


def select_kept_tasks(
    conn: sqlite3.Connection,
    thread_key: str,
    tasks: Sequence[sqlite3.Row],
    anchor: sqlite3.Row,
    *,
    explicit_anchor: bool,
    exclude_anchor: bool = False,
) -> tuple[list[sqlite3.Row], int | None]:
    """Tip clones all terminal tasks; explicit anchors cut at the anchor watermark."""
    anchor_rowid = int(anchor["rowid"])
    anchor_ts = str(anchor["updated_at"])
    q_anchor = (
        _task_max_seq(conn, thread_key, str(anchor["task_id"]))
        if explicit_anchor
        else None
    )
    if exclude_anchor:
        prior_top = [
            t
            for t in tasks
            if is_top_level_turn(t)
            and int(t["rowid"]) < anchor_rowid
            and TaskStatus(str(t["status"])) in TASK_TERMINAL_STATUSES
        ]
        if not prior_top:
            return [], None
        # Handoff / async children settle after tip.updated_at but before T_k
        # was created; admit terminal descendants completed pre-anchor.
        anchor_ts = str(anchor["created_at"])
        q_anchor = None
    kept: list[sqlite3.Row] = []
    kept_ids: set[str] = set()
    for task in tasks:
        if TaskStatus(str(task["status"])) not in TASK_TERMINAL_STATUSES:
            continue
        tid = str(task["task_id"])
        pid = task["parent_task_id"]
        if pid is None:
            in_scope = (
                int(task["rowid"]) < anchor_rowid
                if exclude_anchor
                else int(task["rowid"]) <= anchor_rowid
            )
            if is_top_level_turn(task) and in_scope:
                kept.append(task)
                kept_ids.add(tid)
        elif str(pid) in kept_ids:
            if exclude_anchor and int(task["rowid"]) >= anchor_rowid:
                continue
            if (explicit_anchor or exclude_anchor) and not _within_watermark(
                _task_max_seq(conn, thread_key, tid),
                q_anchor,
                str(task["updated_at"]),
                anchor_ts,
            ):
                continue
            kept.append(task)
            kept_ids.add(tid)
    return kept, q_anchor


def max_output_seq(
    conn: sqlite3.Connection, thread_key: str, kept: Sequence[sqlite3.Row]
) -> int:
    return max(
        (
            seq
            for t in kept
            if (seq := _task_max_seq(conn, thread_key, str(t["task_id"])))
            is not None
        ),
        default=0,
    )
