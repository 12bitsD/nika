"""SQLite WAL task ledger, v2 schema migration, output log, FTS5, and schedules.

Spec / Ownership:
- Owns atomic ingress dedupe, per-thread active_task_id exclusivity, child
  task idempotency (consult_peer unique index), atomic handoff creation,
  schema migrations (user_version=3), output_events, trace_search_fts,
  schedules, and usage_stats.
- Never mutates nextloop-owned internal tables (session_events/session_writers).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

from nextloop import new_id, utc_now

from .contracts import (
    IngressEnvelope,
    IngressSource,
    OutputEvent,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
    normalize_source,
    parse_specialist,
)
from .models import UsageEvent

_T = TypeVar("_T")

SCHEMA_VERSION = 3
APPROVAL_SCOPES = frozenset(
    {"git_host_push", "lark_high_risk", "host_approved", "wiki_curate"}
)

_APPROVAL_DENIAL_PATTERNS = (
    (
        re.compile(
            r"\[NEED_DECISION\] High-risk Feishu write blocked "
            r"\(command: .+\)\. Request user approval via "
            r"report_task\(status='need_decision'\) before retrying\.",
            re.DOTALL,
        ),
        "lark_high_risk",
    ),
    (
        re.compile(
            r"\[NEED_DECISION\] git_host_push to \S+ for '.+' requires "
            r"a server-side owner approval grant after need_decision "
            r"confirmation\.",
            re.DOTALL,
        ),
        "git_host_push",
    ),
    (
        re.compile(
            r"\[NEED_DECISION\] host_approved command requires explicit "
            r"owner approval before execution\."
        ),
        "host_approved",
    ),
    (
        re.compile(
            r"Unauthorized write outside '[^']+' in repo '[^']+': .+",
            re.DOTALL,
        ),
        "wiki_curate",
    ),
    (
        re.compile(
            r"Cannot overwrite '[^']+' page without explicit curate "
            r"authorization: .+",
            re.DOTALL,
        ),
        "wiki_curate",
    ),
)

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ingress_events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL CHECK (length(trim(source)) > 0),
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
    specialist        TEXT NOT NULL CHECK (length(trim(specialist)) > 0),
    depth             INTEGER NOT NULL CHECK (depth IN (0, 1)),
    status            TEXT NOT NULL CHECK (
                      status IN (
                          'queued', 'running', 'need_decision',
                          'blocked', 'interrupted', 'done', 'failed'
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
    updated_at        TEXT NOT NULL,
    pending_approval_scope TEXT NOT NULL DEFAULT '',
    live_card_id      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_consult_call_idx
    ON tasks(parent_task_id, origin_call_id) WHERE kind = 'consult';

CREATE TABLE IF NOT EXISTS threads (
    thread_key      TEXT PRIMARY KEY,
    source          TEXT NOT NULL DEFAULT 'feishu',
    workspace       TEXT,
    active_task_id  TEXT UNIQUE,
    last_session_id TEXT,
    last_specialist TEXT,
    last_task_id    TEXT,
    archived_at     TEXT,
    dreamed_at      TEXT,
    exported_at     TEXT,
    purged_at       TEXT,
    last_output_seq INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS trace_search_fts USING fts5(
    session_id UNINDEXED,
    thread_key UNINDEXED,
    source UNINDEXED,
    specialist UNINDEXED,
    occurred_at UNINDEXED,
    content
);

CREATE TABLE IF NOT EXISTS output_events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_key   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    specialist   TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS output_events_thread_seq_idx
    ON output_events(thread_key, seq);

CREATE TABLE IF NOT EXISTS schedules (
    schedule_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('once', 'cron')),
    expr          TEXT NOT NULL,
    prompt        TEXT NOT NULL,
    target_source TEXT NOT NULL DEFAULT 'feishu_dm',
    enabled       INTEGER NOT NULL DEFAULT 1,
    last_run_at   TEXT,
    next_run_at   TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_stats (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    day_utc       TEXT NOT NULL,
    specialist    TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    model_id      TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd  REAL NOT NULL DEFAULT 0.0,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_stats_day_idx
    ON usage_stats(day_utc, specialist);
"""

