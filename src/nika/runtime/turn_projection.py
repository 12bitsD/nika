"""Persistent materialized turn projections for Theta(log N + W) history reads.

A projection stores the exact compacted wire events and pre-redacted turn
metadata for one task. Terminal projections are validated against
``(tasks.updated_at, MAX(output_events.seq))`` so late events or task mutations
always trigger a transparent rebuild.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nika.contracts import (
    QUEUE_TOMBSTONE_MARKERS,
    OutputEvent,
    TaskKind,
    TaskStatus,
)
from nika.error_view import redact_display_text
from nika.runtime.dispatch_view import dispatch_preview
from nika.runtime.events import _event_wire_dict
from nika.runtime.history_view import (
    TaskReplayCompactor,
    is_transient_replay_event,
)
from nika.runtime.message_context import sender_kind
from nika.storage.ledger_records import _row_to_output, task_prompt_preview

__all__ = ["is_transient_replay_event", "turn_wire_dict"]


def wire_to_output_event(wire: Mapping[str, Any]) -> OutputEvent:
    """Rebuild an OutputEvent from its wire dict (for checkpoint merging)."""
    payload = wire.get("payload")
    return OutputEvent(
        seq=int(wire["seq"]),
        thread_key=str(wire.get("thread_key") or ""),
        task_id=str(wire.get("task_id") or ""),
        session_id=str(wire.get("session_id") or ""),
        specialist=str(wire.get("specialist") or ""),
        kind=str(wire["kind"]),  # type: ignore[arg-type]
        payload=dict(payload) if isinstance(payload, Mapping) else {},
        created_at=str(wire.get("created_at") or ""),
    )


def _prompt_is_truncated(task: Any, limit: int) -> bool:
    if task.kind == TaskKind.CONSULT:
        return len(task_prompt_preview(task, limit=limit + 2)) > limit + 1
    return len(str(task.prompt).strip()) > limit


def turn_wire_dict(
    task: Any,
    *,
    started: Mapping[str, Any] | None = None,
    parent_specialist: str = "",
    started_at: str = "",
    first_seq: int | None = None,
    last_seq: int | None = None,
) -> dict[str, Any]:
    """Build the wire turn metadata with redaction applied once."""
    limit = 2000 if task.kind == TaskKind.INGRESS else 800
    prompt_truncated = _prompt_is_truncated(task, limit)
    summary = redact_display_text(str(task.summary or "").strip()[:512])[:400]
    sender_spec = parent_specialist
    persisted_dispatch: Mapping[str, Any] | None = None
    if started is not None:
        sender_spec = str(started.get("sender_specialist") or "") or sender_spec
        raw_d = started.get("dispatch")
        if isinstance(raw_d, Mapping):
            persisted_dispatch = raw_d
    out: dict[str, Any] = {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "kind": task.kind.value,
        "sender": sender_kind(task).value,
        "sender_specialist": sender_spec,
        "prompt": redact_display_text(task_prompt_preview(task, limit=limit)),
        "prompt_truncated": prompt_truncated,
        "specialist": str(task.specialist),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "status": task.status.value,
        "parent_task_id": task.parent_task_id or "",
        "origin_event_id": task.origin_event_id or "",
        "origin_call_id": task.origin_call_id or "",
        "report_status": (
            task.report_status.value if task.report_status else ""
        ),
        "summary_preview": summary,
        "first_seq": first_seq,
        "last_seq": last_seq,
    }
    if started_at:
        out["started_at"] = started_at
    if (
        task.status == TaskStatus.FAILED
        and task.summary in QUEUE_TOMBSTONE_MARKERS
    ):
        out["queue_state"] = task.summary
    if task.kind == TaskKind.DISPATCH:
        out["dispatch"] = (
            dict(persisted_dispatch)
            if persisted_dispatch is not None
            else dispatch_preview(
                task.prompt,
                mode="async" if task.async_wait else "sync",
                truncated=prompt_truncated,
            )
        )
    return out


@dataclass(frozen=True)
class BuiltProjection:
    """Computed projection payload ready for persistence or wire merge."""

    task_id: str
    last_seq: int
    turn: dict[str, Any]
    events: list[dict[str, Any]]


def compact_task_events(events: Iterable[OutputEvent]) -> list[OutputEvent]:
    """Stream one task's raw events through the lossless replay compactor."""
    compactor = TaskReplayCompactor()
    for ev in events:
        compactor.add(ev)
    return compactor.finish()


def build_task_projection(
    task: Any,
    events: Sequence[OutputEvent],
    *,
    parent_specialist: str = "",
    prior_events: Sequence[OutputEvent] = (),
) -> BuiltProjection:
    """Compute turn metadata + compacted wire events from (checkpoint + raw) events."""
    started: Mapping[str, Any] | None = None
    started_at = ""
    first_seq: int | None = None
    last_seq = 0
    for ev in events:
        if first_seq is None or ev.seq < first_seq:
            first_seq = ev.seq
        if ev.seq > last_seq:
            last_seq = ev.seq
        if started is None and ev.kind == "task_started":
            started = ev.payload
        if (
            not started_at
            and ev.kind == "state_sync"
            and ev.payload.get("state") == "running"
        ):
            started_at = str(ev.payload.get("started_at") or ev.created_at or "")
    # Re-compacting prior compacted events together with the new suffix is
    # lossless for step state frames and same-step text_delta runs.
    merged_raw = [*prior_events, *events]
    wire_events = [_event_wire_dict(e) for e in compact_task_events(merged_raw)]
    turn = turn_wire_dict(
        task,
        started=started,
        parent_specialist=parent_specialist,
        started_at=started_at,
        first_seq=first_seq,
        last_seq=last_seq if last_seq > 0 else None,
    )
    return BuiltProjection(
        task_id=task.task_id,
        last_seq=last_seq,
        turn=turn,
        events=wire_events,
    )


