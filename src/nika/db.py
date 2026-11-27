"""SQLite WAL task ledger, ingress idempotency, and thread state machine.

Spec / Ownership:
- Owns atomic ingress dedupe, per-thread active_task_id exclusivity, child
  task idempotency (consult_peer unique index), and atomic handoff creation.
- Single insert model (ChildTaskSpec -> _insert_task_locked) and thread-lock
  query helpers; all writes serialize in BEGIN IMMEDIATE transactions.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

from nextloop import new_id, utc_now

from .contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)

_T = TypeVar("_T")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ingress_events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL CHECK (source IN ('feishu', 'pocket')),
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL UNIQUE,
    parent_task_id    TEXT,
    origin_event_id   TEXT,
    origin_call_id    TEXT,
    thread_key        TEXT NOT NULL,
    kind              TEXT NOT NULL
                      CHECK (kind IN ('ingress', 'dispatch', 'consult')),
    specialist        TEXT NOT NULL CHECK (
                      specialist IN (
                          'main', 'top_talent', 'coder', 'doc_research', 'eval'
                      )),
    depth             INTEGER NOT NULL CHECK (depth IN (0, 1)),
    status            TEXT NOT NULL CHECK (
                      status IN (
                          'queued', 'running', 'need_decision',
                          'blocked', 'done', 'failed'
                      )),
    report_status     TEXT CHECK (
                      report_status IS NULL OR report_status IN (
                          'done', 'need_decision', 'blocked',
                          'handoff', 'dispatched'
                      )),
    prompt            TEXT NOT NULL,
    reply_target_json TEXT,
    summary           TEXT,
    final_message_id  TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_consult_call_idx
    ON tasks(parent_task_id, origin_call_id) WHERE kind = 'consult';

CREATE TABLE IF NOT EXISTS threads (
    thread_key      TEXT PRIMARY KEY,
    active_task_id  TEXT UNIQUE,
    last_session_id TEXT,
    last_specialist TEXT,
    last_task_id    TEXT,
    updated_at      TEXT NOT NULL
);
"""

_SETTLE_STATUS: dict[ReportStatus | None, TaskStatus] = {
    ReportStatus.NEED_DECISION: TaskStatus.NEED_DECISION,
    ReportStatus.BLOCKED: TaskStatus.BLOCKED,
}

_INSERT_TASK_SQL = (
    "INSERT INTO tasks(task_id, session_id, parent_task_id, origin_event_id, "
    "origin_call_id, thread_key, kind, specialist, depth, status, report_status, "
    "prompt, reply_target_json, summary, final_message_id, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, ?, ?)"
)


class IngressAction(StrEnum):
    START_NEW = "start_new"
    DUPLICATE = "duplicate"
    STEER_ACTIVE = "steer_active"
    RESUME_DECISION = "resume_decision"
    HOLD_BLOCKED = "hold_blocked"


@dataclass(frozen=True)
class TaskRecord:
    """Immutable snapshot of one row in the tasks table."""

    task_id: str
    session_id: str
    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId
    depth: int
    status: TaskStatus
    report_status: ReportStatus | None
    prompt: str
    reply_target: ReplyTarget | None
    summary: str | None
    final_message_id: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class IngressDecision:
    """Ledger routing decision for an inbound event."""

    action: IngressAction
    task: TaskRecord | None


@dataclass(frozen=True)
class ChildTaskSpec:
    """Unified creation spec for ingress, dispatch, consult, and handoff tasks."""

    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId
    depth: int
    prompt: str
    reply_target: ReplyTarget | None = None


def _encode_target(target: ReplyTarget | None) -> str | None:
    if target is None:
        return None
    return json.dumps(
        {
            "kind": target.kind.value,
            "channel_id": target.channel_id,
            "callback_url": target.callback_url,
            "callback_token": target.callback_token,
            "notify_channel_id": target.notify_channel_id,
            "metadata": dict(target.metadata),
        },
        ensure_ascii=False,
    )