_MIGRATE_V2_SQL = """
CREATE TABLE ingress_events_v2 (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL CHECK (length(trim(source)) > 0),
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    received_at TEXT NOT NULL
);
INSERT INTO ingress_events_v2(
    event_id, source, thread_key, task_id, received_at
)
SELECT event_id, source, thread_key, task_id, received_at FROM ingress_events;
DROP TABLE ingress_events;
ALTER TABLE ingress_events_v2 RENAME TO ingress_events;

CREATE TABLE tasks_v2 (
    task_id           TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL UNIQUE,
    parent_task_id    TEXT,
    origin_event_id   TEXT,
    origin_call_id    TEXT,
    thread_key        TEXT NOT NULL,
    kind              TEXT NOT NULL
                      CHECK (kind IN ('ingress', 'dispatch', 'consult')),
    specialist        TEXT NOT NULL CHECK (length(trim(specialist)) > 0),
    depth             INTEGER NOT NULL CHECK (depth IN (0, 1)),
    status            TEXT NOT NULL CHECK (
                      status IN (
                          'queued', 'running', 'need_decision',
                          'blocked', 'interrupted', 'done', 'failed'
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
INSERT INTO tasks_v2(
    task_id, session_id, parent_task_id, origin_event_id, origin_call_id,
    thread_key, kind, specialist, depth, status, report_status, prompt,
    reply_target_json, summary, final_message_id, created_at, updated_at
)
SELECT task_id, session_id, parent_task_id, origin_event_id, origin_call_id,
       thread_key, kind, specialist, depth, status, report_status, prompt,
       reply_target_json, summary, final_message_id, created_at, updated_at
FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v2 RENAME TO tasks;
CREATE UNIQUE INDEX IF NOT EXISTS tasks_consult_call_idx
    ON tasks(parent_task_id, origin_call_id) WHERE kind = 'consult';

CREATE TABLE threads_v2 (
    thread_key      TEXT PRIMARY KEY,
    source          TEXT NOT NULL DEFAULT 'feishu',
    workspace       TEXT,
    active_task_id  TEXT UNIQUE,
    last_session_id TEXT,
    last_specialist TEXT,
    last_task_id    TEXT,
    archived_at     TEXT,
    dreamed_at      TEXT,
    exported_at     TEXT,
    purged_at       TEXT,
    last_output_seq INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);
INSERT INTO threads_v2(
    thread_key, source, workspace, active_task_id, last_session_id,
    last_specialist, last_task_id, archived_at, dreamed_at, exported_at,
    purged_at, last_output_seq, updated_at
)
SELECT thread_key,
       CASE
           WHEN thread_key LIKE 'pocket:%' THEN 'pocket'
           WHEN thread_key LIKE 'feishu:comment:%' THEN 'feishu_comment'
           WHEN thread_key LIKE 'feishu:thread:%' THEN 'feishu_thread'
           WHEN thread_key LIKE 'feishu:dm:%' THEN 'feishu_dm'
           ELSE 'feishu'
       END,
       NULL, active_task_id, last_session_id, last_specialist, last_task_id,
       NULL, NULL, NULL, NULL, 0, updated_at
FROM threads;
DROP TABLE threads;
ALTER TABLE threads_v2 RENAME TO threads;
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
    specialist: SpecialistId | str
    depth: int
    status: TaskStatus
    report_status: ReportStatus | None
    prompt: str
    reply_target: ReplyTarget | None
    summary: str | None
    final_message_id: str | None
    created_at: str
    updated_at: str
    pending_approval_scope: str = ""
    live_card_id: str | None = None


@dataclass(frozen=True)
class ThreadRecord:
    """Immutable snapshot of one row in the threads table."""

    thread_key: str
    source: str
    workspace: str | None
    active_task_id: str | None
    last_session_id: str | None
    last_specialist: str | None
    last_task_id: str | None
    archived_at: str | None
    dreamed_at: str | None
    exported_at: str | None
    purged_at: str | None
    last_output_seq: int
    updated_at: str


@dataclass(frozen=True)
class ScheduleRecord:
    """Immutable snapshot of one row in the local schedules table."""

    schedule_id: str
    kind: str
    expr: str
    prompt: str
    target_source: str
    enabled: bool
    last_run_at: str | None
    next_run_at: str
    created_at: str


@dataclass(frozen=True)
class TraceHit:
    """One search hit from Nika's independent FTS5 trace index."""

    session_id: str
    thread_key: str
    source: str
    specialist: str
    occurred_at: str
    snippet: str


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
    specialist: SpecialistId | str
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
            "chat_id": target.chat_id,
            "root_message_id": target.root_message_id,
            "thread_id": target.thread_id,
            "card_id": target.card_id,
            "doc_token": target.doc_token,
            "comment_id": target.comment_id,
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
        chat_id=str(data.get("chat_id", "")),
        root_message_id=str(data.get("root_message_id", "")),
        thread_id=str(data.get("thread_id", "")),
        card_id=str(data.get("card_id", "")),
        doc_token=str(data.get("doc_token", "")),
        comment_id=str(data.get("comment_id", "")),
        metadata=dict(data.get("metadata") or {}),
    )


