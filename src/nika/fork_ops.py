"""Two-phase compacted snapshot fork for Nika threads.

Phase 1 (`prepare_fork`) reads an independent WAL snapshot off the event loop,
locates a paired tool-intent boundary per resident specialist session, and
compacts replay `output_events` per terminal task.

Phase 2 (`commit_fork`) writes Nika-owned `threads`/`tasks`/`output_events`
AND nextloop-owned `session_events` in one SQLite `BEGIN IMMEDIATE`
transaction. `db.py` never mutates nextloop tables during normal operation,
but a fork must materialize both stores atomically: splitting them across two
connections would expose a half-forked thread if the process exited between
commits. Every `session_events` row matches `SQLiteEventStore`'s exact
12-column format and `EVENT_SCHEMA_VERSION` so `attach_writer`, `load_surface`,
and `read_tool_result` work unchanged on the child session IDs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from nextloop import (
    EVENT_SCHEMA_VERSION,
    Event,
    EventStore,
    EventType,
    InvariantViolation,
    SurfaceOp,
    new_id,
    utc_now,
)
from nextloop.events.codec import is_surface_event
from nextloop.events.pending import pending_inputs
from nextloop.events.project import _require_paired_tool_intents

from .attachments import AttachmentStore
from .contracts import (
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    AttachmentRef,
    OutputEvent,
    TaskKind,
    TaskStatus,
)
from .db import NikaLedger
from .history_view import (
    HISTORY_CACHE,
    CompactedTaskCache,
    TaskReplayCompactor,
)
from .ledger_records import (
    _row_to_output,
    _row_to_thread,
    auto_title_from_prompt,
    display_thread_title,
    normalize_custom_title,
    truncate_thread_title,
)

logger = logging.getLogger(__name__)

_VISIBLE_KINDS = frozenset(
    {TaskKind.INGRESS, TaskKind.DISPATCH, TaskKind.CONSULT}
)
_TERMINAL_STATUSES = TASK_TERMINAL_STATUSES
_MAX_IDEMPOTENCY_KEY_CHARS = 200
_PAGE_EVENT_ID_RE = re.compile(
    r"(\[(?:Tool result (?:page|preview)|Folded tool result): event_id=)"
    r"([A-Za-z0-9_]+)"
)
_STUB_READ_EVENT_ID_RE = re.compile(
    r"(read_tool_result\(\s*event_id\s*=\s*\\?[\"']?)"
    r"([A-Za-z0-9_]+)(\\?[\"']?)"
)
_ATT_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(att_[0-9a-f]{32})(?![A-Za-z0-9_])")
_ATT_PATH_RE = re.compile(r"(path=)([^\s)\]]+)")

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


class _TaskCopy(NamedTuple):
    task_id: str
    session_id: str
    parent_task_id: str | None
    origin_call_id: str | None
    kind: str
    specialist: str
    depth: int
    status: str
    report_status: str | None
    prompt: str
    summary: str | None
    created_at: str
    updated_at: str


class _SessionCopy(NamedTuple):
    session_id: str
    seq: int
    turn: int
    step: int
    attempt: int
    writer_epoch: int
    event_id: str
    event_type: str
    surface_op: str
    payload_json: str
    occurred_at: str
    schema_version: str


class _OutputCopy(NamedTuple):
    task_id: str
    session_id: str
    specialist: str
    kind: str
    payload_json: str
    created_at: str


@dataclass(frozen=True)
class ForkResult:
    """Outcome of a committed (or idempotently replayed) session fork."""

    thread_key: str
    title: str
    custom_title: str
    anchor_task_id: str
    session_map: dict[str, str]
    group_id: str | None = None
    reused: bool = False


@dataclass(frozen=True)
class ForkPlan:
    """Immutable Phase-1 snapshot prepared outside the database write lock."""

    source_thread_key: str
    anchor_task_id: str
    anchor_status: str
    anchor_updated_at: str
    require_idle: bool
    custom_title: str
    workspace: str | None
    group_id: str | None
    focus_specialist: str
    parent_last_task_id: str | None
    parent_last_specialist: str | None
    parent_last_session_id: str | None
    latest_card_task_id: str
    task_map: dict[str, str]
    session_map: dict[str, str]
    task_rows: tuple[_TaskCopy, ...]
    session_rows: tuple[_SessionCopy, ...]
    session_fences: tuple[tuple[str, int, str], ...]
    output_rows: tuple[_OutputCopy, ...]
    attachment_ids: frozenset[str]
    attachment_session_key: str
    exclude_anchor: bool = False
    source_max_seqs: dict[str, int] = field(default_factory=dict)


def _validate_idempotency_key(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) > _MAX_IDEMPOTENCY_KEY_CHARS:
        raise ForkValidationError(
            f"idempotency_key exceeds {_MAX_IDEMPOTENCY_KEY_CHARS} chars"
        )
    return cleaned


def _normalize_title(raw: str) -> str:
    try:
        return normalize_custom_title(raw)
    except ValueError as exc:
        raise ForkValidationError(str(exc)) from exc


@contextmanager
def _connect(target: DbTarget, *, readonly: bool) -> Iterator[sqlite3.Connection]:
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


def _row_to_event(row: sqlite3.Row) -> Event:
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


def _select_session_prefix(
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
        if _is_clean_prefix([_row_to_event(row) for row in prefix]):
            fence = (
                str(prefix[-1]["session_id"]),
                cutoff,
                str(prefix[-1]["event_id"]),
            )
            return prefix, fence
    if is_anchor_session:
        raise ForkBoundaryError("no_clean_fork_boundary")
    return [], None


def _remap_read_arguments(
    raw_args: Any, event_id_map: Mapping[str, str]
) -> tuple[Any, bool]:
    if not isinstance(raw_args, str) or "event_id" not in raw_args:
        return raw_args, False
    try:
        args = json.loads(raw_args)
    except ValueError:
        return raw_args, False
    if not isinstance(args, dict):
        return raw_args, False
    old = args.get("event_id")
    if not isinstance(old, str) or old not in event_id_map:
        return raw_args, False
    args["event_id"] = event_id_map[old]
    return json.dumps(args, ensure_ascii=False), True


def _remap_structured_read_ids(
    event_type: str, payload_json: str, event_id_map: Mapping[str, str]
) -> str:
    """Remap read_tool_result arguments in TOOL_CALL / ASSISTANT_MESSAGE."""
    if not event_id_map or "read_tool_result" not in payload_json:
        return payload_json
    if event_type == EventType.TOOL_CALL.value:
        payload = json.loads(payload_json)
        if (
            not isinstance(payload, dict)
            or payload.get("name") != "read_tool_result"
        ):
            return payload_json
        new_args, changed = _remap_read_arguments(
            payload.get("arguments"), event_id_map
        )
        if not changed:
            return payload_json
        payload["arguments"] = new_args
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    if event_type == EventType.ASSISTANT_MESSAGE.value:
        payload = json.loads(payload_json)
        msg = payload.get("message") if isinstance(payload, dict) else None
        calls = msg.get("tool_calls") if isinstance(msg, dict) else None
        if not isinstance(calls, list):
            return payload_json
        changed_any = False
        for call in calls:
            if (
                isinstance(call, dict)
                and call.get("name") == "read_tool_result"
            ):
                new_args, changed = _remap_read_arguments(
                    call.get("arguments"), event_id_map
                )
                if changed:
                    call["arguments"] = new_args
                    changed_any = True
        if not changed_any:
            return payload_json
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    return payload_json


def _rewrite_pagination_ids(
    payload_json: str, event_id_map: Mapping[str, str]
) -> str:
    """Remap event_id inside pagination/fold headers; safe on raw JSON."""
    if "event_id" not in payload_json:
        return payload_json
    remapped = _PAGE_EVENT_ID_RE.sub(
        lambda m: m.group(1) + event_id_map.get(m.group(2), m.group(2)),
        payload_json,
    )
    return _STUB_READ_EVENT_ID_RE.sub(
        lambda m: (
            m.group(1)
            + event_id_map.get(m.group(2), m.group(2))
            + m.group(3)
        ),
        remapped,
    )


def _rewrite_attachment_paths(text: str, path_map: Mapping[str, str]) -> str:
    """Remap path=<rel> in [Attachments] blocks; rel paths are sanitized ASCII."""
    if not path_map or "path=" not in text:
        return text
    return _ATT_PATH_RE.sub(
        lambda m: m.group(1) + path_map.get(m.group(2), m.group(2)),
        text,
    )


def _is_top_level_turn(task: sqlite3.Row) -> bool:
    return (
        str(task["kind"]) == TaskKind.INGRESS.value
        and task["parent_task_id"] is None
    )


def _select_anchor(
    thread_row: sqlite3.Row,
    tasks: Sequence[sqlite3.Row],
    anchor_task_id: str,
) -> sqlite3.Row:
    if anchor_task_id:
        found = next(
            (t for t in tasks if str(t["task_id"]) == anchor_task_id),
            None,
        )
        if found is None:
            raise ForkNotFoundError("task_not_found")
        if not _is_top_level_turn(found):
            raise ForkBoundaryError("anchor_must_be_top_level_turn")
        if TaskStatus(str(found["status"])) not in _TERMINAL_STATUSES:
            raise ForkBusyError("task_not_settled")
        return found
    if thread_row["active_task_id"] is not None:
        raise ForkBusyError("thread_busy")
    settled = [
        t
        for t in tasks
        if _is_top_level_turn(t)
        and TaskStatus(str(t["status"])) in _TERMINAL_STATUSES
    ]
    if not settled:
        raise ForkBoundaryError("no_settled_turn")
    return settled[-1]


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


def _select_kept_tasks(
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
            if _is_top_level_turn(t)
            and int(t["rowid"]) < anchor_rowid
            and TaskStatus(str(t["status"])) in _TERMINAL_STATUSES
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
        if TaskStatus(str(task["status"])) not in _TERMINAL_STATUSES:
            continue
        tid = str(task["task_id"])
        pid = task["parent_task_id"]
        if pid is None:
            in_scope = (
                int(task["rowid"]) < anchor_rowid
                if exclude_anchor
                else int(task["rowid"]) <= anchor_rowid
            )
            if _is_top_level_turn(task) and in_scope:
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


def _prefix_input_ids(prefix: Sequence[sqlite3.Row]) -> set[str]:
    ids: set[str] = set()
    for row in prefix:
        if row["event_type"] == EventType.INPUT_ACCEPTED.value:
            payload = json.loads(str(row["payload_json"]))
            iid = str(payload.get("input_id") or "")
            if iid:
                ids.add(iid)
    return ids


def _clean_session_task_ids(
    rows: Sequence[sqlite3.Row],
    prefix: Sequence[sqlite3.Row],
    session_tasks: Sequence[sqlite3.Row],
) -> set[str]:
    if not prefix or not session_tasks:
        return set()
    accepted: dict[str, int] = {}
    max_turn = 0
    for row in rows:
        max_turn = max(max_turn, int(row["turn"]))
        if row["event_type"] == EventType.INPUT_ACCEPTED.value:
            payload = json.loads(str(row["payload_json"]))
            iid = str(payload.get("input_id") or "")
            if iid:
                accepted.setdefault(iid, int(row["turn"]))
    matched = [
        turn
        for t in session_tasks
        if (turn := _accepted_turn(t, accepted)) is not None
    ]
    if not matched:
        cutoff_turn = int(prefix[-1]["turn"])
        ordered = sorted(session_tasks, key=lambda t: int(t["rowid"]))
        return {
            str(t["task_id"])
            for idx, t in enumerate(ordered, start=1)
            if idx <= min(cutoff_turn, max_turn)
        }
    inputs = _prefix_input_ids(prefix)
    return {
        str(t["task_id"])
        for t in session_tasks
        if not inputs.isdisjoint(_task_input_ids(t))
    }


def _align_clean_kept_tasks(
    conn: sqlite3.Connection,
    kept: list[sqlite3.Row],
    *,
    has_session_table: bool,
    session_rows_by_sid: dict[str, list[sqlite3.Row]],
    max_occurred_at: str | None = None,
) -> list[sqlite3.Row]:
    """Align kept UI tasks with the clean paired prefix of each session."""
    while kept:
        kept_top = [t for t in kept if _is_top_level_turn(t)]
        if not kept_top:
            return []
        clean_by_sid: dict[str, set[str]] = {}
        for sid in dict.fromkeys(str(t["session_id"]) for t in kept):
            if sid not in session_rows_by_sid:
                session_rows_by_sid[sid] = (
                    conn.execute(
                        "SELECT * FROM session_events "
                        "WHERE session_id = ? ORDER BY seq ASC",
                        (sid,),
                    ).fetchall()
                    if has_session_table
                    else []
                )
            rows = session_rows_by_sid[sid]
            sid_tasks = [t for t in kept if str(t["session_id"]) == sid]
            prefix, _fence = _select_session_prefix(
                rows,
                sid_tasks,
                is_anchor_session=False,
                max_occurred_at=max_occurred_at,
            )
            clean_by_sid[sid] = _clean_session_task_ids(
                rows, prefix, sid_tasks
            )
        uncovered_top = [
            t
            for t in kept_top
            if str(t["task_id"])
            not in clean_by_sid.get(str(t["session_id"]), set())
        ]
        if not uncovered_top:
            aligned: list[sqlite3.Row] = []
            aligned_ids: set[str] = set()
            for t in kept:
                tid = str(t["task_id"])
                pid = t["parent_task_id"]
                if tid not in clean_by_sid.get(str(t["session_id"]), set()):
                    continue
                if pid is not None and str(pid) not in aligned_ids:
                    continue
                aligned.append(t)
                aligned_ids.add(tid)
            return aligned
        cut_rowid = int(uncovered_top[0]["rowid"])
        kept = [t for t in kept if int(t["rowid"]) < cut_rowid]
        if not kept:
            raise ForkBoundaryError("no_clean_fork_boundary")
    return kept


def _max_output_seq(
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


def _compact_task_outputs(
    conn: sqlite3.Connection,
    thread_key: str,
    kept_tasks: Sequence[sqlite3.Row],
    *,
    q_cut: int,
    task_map: Mapping[str, str],
    session_map: Mapping[str, str],
    history_cache: CompactedTaskCache,
) -> list[_OutputCopy]:
    collected: list[tuple[int, _OutputCopy]] = []
    for task in kept_tasks:
        tid = str(task["task_id"])
        new_tid = task_map[tid]
        cached = history_cache.get(tid, str(task["updated_at"]))
        if cached is not None:
            for wire in cached:
                seq = int(wire["seq"])
                if seq > q_cut or wire["kind"] == "title_updated":
                    continue
                collected.append(
                    (
                        seq,
                        _OutputCopy(
                            task_id=new_tid,
                            session_id=session_map.get(
                                str(wire["session_id"]),
                                str(wire["session_id"]),
                            ),
                            specialist=str(wire["specialist"]),
                            kind=str(wire["kind"]),
                            payload_json=json.dumps(
                                wire["payload"], ensure_ascii=False
                            ),
                            created_at=str(wire["created_at"]),
                        ),
                    )
                )
            continue
        compactor = TaskReplayCompactor()
        cursor = conn.execute(
            "SELECT * FROM output_events "
            "WHERE thread_key = ? AND task_id = ? AND seq <= ? ORDER BY seq ASC",
            (thread_key, tid, q_cut),
        )
        for row in cursor:
            ev: OutputEvent = _row_to_output(row)
            compactor.add(ev)
        for ev in compactor.finish():
            collected.append(
                (
                    ev.seq,
                    _OutputCopy(
                        task_id=new_tid,
                        session_id=session_map.get(ev.session_id, ev.session_id),
                        specialist=ev.specialist,
                        kind=str(ev.kind),
                        payload_json=json.dumps(dict(ev.payload), ensure_ascii=False),
                        created_at=ev.created_at,
                    ),
                )
            )
    collected.sort(key=lambda item: item[0])
    return [row for _seq, row in collected]


def prepare_fork(
    db_path: DbTarget,
    thread_key: str,
    *,
    anchor_task_id: str = "",
    title: str = "",
    history_cache: CompactedTaskCache = HISTORY_CACHE,
    exclude_anchor: bool = False,
) -> ForkPlan:
    """Read a consistent WAL snapshot and build a validated fork plan."""
    custom_title = _normalize_title(title)
    cleaned_anchor = anchor_task_id.strip()
    if exclude_anchor and not cleaned_anchor:
        raise ForkValidationError("exclude_anchor_requires_explicit_anchor")
    with _connect(db_path, readonly=True) as conn:
        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN")
        try:
            has_threads = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='threads'"
                ).fetchone()
                is not None
            )
            thread_row = (
                conn.execute(
                    "SELECT * FROM threads WHERE thread_key = ?", (thread_key,)
                ).fetchone()
                if has_threads
                else None
            )
            if thread_row is None or thread_row["purged_at"] is not None:
                raise ForkNotFoundError("thread_not_found")
            tasks = conn.execute(
                "SELECT rowid, * FROM tasks WHERE thread_key = ? "
                "ORDER BY rowid ASC",
                (thread_key,),
            ).fetchall()
            anchor = _select_anchor(thread_row, tasks, cleaned_anchor)
            anchor_tid = str(anchor["task_id"])
            explicit = bool(cleaned_anchor)
            kept, q_anchor = _select_kept_tasks(
                conn,
                thread_key,
                tasks,
                anchor,
                explicit_anchor=explicit,
                exclude_anchor=exclude_anchor,
            )
            if not exclude_anchor and not any(
                str(t["task_id"]) == anchor_tid for t in kept
            ):
                raise ForkBoundaryError("anchor_outside_cutoff")
            has_session_table = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='session_events'"
                ).fetchone()
                is not None
            )
            session_rows_by_sid: dict[str, list[sqlite3.Row]] = {}
            source_max_seqs: dict[str, int] = {}
            if exclude_anchor and has_session_table:
                source_max_seqs = {
                    str(r["session_id"]): int(r["max_seq"])
                    for r in conn.execute(
                        "SELECT session_id, MAX(seq) AS max_seq "
                        "FROM session_events WHERE session_id IN ("
                        "SELECT DISTINCT session_id FROM tasks "
                        "WHERE thread_key = ? UNION "
                        "SELECT last_session_id FROM threads "
                        "WHERE thread_key = ?) GROUP BY session_id",
                        (thread_key, thread_key),
                    ).fetchall()
                    if r["max_seq"] is not None
                }
            if exclude_anchor:
                if kept:
                    kept = _align_clean_kept_tasks(
                        conn,
                        kept,
                        has_session_table=has_session_table,
                        session_rows_by_sid=session_rows_by_sid,
                        max_occurred_at=str(anchor["created_at"]),
                    )
                q_cut = _max_output_seq(conn, thread_key, kept)
            else:
                q_cut = (
                    q_anchor
                    if explicit and q_anchor is not None
                    else _max_output_seq(conn, thread_key, kept)
                )
            kept_top = [t for t in kept if _is_top_level_turn(t)]
            effective_anchor = (
                kept_top[-1]
                if exclude_anchor and kept_top
                else (None if exclude_anchor else anchor)
            )
            max_occurred_at = (
                str(anchor["created_at"])
                if exclude_anchor
                else (
                    str(effective_anchor["updated_at"])
                    if effective_anchor is not None and explicit
                    else None
                )
            )

            task_map = {str(t["task_id"]): new_id("task") for t in kept}
            session_ids = list(dict.fromkeys(str(t["session_id"]) for t in kept))
            session_map = {sid: new_id("sess") for sid in session_ids}
            event_id_map: dict[str, str] = {}
            raw_session_prefixes: list[tuple[str, list[sqlite3.Row]]] = []
            fences: list[tuple[str, int, str]] = []
            for sid in session_ids:
                sid_tasks = [t for t in kept if str(t["session_id"]) == sid]
                if sid not in session_rows_by_sid:
                    session_rows_by_sid[sid] = (
                        conn.execute(
                            "SELECT * FROM session_events "
                            "WHERE session_id = ? ORDER BY seq ASC",
                            (sid,),
                        ).fetchall()
                        if has_session_table
                        else []
                    )
                rows = session_rows_by_sid[sid]
                prefix, fence = _select_session_prefix(
                    rows,
                    sid_tasks,
                    is_anchor_session=(
                        effective_anchor is not None
                        and sid == str(effective_anchor["session_id"])
                    ),
                    max_occurred_at=max_occurred_at,
                )
                for row in prefix:
                    old_eid = str(row["event_id"])
                    event_id_map[old_eid] = new_id("ev")
                raw_session_prefixes.append((sid, prefix))
                if fence is not None:
                    fences.append(fence)

            attachment_ids: set[str] = set()
            session_rows: list[_SessionCopy] = []
            for sid, prefix in raw_session_prefixes:
                new_sid = session_map[sid]
                for row in prefix:
                    payload_json = _remap_structured_read_ids(
                        str(row["event_type"]),
                        str(row["payload_json"]),
                        event_id_map,
                    )
                    payload_json = _rewrite_pagination_ids(
                        payload_json, event_id_map
                    )
                    attachment_ids.update(_ATT_ID_RE.findall(payload_json))
                    session_rows.append(
                        _SessionCopy(
                            session_id=new_sid,
                            seq=int(row["seq"]),
                            turn=int(row["turn"]),
                            step=int(row["step"]),
                            attempt=int(row["attempt"]),
                            writer_epoch=int(row["writer_epoch"]),
                            event_id=event_id_map[str(row["event_id"])],
                            event_type=str(row["event_type"]),
                            surface_op=str(row["surface_op"]),
                            payload_json=payload_json,
                            occurred_at=str(row["occurred_at"]),
                            schema_version=str(
                                row["schema_version"] or EVENT_SCHEMA_VERSION
                            ),
                        )
                    )

            first_prompt = next(
                (
                    str(t["prompt"])
                    for t in kept
                    if str(t["kind"]) == TaskKind.INGRESS.value
                ),
                "",
            )
            task_rows: list[_TaskCopy] = []
            for t in kept:
                prompt = str(t["prompt"])
                attachment_ids.update(_ATT_ID_RE.findall(prompt))
                parent_id = t["parent_task_id"]
                task_rows.append(
                    _TaskCopy(
                        task_id=task_map[str(t["task_id"])],
                        session_id=session_map[str(t["session_id"])],
                        parent_task_id=(
                            task_map[str(parent_id)] if parent_id else None
                        ),
                        origin_call_id=(
                            ""
                            if str(t["origin_call_id"] or "").startswith(
                                "peer_reply_"
                            )
                            else t["origin_call_id"]
                        ),
                        kind=str(t["kind"]),
                        specialist=str(t["specialist"]),
                        depth=int(t["depth"]),
                        status=str(t["status"]),
                        report_status=t["report_status"],
                        prompt=prompt,
                        summary=t["summary"],
                        created_at=str(t["created_at"]),
                        updated_at=str(t["updated_at"]),
                    )
                )
            if not custom_title:
                parent_record = _row_to_thread(thread_row)
                parent_title = (
                    display_thread_title(
                        parent_record, auto_title_from_prompt(first_prompt)
                    )
                    or thread_key
                )
                custom_title = truncate_thread_title(parent_title + " (分支)")

            output_rows = _compact_task_outputs(
                conn,
                thread_key,
                kept,
                q_cut=q_cut,
                task_map=task_map,
                session_map=session_map,
                history_cache=history_cache,
            )
        finally:
            if owns_tx and conn.in_transaction:
                conn.execute("ROLLBACK")

    focus = str(thread_row["focus_specialist"] or "main")
    card_tasks = [t for t in kept if str(t["kind"]) != "consult"]
    latest_card_tid = (
        str(card_tasks[-1]["task_id"])
        if card_tasks
        else ("" if exclude_anchor else anchor_tid)
    )
    primary_sid = (
        session_map.get(str(effective_anchor["session_id"]), "")
        if effective_anchor is not None
        else ""
    )
    for t in card_tasks:
        if str(t["specialist"]) == focus:
            primary_sid = session_map[str(t["session_id"])]
    return ForkPlan(
        source_thread_key=thread_key,
        anchor_task_id=anchor_tid,
        anchor_status=str(anchor["status"]),
        anchor_updated_at=str(anchor["updated_at"]),
        require_idle=not cleaned_anchor,
        custom_title=custom_title,
        workspace=thread_row["workspace"],
        group_id=(
            str(thread_row["group_id"])
            if "group_id" in set(thread_row.keys()) and thread_row["group_id"]
            else None
        ),
        focus_specialist=focus,
        parent_last_task_id=thread_row["last_task_id"],
        parent_last_specialist=thread_row["last_specialist"],
        parent_last_session_id=thread_row["last_session_id"],
        latest_card_task_id=latest_card_tid,
        task_map=task_map,
        session_map=session_map,
        task_rows=tuple(task_rows),
        session_rows=tuple(session_rows),
        session_fences=tuple(fences),
        output_rows=tuple(output_rows),
        attachment_ids=frozenset(attachment_ids),
        attachment_session_key=primary_sid,
        exclude_anchor=exclude_anchor,
        source_max_seqs=source_max_seqs,
    )


def _rebuild_session_map(
    conn: sqlite3.Connection, parent_tk: str, child_tk: str
) -> dict[str, str]:
    """Pair cloned prefix tasks to source tasks in rowid order (R46-5)."""
    cols = "session_id, kind, specialist, depth, created_at, updated_at"
    parent_rows = conn.execute(
        f"SELECT {cols} FROM tasks WHERE thread_key = ? ORDER BY rowid ASC",
        (parent_tk,),
    ).fetchall()
    cloned_rows = conn.execute(
        f"SELECT {cols} FROM tasks WHERE thread_key = ? "
        "AND origin_event_id IS NULL ORDER BY rowid ASC",
        (child_tk,),
    ).fetchall()

    def _sig(r: sqlite3.Row) -> tuple[str, str, int, str, str]:
        return (
            str(r["kind"]),
            str(r["specialist"]),
            int(r["depth"]),
            str(r["created_at"]),
            str(r["updated_at"]),
        )

    session_map: dict[str, str] = {}
    idx = 0
    for child in cloned_rows:
        sig = _sig(child)
        while idx < len(parent_rows):
            parent = parent_rows[idx]
            idx += 1
            if _sig(parent) == sig:
                session_map[str(parent["session_id"])] = str(
                    child["session_id"]
                )
                break
    return session_map


def _lookup_existing_fork(
    conn: sqlite3.Connection,
    idempotency_key: str,
    thread_key: str,
    requested_anchor: str,
) -> ForkResult | None:
    row = conn.execute(
        "SELECT * FROM threads WHERE fork_request_id = ?", (idempotency_key,)
    ).fetchone()
    if row is None:
        return None
    stored_parent = str(row["forked_from_thread_key"] or "")
    stored_anchor = str(row["forked_from_task_id"] or "")
    if stored_parent != thread_key or (
        requested_anchor and requested_anchor != stored_anchor
    ):
        raise ForkValidationError("idempotency_key_conflict")
    child_tk = str(row["thread_key"])
    session_map = _rebuild_session_map(conn, thread_key, child_tk)
    return ForkResult(
        thread_key=child_tk,
        title=str(row["custom_title"] or "") or child_tk,
        custom_title=str(row["custom_title"] or ""),
        anchor_task_id=stored_anchor,
        session_map=session_map,
        group_id=(
            str(row["group_id"])
            if "group_id" in set(row.keys()) and row["group_id"]
            else None
        ),
        reused=True,
    )


def _check_fences(conn: sqlite3.Connection, plan: ForkPlan) -> None:
    row = conn.execute(
        "SELECT purged_at, active_task_id FROM threads WHERE thread_key = ?",
        (plan.source_thread_key,),
    ).fetchone()
    if row is None:
        raise ForkNotFoundError("thread_not_found")
    if row["purged_at"] is not None:
        raise ForkBusyError("thread_purged")
    if plan.require_idle and row["active_task_id"] is not None:
        raise ForkBusyError("thread_busy")
    if plan.exclude_anchor:
        placeholders = ",".join("?" for _ in TASK_OPEN_STATUSES)
        open_task = conn.execute(
            "SELECT 1 FROM tasks WHERE thread_key = ? "
            f"AND status IN ({placeholders}) LIMIT 1",
            (
                plan.source_thread_key,
                *(st.value for st in sorted(TASK_OPEN_STATUSES, key=str)),
            ),
        ).fetchone()
        if open_task is not None:
            raise ForkBusyError("thread_busy")
    anchor = conn.execute(
        "SELECT status, updated_at FROM tasks WHERE task_id = ?",
        (plan.anchor_task_id,),
    ).fetchone()
    if (
        anchor is None
        or str(anchor["status"]) != plan.anchor_status
        or str(anchor["updated_at"]) != plan.anchor_updated_at
    ):
        raise ForkBusyError("anchor_changed")
    for sid, cutoff_seq, expected_eid in plan.session_fences:
        fence = conn.execute(
            "SELECT event_id FROM session_events "
            "WHERE session_id = ? AND seq = ?",
            (sid, cutoff_seq),
        ).fetchone()
        if fence is None or str(fence["event_id"]) != expected_eid:
            raise ForkBusyError("session_changed")
    if plan.exclude_anchor:
        for src_sid, snap_seq in plan.source_max_seqs.items():
            max_row = conn.execute(
                "SELECT MAX(seq) AS max_seq FROM session_events "
                "WHERE session_id = ?",
                (src_sid,),
            ).fetchone()
            cur_max = max_row["max_seq"] if max_row is not None else None
            if cur_max != snap_seq:
                raise ForkBusyError("session_changed")


def _resolve_child_cursor(
    plan: ForkPlan,
) -> tuple[str | None, str | None, str | None]:
    last_task_id: str | None = None
    last_session_id: str | None = None
    last_specialist: str | None = None
    if (
        plan.parent_last_task_id
        and plan.parent_last_task_id in plan.task_map
    ):
        last_task_id = plan.task_map[plan.parent_last_task_id]
        if (
            plan.parent_last_session_id
            and plan.parent_last_session_id in plan.session_map
        ):
            last_session_id = plan.session_map[plan.parent_last_session_id]
        last_specialist = plan.parent_last_specialist
    elif (
        plan.latest_card_task_id
        and plan.latest_card_task_id in plan.task_map
    ):
        last_task_id = plan.task_map[plan.latest_card_task_id]
        last_session_id = plan.attachment_session_key or None
        last_specialist = (
            None if plan.focus_specialist == "main" else plan.focus_specialist
        )
    else:
        last_specialist = (
            None if plan.focus_specialist == "main" else plan.focus_specialist
        )
    return last_session_id, last_specialist, last_task_id


def commit_fork(
    db_path: DbTarget,
    plan: ForkPlan,
    *,
    idempotency_key: str = "",
    attachment_path_map: Mapping[str, str] | None = None,
) -> ForkResult:
    """Materialize the fork atomically inside one BEGIN IMMEDIATE write tx."""
    key = _validate_idempotency_key(idempotency_key)
    path_map = attachment_path_map or {}
    with _connect(db_path, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if key:
                requested_anchor = "" if plan.require_idle else plan.anchor_task_id
                existing = _lookup_existing_fork(
                    conn, key, plan.source_thread_key, requested_anchor
                )
                if existing is not None:
                    conn.execute("ROLLBACK")
                    return existing
            _check_fences(conn, plan)
            now = utc_now()
            child_tk = f"web:{int(time.time() * 1000)}_{secrets.token_hex(4)}"
            last_sid, last_spec, last_tid = _resolve_child_cursor(plan)
            group_id = plan.group_id
            if group_id:
                grp = conn.execute(
                    "SELECT 1 FROM thread_groups WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if grp is None:
                    group_id = None
            conn.execute(
                "INSERT INTO threads("
                "thread_key, source, workspace, active_task_id, "
                "last_session_id, last_specialist, last_task_id, "
                "archived_at, dreamed_at, exported_at, purged_at, "
                "last_output_seq, updated_at, focus_specialist, custom_title, "
                "group_id, forked_from_thread_key, forked_from_task_id, "
                "fork_request_id"
                ") VALUES (?, 'web', ?, NULL, ?, ?, ?, NULL, ?, NULL, NULL, "
                "0, ?, ?, ?, ?, ?, ?, ?)",
                (
                    child_tk,
                    plan.workspace,
                    last_sid,
                    last_spec,
                    last_tid,
                    now,
                    now,
                    plan.focus_specialist,
                    plan.custom_title,
                    group_id,
                    plan.source_thread_key,
                    plan.anchor_task_id,
                    key or None,
                ),
            )
            conn.executemany(
                "INSERT INTO tasks("
                "task_id, session_id, parent_task_id, origin_event_id, "
                "origin_call_id, thread_key, kind, specialist, depth, status, "
                "report_status, prompt, reply_target_json, summary, "
                "final_message_id, created_at, updated_at, "
                "pending_approval_scope, live_card_id, handoff_target"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, "
                "?, ?, '', NULL, '')",
                [
                    (
                        r.task_id,
                        r.session_id,
                        r.parent_task_id,
                        None,
                        r.origin_call_id,
                        child_tk,
                        r.kind,
                        r.specialist,
                        r.depth,
                        r.status,
                        r.report_status,
                        _rewrite_attachment_paths(r.prompt, path_map),
                        r.summary,
                        r.created_at,
                        r.updated_at,
                    )
                    for r in plan.task_rows
                ],
            )
            if plan.session_rows:
                conn.executemany(
                    "INSERT INTO session_events("
                    "session_id, seq, turn, step, attempt, writer_epoch, "
                    "event_id, event_type, surface_op, payload_json, "
                    "occurred_at, schema_version"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        r._replace(
                            payload_json=_rewrite_attachment_paths(
                                r.payload_json, path_map
                            )
                        )
                        for r in plan.session_rows
                    ],
                )
            if plan.output_rows:
                conn.executemany(
                    "INSERT INTO output_events("
                    "thread_key, task_id, session_id, specialist, "
                    "kind, payload_json, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            child_tk,
                            *r._replace(
                                payload_json=_rewrite_attachment_paths(
                                    r.payload_json, path_map
                                )
                            ),
                        )
                        for r in plan.output_rows
                    ],
                )
            conn.execute(
                "UPDATE threads SET last_output_seq = COALESCE("
                "(SELECT MAX(seq) FROM output_events WHERE thread_key = ?), 0"
                ") WHERE thread_key = ?",
                (child_tk, child_tk),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return ForkResult(
        thread_key=child_tk,
        title=plan.custom_title or child_tk,
        custom_title=plan.custom_title,
        anchor_task_id=plan.anchor_task_id,
        session_map=dict(plan.session_map),
        group_id=group_id,
        reused=False,
    )


def _resolve_db_target(ledger: NikaLedger, store: EventStore | None) -> DbTarget:
    del store
    return ledger._conn if str(ledger.path) == ":memory:" else ledger.path


def _collect_prompt_attachment_ids(
    conn: sqlite3.Connection, thread_key: str
) -> list[str]:
    ids: set[str] = set()
    for row in conn.execute(
        "SELECT prompt FROM tasks WHERE thread_key = ?", (thread_key,)
    ):
        ids.update(_ATT_ID_RE.findall(str(row["prompt"])))
    return sorted(ids)


async def _resolve_live_refs(
    attachments: AttachmentStore, att_ids: Sequence[str]
) -> list[AttachmentRef]:
    refs = []
    for aid in att_ids:
        ref = await asyncio.to_thread(attachments.get_ref, aid)
        if ref is not None:
            refs.append(ref)
    return refs


def _replay_lookup(
    target: DbTarget, key: str, thread_key: str, anchor_task_id: str
) -> tuple[ForkResult | None, str, list[str]]:
    with _connect(target, readonly=True) as conn:
        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN")
        try:
            result = _lookup_existing_fork(conn, key, thread_key, anchor_task_id)
            if result is None:
                return None, "", []
            row = conn.execute(
                "SELECT last_session_id FROM threads WHERE thread_key = ?",
                (result.thread_key,),
            ).fetchone()
            last_sid = str(row["last_session_id"] or "") if row else ""
            att_ids = _collect_prompt_attachment_ids(conn, result.thread_key)
            return result, last_sid, att_ids
        finally:
            if owns_tx and conn.in_transaction:
                conn.execute("ROLLBACK")


def _check_regen_binding_sync(
    target: DbTarget,
    key: str,
    thread_key: str,
    anchor_task_id: str,
    event_id: str,
) -> None:
    """Validate an existing fork_request_id replay against (anchor, model)."""
    with _connect(target, readonly=True) as conn:
        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN")
        try:
            row = conn.execute(
                "SELECT thread_key, forked_from_thread_key, forked_from_task_id "
                "FROM threads WHERE fork_request_id = ?",
                (key,),
            ).fetchone()
            if row is None:
                return
            if (
                str(row["forked_from_thread_key"] or "") != thread_key
                or str(row["forked_from_task_id"] or "") != anchor_task_id
            ):
                raise ForkValidationError("idempotency_key_conflict")
            child_tk = str(row["thread_key"])
            prefix = f"web:regen:{key}:"
            events = conn.execute(
                "SELECT event_id FROM ingress_events "
                "WHERE thread_key = ? ORDER BY rowid ASC",
                (child_tk,),
            ).fetchall()
            for ev in events:
                eid = str(ev["event_id"])
                if eid.startswith(prefix) and eid != event_id:
                    raise ForkValidationError("idempotency_key_conflict")
        finally:
            if owns_tx and conn.in_transaction:
                conn.execute("ROLLBACK")


async def check_regenerate_binding(
    ledger: NikaLedger,
    store: EventStore | None,
    *,
    idempotency_key: str,
    thread_key: str,
    anchor_task_id: str,
    event_id: str,
) -> None:
    target = _resolve_db_target(ledger, store)
    await asyncio.to_thread(
        _check_regen_binding_sync,
        target,
        idempotency_key,
        thread_key,
        anchor_task_id,
        event_id,
    )


async def fork_thread(
    ledger: NikaLedger,
    store: EventStore | None,
    attachments: AttachmentStore | None,
    *,
    thread_key: str,
    anchor_task_id: str = "",
    title: str = "",
    idempotency_key: str = "",
    exclude_anchor: bool = False,
) -> ForkResult:
    """Async facade: snapshot in a worker thread, then commit atomically."""
    key = _validate_idempotency_key(idempotency_key)
    cleaned_anchor = anchor_task_id.strip()
    if exclude_anchor and not cleaned_anchor:
        raise ForkValidationError("exclude_anchor_requires_explicit_anchor")
    target = _resolve_db_target(ledger, store)
    if key:
        existing, child_last_sid, att_ids = await asyncio.to_thread(
            _replay_lookup, target, key, thread_key, cleaned_anchor
        )
        if existing is not None:
            if attachments is not None and child_last_sid and att_ids:
                refs = await _resolve_live_refs(attachments, att_ids)
                await asyncio.to_thread(
                    attachments.clone_refs_for_session, refs, child_last_sid
                )
            return existing
    plan = await asyncio.to_thread(
        prepare_fork,
        target,
        thread_key,
        anchor_task_id=cleaned_anchor,
        title=title,
        exclude_anchor=exclude_anchor,
    )
    path_map: dict[str, str] = {}
    if attachments is not None and plan.attachment_ids:
        refs = await _resolve_live_refs(attachments, sorted(plan.attachment_ids))
        try:
            path_map = await asyncio.to_thread(
                attachments.clone_refs_for_session,
                refs,
                plan.attachment_session_key,
            )
        except OSError as exc:
            logger.warning("Fork attachment clone failed: %s", exc)
    try:
        result = await asyncio.to_thread(
            commit_fork,
            target,
            plan,
            idempotency_key=key,
            attachment_path_map=path_map,
        )
    except BaseException:
        if path_map and attachments is not None:
            await asyncio.to_thread(
                attachments.delete_session_dir, plan.attachment_session_key
            )
        raise
    if result.reused and attachments is not None:
        if path_map:
            await asyncio.to_thread(
                attachments.delete_session_dir, plan.attachment_session_key
            )
        if key:
            _hit, child_last_sid, att_ids = await asyncio.to_thread(
                _replay_lookup, target, key, thread_key, cleaned_anchor
            )
            if child_last_sid and att_ids:
                refs = await _resolve_live_refs(attachments, att_ids)
                await asyncio.to_thread(
                    attachments.clone_refs_for_session, refs, child_last_sid
                )
    return result