def _decode_target(raw: str | None) -> ReplyTarget | None:
    if not raw:
        return None
    data: dict[str, Any] = json.loads(raw)
    return ReplyTarget(
        kind=ReplyKind(data["kind"]),
        channel_id=str(data.get("channel_id", "")),
        callback_url=str(data.get("callback_url", "")),
        callback_token=str(data.get("callback_token", "")),
        notify_channel_id=str(data.get("notify_channel_id", "")),
        metadata=dict(data.get("metadata") or {}),
    )


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    rep = row["report_status"]
    return TaskRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        parent_task_id=row["parent_task_id"],
        origin_event_id=row["origin_event_id"],
        origin_call_id=row["origin_call_id"],
        thread_key=str(row["thread_key"]),
        kind=TaskKind(row["kind"]),
        specialist=SpecialistId(row["specialist"]),
        depth=int(row["depth"]),
        status=TaskStatus(row["status"]),
        report_status=ReportStatus(rep) if rep is not None else None,
        prompt=str(row["prompt"]),
        reply_target=_decode_target(row["reply_target_json"]),
        summary=row["summary"],
        final_message_id=row["final_message_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class NikaLedger:
    """Thread-safe SQLite WAL ledger backing NikaScheduler and CLI tools."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    async def _locked(self, fn: Callable[[], _T]) -> _T:
        def _call() -> _T:
            with self._lock:
                return fn()

        return await asyncio.to_thread(_call)

    def _insert_task_locked(self, spec: ChildTaskSpec, now: str) -> TaskRecord:
        task_id = new_id("task")
        session_id = new_id("sess")
        self._conn.execute(
            _INSERT_TASK_SQL,
            (
                task_id,
                session_id,
                spec.parent_task_id,
                spec.origin_event_id or spec.parent_task_id,
                spec.origin_call_id,
                spec.thread_key,
                spec.kind.value,
                spec.specialist.value,
                spec.depth,
                TaskStatus.QUEUED.value,
                spec.prompt,
                _encode_target(spec.reply_target),
                now,
                now,
            ),
        )
        return self._require_task_locked(task_id)

    def _bind_active_thread_locked(
        self, thread_key: str, task_id: str, now: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO threads(thread_key, active_task_id, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(thread_key) DO UPDATE SET "
            "active_task_id = excluded.active_task_id, "
            "updated_at = excluded.updated_at",
            (thread_key, task_id, now),
        )

    def _record_ingress_event_locked(
        self, envelope: IngressEnvelope, task_id: str, now: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO ingress_events("
            "event_id, source, thread_key, task_id, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                envelope.event_id,
                envelope.source.value,
                envelope.thread_key,
                task_id,
                now,
            ),
        )

    def _require_task_locked(self, task_id: str) -> TaskRecord:
        found = self._get_task_locked(task_id)
        if found is None:
            raise LookupError(f"Task not found: {task_id}")
        return found

    def _get_task_locked(self, task_id: str) -> TaskRecord | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return _row_to_task(row) if row is not None else None

    async def _query_one_task(
        self, sql: str, params: Sequence[Any] = ()
    ) -> TaskRecord | None:
        def _fetch() -> TaskRecord | None:
            row = self._conn.execute(sql, params).fetchone()
            return _row_to_task(row) if row is not None else None

        return await self._locked(_fetch)

    async def _query_tasks(
        self, sql: str, params: Sequence[Any] = ()
    ) -> tuple[TaskRecord, ...]:
        return await self._locked(
            lambda: tuple(
                _row_to_task(r)
                for r in self._conn.execute(sql, params).fetchall()
            )
        )

    async def close(self) -> None:
        """Close the underlying SQLite connection safely off the event loop."""
        await self._locked(self._conn.close)

    async def accept_ingress(
        self, envelope: IngressEnvelope
    ) -> IngressDecision:
        """Deduplicate event_id and route to active thread or create new task."""
        return await asyncio.to_thread(self._accept_ingress_sync, envelope)

    def _accept_ingress_sync(
        self, envelope: IngressEnvelope
    ) -> IngressDecision:
        now = utc_now()
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT task_id FROM ingress_events WHERE event_id = ?",
                (envelope.event_id,),
            ).fetchone()
            if existing is not None:
                return IngressDecision(
                    IngressAction.DUPLICATE,
                    self._get_task_locked(str(existing["task_id"])),
                )
            t_row = conn.execute(
                "SELECT * FROM threads WHERE thread_key = ?",
                (envelope.thread_key,),
            ).fetchone()
            active_id = t_row["active_task_id"] if t_row is not None else None
            if active_id is not None:
                return self._route_active_locked(envelope, str(active_id), now)
            specialist = SpecialistId.MAIN
            if (
                t_row is not None
                and t_row["last_specialist"]
                and envelope.source == IngressSource.FEISHU
            ):
                specialist = SpecialistId(t_row["last_specialist"])
            created = self._insert_task_locked(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id=envelope.event_id,
                    origin_call_id=None,
                    thread_key=envelope.thread_key,
                    kind=TaskKind.INGRESS,
                    specialist=specialist,
                    depth=0,
                    prompt=envelope.prompt,
                    reply_target=envelope.reply_target,
                ),
                now,
            )
            self._record_ingress_event_locked(envelope, created.task_id, now)
            self._bind_active_thread_locked(
                envelope.thread_key, created.task_id, now
            )
            return IngressDecision(IngressAction.START_NEW, created)

    def _route_active_locked(
        self,
        envelope: IngressEnvelope,
        active_id: str,
        now: str,
    ) -> IngressDecision:
        active = self._require_task_locked(active_id)
        self._record_ingress_event_locked(envelope, active.task_id, now)
        if active.status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return IngressDecision(IngressAction.STEER_ACTIVE, active)
        if active.status == TaskStatus.NEED_DECISION:
            self._conn.execute(
                "UPDATE tasks SET status = ?, report_status = NULL, "
                "updated_at = ? WHERE task_id = ?",
                (TaskStatus.QUEUED.value, now, active.task_id),
            )
            return IngressDecision(
                IngressAction.RESUME_DECISION,
                self._require_task_locked(active.task_id),
            )
        return IngressDecision(IngressAction.HOLD_BLOCKED, active)

    async def create_child_task(self, spec: ChildTaskSpec) -> TaskRecord:
        """Insert a dispatch or idempotent consult child task atomically."""
        return await asyncio.to_thread(self._create_child_sync, spec)

    def _create_child_sync(self, spec: ChildTaskSpec) -> TaskRecord:
        now = utc_now()
        with self._write_tx() as conn:
            if spec.kind == TaskKind.CONSULT:
                found = conn.execute(
                    "SELECT * FROM tasks WHERE parent_task_id = ? "
                    "AND origin_call_id = ? AND kind = 'consult'",
                    (spec.parent_task_id, spec.origin_call_id),
                ).fetchone()
                if found is not None:
                    return _row_to_task(found)
            created = self._insert_task_locked(spec, now)
            if spec.kind == TaskKind.DISPATCH:
                self._bind_active_thread_locked(
                    spec.thread_key, created.task_id, now
                )
            return created

    async def set_task_status(self, task_id: str, status: TaskStatus) -> None:
        """Transition task status and release thread lock on terminal states."""

        def _update() -> None:
            now = utc_now()
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (status.value, now, task_id),
                )
                if status in (TaskStatus.DONE, TaskStatus.FAILED):
                    conn.execute(
                        "UPDATE threads SET active_task_id = NULL, "
                        "updated_at = ? WHERE active_task_id = ?",
                        (now, task_id),
                    )

        await asyncio.to_thread(_update)

    async def record_report(
        self, task_id: str, status: ReportStatus, summary: str
    ) -> None:
        """Persist a specialist report_task / dispatch_task outcome."""

        def _update() -> None:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE tasks SET report_status = ?, summary = ?, "
                    "updated_at = ? WHERE task_id = ?",
                    (status.value, summary, utc_now(), task_id),
                )

        await asyncio.to_thread(_update)

    async def settle_delivered(
        self, task_id: str, final_message_id: str, content: str
    ) -> TaskRecord:
        """Settle a delivered task and update thread / handoff pointer atomically."""
        return await asyncio.to_thread(
            self._settle_delivered_sync, task_id, final_message_id, content
        )

    async def cancel_task_if_open(self, task_id: str) -> bool:
        """Mark an open task and its open children FAILED and release thread."""
        return await asyncio.to_thread(self._cancel_open_sync, task_id)

    def _cancel_open_sync(self, task_id: str) -> bool:
        now = utc_now()
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? "
                "WHERE (task_id = ? OR parent_task_id = ?) "
                "AND status IN ('queued', 'running', 'need_decision', 'blocked')",
                (TaskStatus.FAILED.value, now, task_id, task_id),
            )
            conn.execute(
                "UPDATE threads SET active_task_id = NULL, updated_at = ? "
                "WHERE active_task_id = ?",
                (now, task_id),
            )
            return cur.rowcount > 0

    def _insert_handoff_child_locked(self, task: TaskRecord, now: str) -> str:
        call_id = f"handoff_{task.task_id}"
        found = self._conn.execute(
            "SELECT task_id FROM tasks WHERE parent_task_id = ? "
            "AND origin_call_id = ?",
            (task.task_id, call_id),
        ).fetchone()
        if found is not None:
            return str(found["task_id"])
        child = self._insert_task_locked(
            ChildTaskSpec(
                parent_task_id=task.task_id,
                origin_event_id=task.origin_event_id or task.task_id,
                origin_call_id=call_id,
                thread_key=task.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.MAIN,
                depth=0,
                prompt=(
                    f"{task.prompt}\n\n"
                    f"[Handoff from {task.specialist.value}: {task.summary}]"
                ),
                reply_target=task.reply_target,
            ),
            now,
        )
        return child.task_id

    def _settle_delivered_sync(
        self, task_id: str, final_message_id: str, content: str
    ) -> TaskRecord:
        now = utc_now()
        with self._write_tx() as conn:
            task = self._require_task_locked(task_id)
            next_status = _SETTLE_STATUS.get(
                task.report_status, TaskStatus.DONE
            )
            conn.execute(
                "UPDATE tasks SET status = ?, summary = ?, final_message_id = ?, "
                "updated_at = ? WHERE task_id = ?",
                (
                    next_status.value,
                    content or task.summary,
                    final_message_id,
                    now,
                    task_id,
                ),
            )
            self._update_thread_on_settle_locked(task, next_status, now)
            return self._require_task_locked(task_id)

    def _update_thread_on_settle_locked(
        self,
        task: TaskRecord,
        next_status: TaskStatus,
        now: str,
    ) -> None:
        if task.kind == TaskKind.CONSULT:
            return
        if (
            next_status == TaskStatus.FAILED
            or task.report_status == ReportStatus.DISPATCHED
        ):
            self._conn.execute(
                "UPDATE threads SET active_task_id = NULL, updated_at = ? "
                "WHERE thread_key = ? AND active_task_id = ?",
                (now, task.thread_key, task.task_id),
            )
            return
        if next_status != TaskStatus.DONE:
            return
        if task.report_status == ReportStatus.HANDOFF:
            if task.specialist != SpecialistId.MAIN:
                cid = self._insert_handoff_child_locked(task, now)
                self._conn.execute(
                    "UPDATE threads SET active_task_id = ?, "
                    "last_specialist = NULL, updated_at = ? "
                    "WHERE thread_key = ? AND active_task_id = ?",
                    (cid, now, task.thread_key, task.task_id),
                )
            return
        keep_spec = (
            task.specialist.value
            if task.specialist != SpecialistId.MAIN
            else None
        )
        self._conn.execute(
            "UPDATE threads SET active_task_id = NULL, last_session_id = ?, "
            "last_specialist = ?, last_task_id = ?, updated_at = ? "
            "WHERE thread_key = ? AND active_task_id = ?",
            (
                task.session_id,
                keep_spec,
                task.task_id,
                now,
                task.thread_key,
                task.task_id,
            ),
        )

    async def get_task(self, task_id: str) -> TaskRecord | None:
        """Fetch a single task by task_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        )

    async def get_task_by_session(self, session_id: str) -> TaskRecord | None:
        """Fetch a single task by nextloop session_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ?", (session_id,)
        )

    async def get_active_task(self, thread_key: str) -> TaskRecord | None:
        """Return the currently active task for thread_key, if any."""
        return await self._query_one_task(
            "SELECT t.* FROM tasks t "
            "JOIN threads th ON th.active_task_id = t.task_id "
            "WHERE th.thread_key = ?",
            (thread_key,),
        )

    async def get_thread_last_session(self, thread_key: str) -> str | None:
        """Return the last completed session_id on thread_key for hydration."""

        def _fetch() -> str | None:
            row = self._conn.execute(
                "SELECT last_session_id FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            return (
                str(row["last_session_id"])
                if row and row["last_session_id"]
                else None
            )

        return await self._locked(_fetch)

    async def list_tasks_for_thread(
        self, thread_key: str
    ) -> tuple[TaskRecord, ...]:
        """List all tasks for thread_key ordered oldest-first."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE thread_key = ? ORDER BY created_at ASC",
            (thread_key,),
        )

    async def count_handoffs(self, origin_event_id: str) -> int:
        """Count prior specialist->main handoffs for one origin event."""

        def _count() -> int:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM tasks "
                "WHERE (origin_event_id = ? OR task_id = ?) "
                "AND report_status = 'handoff'",
                (origin_event_id, origin_event_id),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

        return await self._locked(_count)

    async def get_handoff_child(self, parent_task_id: str) -> TaskRecord | None:
        """Look up the main handoff child created for parent_task_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE parent_task_id = ? "
            "AND origin_call_id = ?",
            (parent_task_id, f"handoff_{parent_task_id}"),
        )

    async def list_open_children(
        self, parent_task_id: str
    ) -> tuple[TaskRecord, ...]:
        """List QUEUED/RUNNING children of parent_task_id."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE parent_task_id = ? "
            "AND status IN ('queued', 'running')",
            (parent_task_id,),
        )

    async def list_unfinished_tasks(self) -> tuple[TaskRecord, ...]:
        """List all QUEUED/RUNNING tasks across threads for startup recovery."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE status IN ('queued', 'running') "
            "ORDER BY created_at ASC"
        )

    async def list_settled_tasks(self) -> tuple[TaskRecord, ...]:
        """List all terminal/paused tasks for JSONL trajectory export."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE status IN "
            "('done', 'need_decision', 'blocked', 'failed') "
            "ORDER BY created_at ASC"
        )