def read_task_projection_sync(
    conn: sqlite3.Connection,
    task: Any,
    *,
    after_seq: int = 0,
) -> tuple[list[OutputEvent], str]:
    """Read one task's events (optionally incremental) + parent specialist."""
    rows = conn.execute(
        "SELECT * FROM output_events "
        "WHERE thread_key = ? AND task_id = ? AND seq > ? ORDER BY seq ASC",
        (task.thread_key, task.task_id, after_seq),
    ).fetchall()
    parent_spec = ""
    if task.parent_task_id:
        prow = conn.execute(
            "SELECT specialist FROM tasks WHERE task_id = ?",
            (task.parent_task_id,),
        ).fetchone()
        if prow is not None:
            parent_spec = str(prow["specialist"] or "")
    return [_row_to_output(r) for r in rows], parent_spec


def task_turn_ordinal_sync(
    conn: sqlite3.Connection, thread_key: str, task_id: str
) -> int:
    """Return existing projection ordinal or the exact (created_at, rowid) rank."""
    existing = conn.execute(
        "SELECT turn_ordinal FROM turn_projections WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if existing is not None:
        return int(existing["turn_ordinal"])
    cur = conn.execute(
        "SELECT created_at, rowid FROM tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if cur is None:
        return 0
    created_at = str(cur["created_at"])
    rid = int(cur["rowid"])
    row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE thread_key = ? "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?))",
        (thread_key, created_at, created_at, rid),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _reindex_thread_ordinals_sync(
    conn: sqlite3.Connection, thread_key: str
) -> None:
    """Reassign materialized ordinals to match tasks (created_at, rowid) order."""
    conn.execute(
        "UPDATE turn_projections SET turn_ordinal = -turn_ordinal - 1 "
        "WHERE thread_key = ?",
        (thread_key,),
    )
    rows = conn.execute(
        "SELECT t.task_id FROM tasks t JOIN turn_projections p "
        "ON p.task_id = t.task_id WHERE t.thread_key = ? "
        "ORDER BY t.created_at ASC, t.rowid ASC",
        (thread_key,),
    ).fetchall()
    for ordinal, row in enumerate(rows):
        conn.execute(
            "UPDATE turn_projections SET turn_ordinal = ? WHERE task_id = ?",
            (ordinal, str(row["task_id"])),
        )


def upsert_turn_projection_sync(
    conn: sqlite3.Connection,
    *,
    thread_key: str,
    turn_ordinal: int,
    task_updated_at: str,
    is_terminal: bool,
    built: BuiltProjection,
) -> None:
    """Persist a computed projection idempotently."""
    conflict = conn.execute(
        "SELECT task_id FROM turn_projections "
        "WHERE thread_key = ? AND turn_ordinal = ?",
        (thread_key, turn_ordinal),
    ).fetchone()
    if conflict is not None and str(conflict["task_id"]) != built.task_id:
        # Ordinals shifted (e.g. restored history): re-index from authoritative
        # tasks order instead of silently replacing another turn's projection.
        _reindex_thread_ordinals_sync(conn, thread_key)
        turn_ordinal = task_turn_ordinal_sync(conn, thread_key, built.task_id)
    conn.execute(
        "INSERT OR REPLACE INTO turn_projections("
        "thread_key, turn_ordinal, task_id, last_seq, task_updated_at, "
        "is_terminal, turn_json, events_json"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            thread_key,
            turn_ordinal,
            built.task_id,
            built.last_seq,
            task_updated_at,
            1 if is_terminal else 0,
            json.dumps(built.turn, ensure_ascii=False),
            json.dumps(built.events, ensure_ascii=False),
        ),
    )


def materialize_task_sync(
    conn: sqlite3.Connection,
    task: Any,
    *,
    turn_ordinal: int | None = None,
) -> BuiltProjection:
    """Compute and persist a projection for ``task`` on ``conn``."""
    events, parent_spec = read_task_projection_sync(conn, task)
    built = build_task_projection(task, events, parent_specialist=parent_spec)
    ordinal = (
        turn_ordinal
        if turn_ordinal is not None
        else task_turn_ordinal_sync(conn, task.thread_key, task.task_id)
    )
    upsert_turn_projection_sync(
        conn,
        thread_key=task.thread_key,
        turn_ordinal=ordinal,
        task_updated_at=task.updated_at,
        is_terminal=task.status in TERMINAL_STATUS_SET,
        built=built,
    )
    return built


TERMINAL_STATUS_SET = frozenset(
    {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.BLOCKED}
)