def _validated_approval_scope(scope: str) -> str:
    normalized = scope.strip()
    if normalized and normalized not in APPROVAL_SCOPES:
        raise ValueError(f"Unsupported approval scope: {normalized}")
    return normalized


def _approval_scope_from_text(text: str) -> str:
    denial = text.strip()
    return next(
        (
            scope
            for pattern, scope in _APPROVAL_DENIAL_PATTERNS
            if pattern.fullmatch(denial)
        ),
        "",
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
        specialist=parse_specialist(str(row["specialist"])),
        depth=int(row["depth"]),
        status=TaskStatus(row["status"]),
        report_status=ReportStatus(rep) if rep is not None else None,
        prompt=str(row["prompt"]),
        reply_target=_decode_target(row["reply_target_json"]),
        summary=row["summary"],
        final_message_id=row["final_message_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        pending_approval_scope=str(row["pending_approval_scope"] or ""),
        live_card_id=row["live_card_id"],
    )


def _row_to_thread(row: sqlite3.Row) -> ThreadRecord:
    return ThreadRecord(
        thread_key=str(row["thread_key"]),
        source=str(row["source"]),
        workspace=row["workspace"],
        active_task_id=row["active_task_id"],
        last_session_id=row["last_session_id"],
        last_specialist=row["last_specialist"],
        last_task_id=row["last_task_id"],
        archived_at=row["archived_at"],
        dreamed_at=row["dreamed_at"],
        exported_at=row["exported_at"],
        purged_at=row["purged_at"],
        last_output_seq=int(row["last_output_seq"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_output(row: sqlite3.Row) -> OutputEvent:
    kind: OutputEventKind = row["kind"]
    return OutputEvent(
        seq=int(row["seq"]),
        thread_key=str(row["thread_key"]),
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        specialist=str(row["specialist"]),
        kind=kind,
        payload=json.loads(str(row["payload_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
    return ScheduleRecord(
        schedule_id=str(row["schedule_id"]),
        kind=str(row["kind"]),
        expr=str(row["expr"]),
        prompt=str(row["prompt"]),
        target_source=str(row["target_source"]),
        enabled=bool(row["enabled"]),
        last_run_at=row["last_run_at"],
        next_run_at=str(row["next_run_at"]),
        created_at=str(row["created_at"]),
    )


def _is_feishu_source(source: str) -> bool:
    return source == IngressSource.FEISHU.value or source.startswith("feishu_")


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
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._init_or_migrate_locked()
            self._secure_db_files()

    def _secure_db_files(self) -> None:
        if str(self.path) == ":memory:":
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{self.path}{suffix}")
            with suppress(FileNotFoundError):
                candidate.chmod(0o600)

    def _run_migration_statements(self, statements: Sequence[str]) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                cleaned = statement.strip()
                if cleaned:
                    self._conn.execute(cleaned)
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _migrate_v3_locked(self) -> None:
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        statements: list[str] = []
        if "pending_approval_scope" not in columns:
            statements.append(
                "ALTER TABLE tasks ADD COLUMN "
                "pending_approval_scope TEXT NOT NULL DEFAULT ''"
            )
        if "live_card_id" not in columns:
            statements.append("ALTER TABLE tasks ADD COLUMN live_card_id TEXT")
        self._run_migration_statements(statements)

    def _secure_db_files_after_commit(self) -> None:
        try:
            self._secure_db_files()
        except OSError as exc:
            logger.warning("Post-commit database chmod failed: %s", exc)

    def _init_or_migrate_locked(self) -> None:
        ver_row = self._conn.execute("PRAGMA user_version").fetchone()
        version = int(ver_row[0]) if ver_row is not None else 0
        has_legacy = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='tasks'"
            ).fetchone()
            is not None
        )
        if version < 2 and has_legacy:
            self._run_migration_statements(
                _MIGRATE_V2_SQL.strip().split(";")
            )
        if version < 3 and has_legacy:
            self._migrate_v3_locked()
        self._conn.executescript(SCHEMA_SQL)
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
            self._secure_db_files_after_commit()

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
                str(spec.specialist),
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
        self,
        thread_key: str,
        task_id: str,
        now: str,
        *,
        source: str | None = None,
        workspace: str | None = None,
    ) -> None:
        src = source or "feishu"
        self._conn.execute(
            "INSERT INTO threads("
            "thread_key, source, workspace, active_task_id, updated_at"
            ") VALUES (?, ?, ?, ?, ?) ON CONFLICT(thread_key) DO UPDATE SET "
            "active_task_id = excluded.active_task_id, "
            "workspace = COALESCE(excluded.workspace, threads.workspace), "
            "archived_at = NULL, "
            "dreamed_at = NULL, "
            "exported_at = NULL, "
            "purged_at = NULL, "
            "updated_at = excluded.updated_at",
            (thread_key, src, workspace, task_id, now),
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
                normalize_source(envelope.source),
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

        def _close() -> None:
            self._secure_db_files()
            self._conn.close()

        await self._locked(_close)

    async def accept_ingress(
        self, envelope: IngressEnvelope
    ) -> IngressDecision:
        """Deduplicate event_id and route to active thread or create new task."""
        return await asyncio.to_thread(self._accept_ingress_sync, envelope)

    def _resolve_initial_specialist(
        self, envelope: IngressEnvelope, t_row: sqlite3.Row | None, src: str
    ) -> SpecialistId | str:
        if envelope.requested_specialist:
            return parse_specialist(envelope.requested_specialist)
        if (
            t_row is not None
            and t_row["last_specialist"]
            and (_is_feishu_source(src) or src == IngressSource.WEB.value)
        ):
            return parse_specialist(str(t_row["last_specialist"]))
        return SpecialistId.MAIN

    def _accept_ingress_sync(
        self, envelope: IngressEnvelope
    ) -> IngressDecision:
        now = utc_now()
        src = normalize_source(envelope.source)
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
            specialist = self._resolve_initial_specialist(envelope, t_row, src)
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
                envelope.thread_key,
                created.task_id,
                now,
                source=src,
                workspace=envelope.requested_workspace,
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
                "pending_approval_scope = '', updated_at = ? WHERE task_id = ?",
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

    async def set_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        approval_scope: str | None = None,
    ) -> None:
        """Transition task status and release thread lock on terminal states."""

        def _update() -> None:
            now = utc_now()
            with self._write_tx() as conn:
                task = self._require_task_locked(task_id)
                scope = task.pending_approval_scope
                if (
                    status == TaskStatus.NEED_DECISION
                    and approval_scope is not None
                ):
                    scope = _validated_approval_scope(approval_scope)
                conn.execute(
                    "UPDATE tasks SET status = ?, "
                    "pending_approval_scope = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (status.value, scope, now, task_id),
                )
                if status == TaskStatus.INTERRUPTED:
                    conn.execute(
                        "UPDATE threads SET active_task_id = NULL, "
                        "last_session_id = COALESCE("
                        "(SELECT session_id FROM tasks WHERE task_id = ?), "
                        "last_session_id), last_task_id = ?, updated_at = ? "
                        "WHERE active_task_id = ?",
                        (task_id, task_id, now, task_id),
                    )
                elif status in (TaskStatus.DONE, TaskStatus.FAILED):
                    conn.execute(
                        "UPDATE threads SET active_task_id = NULL, "
                        "updated_at = ? WHERE active_task_id = ?",
                        (now, task_id),
                    )

        await asyncio.to_thread(_update)

    async def record_report(
        self,
        task_id: str,
        status: ReportStatus,
        summary: str,
        *,
        approval_scope: str | None = None,
    ) -> None:
        """Persist a specialist report_task / dispatch_task outcome."""

        def _update() -> None:
            with self._write_tx() as conn:
                task = self._require_task_locked(task_id)
                scope = task.pending_approval_scope
                if status == ReportStatus.NEED_DECISION:
                    scope = _validated_approval_scope(
                        approval_scope
                        if approval_scope is not None
                        else _approval_scope_from_text(summary)
                    )
                conn.execute(
                    "UPDATE tasks SET report_status = ?, summary = ?, "
                    "pending_approval_scope = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (status.value, summary, scope, utc_now(), task_id),
                )

        await asyncio.to_thread(_update)

    async def set_pending_approval_scope(
        self, task_id: str, scope: str
    ) -> None:
        """Set the exact operation scope required by a pending decision."""
        normalized = _validated_approval_scope(scope)

        def _update() -> None:
            with self._write_tx() as conn:
                task = self._require_task_locked(task_id)
                if task.status != TaskStatus.NEED_DECISION:
                    raise ValueError("Approval scope requires NEED_DECISION")
                conn.execute(
                    "UPDATE tasks SET pending_approval_scope = ?, "
                    "updated_at = ? WHERE task_id = ?",
                    (normalized, utc_now(), task_id),
                )

        await asyncio.to_thread(_update)

    async def set_live_card_id(self, task_id: str, card_id: str) -> None:
        """Persist the active Feishu card used for delivery and recovery."""
        normalized = card_id.strip()
        if not normalized:
            raise ValueError("card_id must be non-empty")

        def _update() -> None:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE tasks SET live_card_id = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (normalized, utc_now(), task_id),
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
                    f"[Handoff from {task.specialist}: {task.summary}]"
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
            str(task.specialist)
            if task.specialist != SpecialistId.MAIN
            else None
        )
        auto_archive = now if task.thread_key.startswith("pocket:") else None
        self._conn.execute(
            "UPDATE threads SET active_task_id = NULL, last_session_id = ?, "
            "last_specialist = ?, last_task_id = ?, "
            "archived_at = COALESCE(?, archived_at), updated_at = ? "
            "WHERE thread_key = ? AND active_task_id = ?",
            (
                task.session_id,
                keep_spec,
                task.task_id,
                auto_archive,
                now,
                task.thread_key,
                task.task_id,
            ),
        )

    async def append_output_event(
        self,
        *,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        kind: OutputEventKind,
        payload: Mapping[str, Any],
    ) -> OutputEvent:
        """Persist one OutputEvent and advance threads.last_output_seq."""

        def _insert() -> OutputEvent:
            now = utc_now()
            raw_payload = json.dumps(dict(payload), ensure_ascii=False)
            with self._write_tx() as conn:
                cur = conn.execute(
                    "INSERT INTO output_events("
                    "thread_key, task_id, session_id, specialist, "
                    "kind, payload_json, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        thread_key,
                        task_id,
                        session_id,
                        specialist,
                        kind,
                        raw_payload,
                        now,
                    ),
                )
                seq = int(cur.lastrowid or 0)
                conn.execute(
                    "UPDATE threads SET last_output_seq = ?, updated_at = ? "
                    "WHERE thread_key = ?",
                    (seq, now, thread_key),
                )
            return OutputEvent(
                seq=seq,
                thread_key=thread_key,
                task_id=task_id,
                session_id=session_id,
                specialist=specialist,
                kind=kind,
                payload=payload,
                created_at=now,
            )

        return await asyncio.to_thread(_insert)

    async def list_output_events(
        self, thread_key: str, *, after_seq: int = 0, limit: int = 200
    ) -> tuple[OutputEvent, ...]:
        """Read ordered output events strictly after after_seq for SSE resume."""
        return await self._locked(
            lambda: tuple(
                _row_to_output(r)
                for r in self._conn.execute(
                    "SELECT * FROM output_events "
                    "WHERE thread_key = ? AND seq > ? "
                    "ORDER BY seq ASC LIMIT ?",
                    (thread_key, after_seq, limit),
                ).fetchall()
            )
        )

    async def record_usage(self, event: UsageEvent) -> float:
        """Insert one usage_stats row and return cumulative daily USD total."""

        def _insert() -> float:
            now = utc_now()
            day = now[:10]
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO usage_stats("
                    "day_utc, specialist, provider_name, model_id, "
                    "input_tokens, output_tokens, cached_tokens, "
                    "est_cost_usd, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        day,
                        event.specialist,
                        event.provider_name,
                        event.model_id,
                        event.input_tokens,
                        event.output_tokens,
                        event.cached_tokens,
                        event.est_cost_usd,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT COALESCE(SUM(est_cost_usd), 0.0) AS total "
                    "FROM usage_stats WHERE day_utc = ?",
                    (day,),
                ).fetchone()
                return float(row["total"]) if row is not None else 0.0

        return await asyncio.to_thread(_insert)

    async def daily_usage_summary(self, day_utc: str) -> dict[str, Any]:
        """Return token & estimated cost totals for one UTC day."""

        def _fetch() -> dict[str, Any]:
            row = self._conn.execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(input_tokens), 0) AS inp, "
                "COALESCE(SUM(output_tokens), 0) AS outp, "
                "COALESCE(SUM(cached_tokens), 0) AS cached, "
                "COALESCE(SUM(est_cost_usd), 0.0) AS usd "
                "FROM usage_stats WHERE day_utc = ?",
                (day_utc,),
            ).fetchone()
            if row is None:
                return {
                    "day_utc": day_utc,
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "est_cost_usd": 0.0,
                }
            return {
                "day_utc": day_utc,
                "calls": int(row["calls"]),
                "input_tokens": int(row["inp"]),
                "output_tokens": int(row["outp"]),
                "cached_tokens": int(row["cached"]),
                "est_cost_usd": round(float(row["usd"]), 6),
            }

        return await self._locked(_fetch)

    async def latest_dreamed_at(self) -> str | None:
        """Return the newest Dreaming timestamp across all threads."""

        def _fetch() -> str | None:
            row = self._conn.execute(
                "SELECT MAX(dreamed_at) AS latest FROM threads "
                "WHERE dreamed_at IS NOT NULL"
            ).fetchone()
            return str(row["latest"]) if row and row["latest"] else None

        return await self._locked(_fetch)

    async def _set_thread_stamp(self, thread_key: str, column: str) -> bool:
        def _upd() -> bool:
            now = utc_now()
            with self._write_tx() as conn:
                cur = conn.execute(
                    f"UPDATE threads SET {column} = ?, updated_at = ? "
                    "WHERE thread_key = ?",
                    (now, now, thread_key),
                )
                return cur.rowcount > 0

        return await asyncio.to_thread(_upd)

    async def archive_thread(self, thread_key: str) -> bool:
        """Mark a thread archived (UI-hidden; not physically purged)."""
        return await self._set_thread_stamp(thread_key, "archived_at")

    async def mark_thread_dreamed(self, thread_key: str) -> bool:
        """Record that Dreaming has digested this thread."""
        return await self._set_thread_stamp(thread_key, "dreamed_at")

    async def mark_thread_exported(self, thread_key: str) -> bool:
        """Record that RSI trajectory export has captured this thread."""
        return await self._set_thread_stamp(thread_key, "exported_at")

    async def mark_thread_purged(self, thread_key: str) -> bool:
        """Record that Stage-2 physical purge completed for this thread."""
        return await self._set_thread_stamp(thread_key, "purged_at")

    async def list_ingress_attachment_keys(
        self, thread_key: str
    ) -> tuple[str, ...]:
        """Return Feishu message IDs used as ingress attachment directories."""
        return await self._locked(
            lambda: tuple(
                str(row["event_id"])[len("feishu:") :]
                for row in self._conn.execute(
                    "SELECT event_id FROM ingress_events WHERE thread_key = ? "
                    "AND event_id LIKE 'feishu:%'",
                    (thread_key,),
                ).fetchall()
                if str(row["event_id"])[len("feishu:") :].strip()
            )
        )

    async def delete_thread_search_and_events(
        self, thread_key: str, session_ids: Sequence[str]
    ) -> None:
        """Delete Nika-owned FTS5 rows and output_events for a purged thread."""

        def _delete() -> None:
            with self._write_tx() as conn:
                conn.execute(
                    "DELETE FROM output_events WHERE thread_key = ?",
                    (thread_key,),
                )
                conn.execute(
                    "DELETE FROM trace_search_fts WHERE thread_key = ?",
                    (thread_key,),
                )
                for sid in session_ids:
                    conn.execute(
                        "DELETE FROM trace_search_fts WHERE session_id = ?",
                        (sid,),
                    )

        await asyncio.to_thread(_delete)

    async def list_undreamed_threads(
        self, *, limit: int | None = 50
    ) -> tuple[ThreadRecord, ...]:
        """Return settled threads not yet digested by Dreaming."""

        def _fetch() -> tuple[ThreadRecord, ...]:
            sql = (
                "SELECT * FROM threads "
                "WHERE dreamed_at IS NULL "
                "AND purged_at IS NULL "
                "AND active_task_id IS NULL "
                "AND last_session_id IS NOT NULL "
                "ORDER BY updated_at ASC"
            )
            params: tuple[object, ...] = ()
            if limit is not None:
                sql += " LIMIT ?"
                params = (limit,)
            return tuple(
                _row_to_thread(row)
                for row in self._conn.execute(sql, params).fetchall()
            )

        return await self._locked(_fetch)

    async def list_purgeable_threads(
        self, *, retention_days: int = 30
    ) -> tuple[ThreadRecord, ...]:
        """Return archived+dreamed threads that are exported or past retention."""
        return await self._locked(
            lambda: tuple(
                _row_to_thread(r)
                for r in self._conn.execute(
                    "SELECT * FROM threads "
                    "WHERE archived_at IS NOT NULL "
                    "AND dreamed_at IS NOT NULL "
                    "AND purged_at IS NULL "
                    "AND active_task_id IS NULL "
                    "AND (exported_at IS NOT NULL "
                    "OR (julianday('now') - julianday(archived_at)) >= ?)",
                    (float(retention_days),),
                ).fetchall()
            )
        )

    async def list_threads(
        self,
        *,
        source: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> tuple[ThreadRecord, ...]:
        """List threads newest-first with optional source and archive filters."""
        clauses: list[str] = ["purged_at IS NULL"]
        params: list[Any] = []
        if source:
            clauses.append("source = ?")
            params.append(normalize_source(source))
        if not include_archived:
            clauses.append("archived_at IS NULL")
        params.append(limit)
        sql = (
            f"SELECT * FROM threads WHERE {' AND '.join(clauses)} "
            "ORDER BY updated_at DESC LIMIT ?"
        )
        return await self._locked(
            lambda: tuple(
                _row_to_thread(r)
                for r in self._conn.execute(sql, params).fetchall()
            )
        )

    async def upsert_trace_fts(
        self,
        *,
        session_id: str,
        thread_key: str,
        source: str,
        specialist: str,
        content: str,
    ) -> None:
        """Index searchable trace text into Nika's independent FTS5 table."""

        def _write() -> None:
            with self._write_tx() as conn:
                conn.execute(
                    "DELETE FROM trace_search_fts WHERE session_id = ?",
                    (session_id,),
                )
                conn.execute(
                    "INSERT INTO trace_search_fts("
                    "session_id, thread_key, source, specialist, "
                    "occurred_at, content"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        thread_key,
                        source,
                        specialist,
                        utc_now(),
                        content,
                    ),
                )

        await asyncio.to_thread(_write)

    async def search_trace_fts(
        self, query: str, *, source: str | None = None, limit: int = 10
    ) -> tuple[TraceHit, ...]:
        """Full-text search across Nika's independent trace_search_fts index."""
        escaped = (token.replace('"', '""') for token in query.split())
        safe_query = " ".join(f'"{token}"' for token in escaped)
        if not safe_query:
            return ()

        def _search() -> tuple[TraceHit, ...]:
            sql = (
                "SELECT session_id, thread_key, source, specialist, "
                "occurred_at, snippet(trace_search_fts, 5, '[', ']', '...', 18) "
                "AS snip FROM trace_search_fts WHERE trace_search_fts MATCH ?"
            )
            params: list[Any] = [safe_query]
            if source:
                sql += " AND source = ?"
                params.append(normalize_source(source))
            sql += " ORDER BY rank LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return tuple(
                TraceHit(
                    session_id=str(r["session_id"]),
                    thread_key=str(r["thread_key"]),
                    source=str(r["source"]),
                    specialist=str(r["specialist"]),
                    occurred_at=str(r["occurred_at"]),
                    snippet=str(r["snip"]),
                )
                for r in rows
            )

        return await self._locked(_search)

    async def create_schedule(
        self,
        *,
        kind: str,
        expr: str,
        prompt: str,
        next_run_at: str,
        target_source: str = "feishu_dm",
    ) -> ScheduleRecord:
        """Insert a local once/cron reminder or inspection schedule."""

        def _insert() -> ScheduleRecord:
            sid = new_id("sched")
            now = utc_now()
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO schedules("
                    "schedule_id, kind, expr, prompt, target_source, "
                    "enabled, last_run_at, next_run_at, created_at"
                    ") VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?)",
                    (sid, kind, expr, prompt, target_source, next_run_at, now),
                )
                row = conn.execute(
                    "SELECT * FROM schedules WHERE schedule_id = ?", (sid,)
                ).fetchone()
                assert row is not None
                return _row_to_schedule(row)

        return await asyncio.to_thread(_insert)

    async def list_due_schedules(
        self, now_iso: str
    ) -> tuple[ScheduleRecord, ...]:
        """Return enabled schedules whose next_run_at <= now_iso (Catch-up safe)."""
        return await self._locked(
            lambda: tuple(
                _row_to_schedule(r)
                for r in self._conn.execute(
                    "SELECT * FROM schedules "
                    "WHERE enabled = 1 AND next_run_at <= ? "
                    "ORDER BY next_run_at ASC",
                    (now_iso,),
                ).fetchall()
            )
        )

    async def list_schedules(
        self, *, include_disabled: bool = False
    ) -> tuple[ScheduleRecord, ...]:
        """List configured local schedules ordered by next_run_at."""
        sql = (
            "SELECT * FROM schedules ORDER BY next_run_at ASC"
            if include_disabled
            else "SELECT * FROM schedules WHERE enabled = 1 "
            "ORDER BY next_run_at ASC"
        )
        return await self._locked(
            lambda: tuple(
                _row_to_schedule(r)
                for r in self._conn.execute(sql).fetchall()
            )
        )

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a local schedule by schedule_id."""

        def _del() -> bool:
            with self._write_tx() as conn:
                cur = conn.execute(
                    "DELETE FROM schedules WHERE schedule_id = ?",
                    (schedule_id,),
                )
                return cur.rowcount > 0

        return await asyncio.to_thread(_del)

    async def advance_schedule(
        self,
        schedule_id: str,
        *,
        last_run_at: str,
        next_run_at: str,
        enabled: bool,
    ) -> bool:
        """Advance last_run_at/next_run_at (or disable once-schedules) atomically."""

        def _upd() -> bool:
            with self._write_tx() as conn:
                cur = conn.execute(
                    "UPDATE schedules SET last_run_at = ?, next_run_at = ?, "
                    "enabled = ? WHERE schedule_id = ?",
                    (
                        last_run_at,
                        next_run_at,
                        1 if enabled else 0,
                        schedule_id,
                    ),
                )
                return cur.rowcount > 0

        return await asyncio.to_thread(_upd)

    async def get_latest_interrupted_task(
        self, thread_key: str
    ) -> TaskRecord | None:
        """Fetch the newest INTERRUPTED task on thread_key for 1-click resume."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE thread_key = ? "
            "AND status = 'interrupted' ORDER BY updated_at DESC LIMIT 1",
            (thread_key,),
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

    async def get_thread(self, thread_key: str) -> ThreadRecord | None:
        """Fetch a single thread by thread_key."""

        def _fetch() -> ThreadRecord | None:
            row = self._conn.execute(
                "SELECT * FROM threads WHERE thread_key = ?", (thread_key,)
            ).fetchone()
            return _row_to_thread(row) if row is not None else None

        return await self._locked(_fetch)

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
            "('done', 'need_decision', 'blocked', 'interrupted', 'failed') "
            "ORDER BY created_at ASC"
        )
