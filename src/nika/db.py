"""SQLite WAL task ledger, v2 schema migration, output log, FTS5, and schedules.

Spec / Ownership:
- Owns atomic ingress dedupe, per-thread active_task_id exclusivity, child
  task idempotency (consult_peer unique index), atomic handoff creation,
  schema migrations (user_version=7), output_events, trace_search_fts,
  schedules, and usage_stats.
- Never mutates nextloop-owned internal tables (session_events/session_writers).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from nextloop import new_id, utc_now

from .contracts import (
    IngressEnvelope,
    IngressSource,
    OutputEvent,
    OutputEventKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
    normalize_source,
    parse_specialist,
)
from .ledger_records import (
    APPROVAL_SCOPES as APPROVAL_SCOPES,
)
from .ledger_records import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from .ledger_records import (
    ChildTaskSpec as ChildTaskSpec,
)
from .ledger_records import (
    IngressAction as IngressAction,
)
from .ledger_records import (
    IngressDecision as IngressDecision,
)
from .ledger_records import (
    ScheduleRecord as ScheduleRecord,
)
from .ledger_records import (
    SettlePolicy as SettlePolicy,
)
from .ledger_records import (
    TaskRecord as TaskRecord,
)
from .ledger_records import (
    ThreadGroupRecord as ThreadGroupRecord,
)
from .ledger_records import (
    ThreadRecord as ThreadRecord,
)
from .ledger_records import (
    ThreadTitleMatch as ThreadTitleMatch,
)
from .ledger_records import (
    TraceHit as TraceHit,
)
from .ledger_records import (
    _approval_scope_from_text,
    _decode_target,
    _encode_target,
    _row_to_output,
    _row_to_schedule,
    _row_to_task,
    _row_to_thread,
    _row_to_thread_group,
    _validated_approval_scope,
    auto_title_from_prompt,
    display_thread_title,
    normalize_custom_title,
    normalize_group_name,
)
from .models import UsageEvent

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

_TASKS_COLUMNS = (
    "task_id, session_id, parent_task_id, origin_event_id, origin_call_id, "
    "thread_key, kind, specialist, depth, status, report_status, prompt, "
    "reply_target_json, summary, final_message_id, created_at, updated_at, "
    "pending_approval_scope, live_card_id, handoff_target"
)

_TASKS_TABLE_BODY = """(
    task_id           TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL,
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
    live_card_id      TEXT,
    handoff_target    TEXT NOT NULL DEFAULT '',
    async_wait        INTEGER NOT NULL DEFAULT 0,
    reply_delivered_at TEXT,
    watch_id        TEXT,
    plan_taint      INTEGER NOT NULL DEFAULT 0,
    plan_json       TEXT NOT NULL DEFAULT ''
)"""

_THREAD_GROUPS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS thread_groups (
    group_id   TEXT PRIMARY KEY,
    name       TEXT NOT NULL CHECK (
        length(trim(name)) > 0 AND length(name) <= 20
    ),
    sort_order INTEGER NOT NULL DEFAULT 0,
    collapsed  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

_THREAD_GROUP_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS threads_group_idx "
    "ON threads(group_id, sort_order DESC, updated_at DESC) "
    "WHERE purged_at IS NULL",
    "CREATE INDEX IF NOT EXISTS threads_active_updated_idx "
    "ON threads(updated_at DESC) WHERE purged_at IS NULL",
)

SCHEMA_SQL = f"""
{_THREAD_GROUPS_TABLE_SQL}
CREATE TABLE IF NOT EXISTS ingress_events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL CHECK (length(trim(source)) > 0),
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ingress_events_thread_idx
    ON ingress_events(thread_key);

CREATE TABLE IF NOT EXISTS tasks {_TASKS_TABLE_BODY};
CREATE UNIQUE INDEX IF NOT EXISTS tasks_consult_call_idx
    ON tasks(parent_task_id, origin_call_id) WHERE kind = 'consult';
CREATE INDEX IF NOT EXISTS tasks_session_idx ON tasks(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_running_session_idx
    ON tasks(session_id) WHERE status = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS tasks_running_specialist_idx
    ON tasks(specialist) WHERE status = 'running'
    AND kind != 'consult' AND specialist != 'main';
CREATE INDEX IF NOT EXISTS tasks_status_created_idx
    ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS tasks_thread_created_idx
    ON tasks(thread_key, created_at);
CREATE INDEX IF NOT EXISTS tasks_parent_call_idx
    ON tasks(parent_task_id, origin_call_id);
CREATE INDEX IF NOT EXISTS tasks_origin_event_idx
    ON tasks(origin_event_id);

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
    updated_at      TEXT NOT NULL,
    focus_specialist TEXT NOT NULL DEFAULT 'main',
    custom_title    TEXT NOT NULL DEFAULT '',
    execution_mode  TEXT NOT NULL DEFAULT 'normal' CHECK (execution_mode IN ('normal','plan')),
    group_id        TEXT REFERENCES thread_groups(group_id) ON DELETE SET NULL,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    forked_from_thread_key TEXT,
    forked_from_task_id TEXT,
    fork_request_id TEXT
);
CREATE INDEX IF NOT EXISTS tasks_thread_specialist_idx
    ON tasks(thread_key, specialist) WHERE kind != 'consult';
CREATE INDEX IF NOT EXISTS tasks_card_agent_latest_idx
    ON tasks(thread_key, specialist, created_at)
    WHERE kind != 'consult';
CREATE INDEX IF NOT EXISTS tasks_specialist_queue_idx
    ON tasks(specialist, status, kind, created_at);
CREATE INDEX IF NOT EXISTS tasks_session_nonconsult_idx
    ON tasks(session_id, created_at)
    WHERE kind != 'consult';
CREATE INDEX IF NOT EXISTS tasks_async_unwoken_idx
    ON tasks(updated_at DESC)
    WHERE async_wait = 1 AND kind = 'dispatch'
    AND reply_delivered_at IS NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS trace_search_fts USING fts5(
    task_id UNINDEXED,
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
CREATE INDEX IF NOT EXISTS output_events_thread_task_seq_idx
    ON output_events(thread_key, task_id, seq);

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
CREATE INDEX IF NOT EXISTS schedules_due_idx
    ON schedules(enabled, next_run_at);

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
    created_at    TEXT NOT NULL,
    watch_id      TEXT
);
CREATE INDEX IF NOT EXISTS usage_stats_day_idx
    ON usage_stats(day_utc, specialist);
CREATE INDEX IF NOT EXISTS threads_group_idx
    ON threads(group_id, sort_order DESC, updated_at DESC) WHERE purged_at IS NULL;
CREATE INDEX IF NOT EXISTS threads_active_updated_idx
    ON threads(updated_at DESC) WHERE purged_at IS NULL;

CREATE TABLE IF NOT EXISTS watches (
    watch_id       TEXT PRIMARY KEY,
    owner_thread_key TEXT NOT NULL,
    name           TEXT NOT NULL,
    goal           TEXT NOT NULL,
    step_prompt    TEXT NOT NULL,
    wake_spec_json TEXT NOT NULL,
    match_expr     TEXT NOT NULL DEFAULT 'true',
    until_expr     TEXT NOT NULL DEFAULT 'false',
    check_spec_json TEXT NOT NULL DEFAULT '{{}}',
    autonomy       TEXT NOT NULL DEFAULT 'read_only' CHECK (autonomy IN ('read_only','pr_only','full')),
    cursor_json    TEXT NOT NULL DEFAULT '{{}}',
    work_keys_json TEXT NOT NULL DEFAULT '{{}}',
    standing_notes_json TEXT NOT NULL DEFAULT '[]',
    state          TEXT NOT NULL CHECK (state IN ('planning','sleeping','waiting_event','active','need_decision','paused','done','failed')),
    next_check_at  TEXT,
    lease_task_id  TEXT,
    lease_until    TEXT,
    dirty          INTEGER NOT NULL DEFAULT 0,
    wake_reason_json TEXT NOT NULL DEFAULT '[]',
    last_receipt_json TEXT NOT NULL DEFAULT '{{}}',
    wake_count     INTEGER NOT NULL DEFAULT 0,
    max_wakes      INTEGER NOT NULL DEFAULT 0,
    tokens_used    INTEGER NOT NULL DEFAULT 0,
    token_budget   INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_events (
    event_id    TEXT PRIMARY KEY,
    dedup_key   TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    watch_id    TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_watch_idx
    ON tasks(watch_id) WHERE watch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS usage_stats_watch_idx
    ON usage_stats(watch_id, day_utc) WHERE watch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS watches_next_check_idx
    ON watches(next_check_at) WHERE state IN ('sleeping','waiting_event');
CREATE INDEX IF NOT EXISTS watch_events_kind_created_idx
    ON watch_events(kind, created_at);
"""

def _thread_filter_clauses(
    source: str | None,
    include_archived: bool,
    query: str | None,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = ["purged_at IS NULL"]
    params: list[Any] = []
    if source:
        normalized = normalize_source(source)
        if normalized == "feishu":
            clauses.append(
                "(source = 'feishu' OR "
                "source LIKE 'feishu\\_%' ESCAPE '\\')"
            )
        else:
            clauses.append("source = ?")
            params.append(normalized)
    if query and query.strip():
        escaped = (
            query.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        like = f"%{escaped}%"
        clauses.append(
            "(thread_key LIKE ? ESCAPE '\\' OR EXISTS ("
            "SELECT 1 FROM tasks "
            "WHERE tasks.thread_key = threads.thread_key "
            "AND tasks.kind = 'ingress' "
            "AND tasks.prompt LIKE ? ESCAPE '\\'))"
        )
        params.extend([like, like])
    if not include_archived:
        clauses.append("archived_at IS NULL")
    return clauses, params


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

_MIGRATE_V5_TASKS_SQL = f"""
CREATE TABLE tasks_v5 {_TASKS_TABLE_BODY};
INSERT INTO tasks_v5({_TASKS_COLUMNS})
SELECT {_TASKS_COLUMNS} FROM tasks
"""


def _parse_utc_iso(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return (
        parsed.replace(tzinfo=UTC)
        if parsed.tzinfo is None
        else parsed.astimezone(UTC)
    )

_SETTLE_STATUS: dict[ReportStatus | None, TaskStatus] = {
    ReportStatus.NEED_DECISION: TaskStatus.NEED_DECISION,
    ReportStatus.BLOCKED: TaskStatus.BLOCKED,
}

_INSERT_TASK_SQL = (
    "INSERT INTO tasks(task_id, session_id, parent_task_id, origin_event_id, "
    "origin_call_id, thread_key, kind, specialist, depth, status, report_status, "
    "prompt, reply_target_json, summary, final_message_id, created_at, "
    "updated_at, async_wait, watch_id, plan_taint) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, ?, ?, ?, ?, ?) "
    "RETURNING *"
)


_LATEST_CARD_AGENT_SQL = (
    "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
    "AND kind != 'consult' "
    "ORDER BY created_at DESC, rowid DESC LIMIT 1"
)
_ACTIVE_SESSION_TASK_SQL = (
    "SELECT * FROM tasks WHERE session_id = ? "
    "AND status IN ('running', 'queued') "
    "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
    "created_at ASC, rowid ASC LIMIT 1"
)
_NO_OPEN_CARD_TASKS_SQL = (
    "NOT EXISTS (SELECT 1 FROM tasks open_t "
    "WHERE open_t.thread_key = threads.thread_key "
    "AND open_t.kind != 'consult' "
    "AND open_t.status IN ('queued', 'running', 'need_decision', 'blocked'))"
)


def _thread_reply_target_locked(
    conn: sqlite3.Connection, thread_key: str
) -> ReplyTarget | None:
    rt_row = conn.execute(
        "SELECT reply_target_json FROM tasks WHERE thread_key = ? "
        "AND reply_target_json IS NOT NULL "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (thread_key,),
    ).fetchone()
    return _decode_target(rt_row["reply_target_json"]) if rt_row else None


def _resolve_card_focus(
    conn: sqlite3.Connection, envelope: IngressEnvelope, now: str
) -> SpecialistId | str:
    t_row = conn.execute(
        "SELECT focus_specialist FROM threads WHERE thread_key = ?",
        (envelope.thread_key,),
    ).fetchone()
    prior = (
        str(t_row["focus_specialist"])
        if t_row is not None and t_row["focus_specialist"]
        else "main"
    )
    specialist = parse_specialist(envelope.requested_specialist or prior)
    if t_row is not None and str(specialist) != prior:
        conn.execute(
            "UPDATE threads SET focus_specialist = ?, updated_at = ? "
            "WHERE thread_key = ?",
            (str(specialist), now, envelope.thread_key),
        )
    return specialist


@dataclass(frozen=True)
class QueueRowSnapshot:
    """Narrow queue row joined with parent specialist and thread title."""

    task: TaskRecord
    parent: TaskRecord | None
    thread: ThreadRecord | None


@dataclass(frozen=True)
class EnvelopeSnapshot:
    """All reads needed to render one turn's MessageContext envelope."""

    parent: TaskRecord | None
    previous: TaskRecord | None
    queue: tuple[QueueRowSnapshot, ...]


_QUEUE_PREVIEW_EXPR = (
    "substr(ltrim(t.prompt, ' ' || char(9) || char(10) "
    "|| char(11) || char(12) || char(13)), 1, 64)"
)
_QUEUE_SNAPSHOT_SELECT = (
    "SELECT t.task_id, t.session_id, t.parent_task_id, t.origin_call_id, "
    "t.thread_key, t.kind, t.specialist, t.status, "
    f"{_QUEUE_PREVIEW_EXPR} AS prompt, t.created_at, t.updated_at, "
    "p.specialist AS parent_specialist, "
    "th.source AS thread_source, th.custom_title AS thread_custom_title "
    "FROM picked "
    "JOIN tasks t ON t.rowid = picked.rid "
    "LEFT JOIN tasks p ON p.task_id = t.parent_task_id "
    "LEFT JOIN threads th ON th.thread_key = t.thread_key "
)
_QUEUE_ORDER_SQL = (
    "CASE t.status WHEN 'running' THEN 0 ELSE 1 END, "
    "CASE WHEN t.kind = 'ingress' THEN 0 ELSE 1 END, "
    "t.created_at ASC, t.rowid ASC"
)
_PICKED_SPECIALIST_CTE = (
    "WITH picked AS (SELECT t.rowid AS rid FROM tasks t "
    "WHERE t.specialist = ? AND t.kind != 'consult' "
    f"AND t.status IN ('running', 'queued') ORDER BY {_QUEUE_ORDER_SQL} LIMIT ?) "
)


def _queue_task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        parent_task_id=row["parent_task_id"],
        origin_event_id=None,
        origin_call_id=row["origin_call_id"],
        thread_key=str(row["thread_key"]),
        kind=TaskKind(row["kind"]),
        specialist=parse_specialist(str(row["specialist"])),
        depth=0,
        status=TaskStatus(row["status"]),
        report_status=None,
        prompt=str(row["prompt"]),
        reply_target=None,
        summary=None,
        final_message_id=None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _queue_parent_from_row(row: sqlite3.Row) -> TaskRecord | None:
    spec = row["parent_specialist"]
    if spec is None:
        return None
    return TaskRecord(
        task_id=str(row["parent_task_id"] or ""),
        session_id="",
        parent_task_id=None,
        origin_event_id=None,
        origin_call_id=None,
        thread_key=str(row["thread_key"]),
        kind=TaskKind.INGRESS,
        specialist=parse_specialist(str(spec)),
        depth=0,
        status=TaskStatus.DONE,
        report_status=None,
        prompt="",
        reply_target=None,
        summary=None,
        final_message_id=None,
        created_at="",
        updated_at="",
    )


def _queue_thread_from_row(row: sqlite3.Row) -> ThreadRecord | None:
    src = row["thread_source"]
    if src is None:
        return None
    return ThreadRecord(
        thread_key=str(row["thread_key"]),
        source=str(src),
        workspace=None,
        active_task_id=None,
        last_session_id=None,
        last_specialist=None,
        last_task_id=None,
        archived_at=None,
        dreamed_at=None,
        exported_at=None,
        purged_at=None,
        last_output_seq=0,
        updated_at="",
        custom_title=str(row["thread_custom_title"] or ""),
    )


def _prev_task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=str(row["task_id"]),
        session_id="",
        parent_task_id=row["parent_task_id"],
        origin_event_id=None,
        origin_call_id=row["origin_call_id"],
        thread_key="",
        kind=TaskKind(row["kind"]),
        specialist=parse_specialist(str(row["specialist"])),
        depth=0,
        status=TaskStatus.DONE,
        report_status=None,
        prompt="",
        reply_target=None,
        summary=None,
        final_message_id=None,
        created_at="",
        updated_at="",
    )


def _row_to_queue_snapshot(row: sqlite3.Row) -> QueueRowSnapshot:
    return QueueRowSnapshot(
        task=_queue_task_from_row(row),
        parent=_queue_parent_from_row(row),
        thread=_queue_thread_from_row(row),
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
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="nika-ledger"
        )
        self._read_conn: sqlite3.Connection | None = None
        self._close_task: asyncio.Task[None] | None = None
        try:
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=FULL")
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._init_or_migrate_locked()
                self._secure_db_files()
                self._read_conn = self._open_fast_reader()
        except BaseException:
            self._conn.close()
            self._executor.shutdown(wait=False)
            raise

    def _open_fast_reader(self) -> sqlite3.Connection | None:
        """Open a query_only WAL snapshot reader for in-loop bounded reads."""
        if str(self.path) == ":memory:":
            return None
        mode = self._conn.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            return None
        conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=0")
        return conn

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

    def _migrate_v4_locked(self) -> None:
        thread_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(threads)")
        }
        task_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        statements: list[str] = []
        if "focus_specialist" not in thread_cols:
            statements.extend(
                [
                    "ALTER TABLE threads ADD COLUMN "
                    "focus_specialist TEXT NOT NULL DEFAULT 'main'",
                    "UPDATE threads SET focus_specialist = "
                    "COALESCE(last_specialist, 'main')",
                ]
            )
        if "handoff_target" not in task_cols:
            statements.append(
                "ALTER TABLE tasks ADD COLUMN "
                "handoff_target TEXT NOT NULL DEFAULT ''"
            )
        self._run_migration_statements(statements)

    def _migrate_v5_locked(self) -> None:
        task_sql_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        task_sql = str(task_sql_row[0]) if task_sql_row is not None else ""
        statements: list[str] = []
        if "session_id TEXT NOT NULL UNIQUE" in " ".join(task_sql.split()):
            statements.extend(
                [
                    "DROP INDEX IF EXISTS tasks_consult_call_idx",
                    "DROP INDEX IF EXISTS tasks_thread_specialist_idx",
                    *_MIGRATE_V5_TASKS_SQL.strip().split(";"),
                    "DROP TABLE tasks",
                    "ALTER TABLE tasks_v5 RENAME TO tasks",
                ]
            )
        fts_cols = {
            str(row["name"])
            for row in self._conn.execute(
                "PRAGMA table_info(trace_search_fts)"
            )
        }
        has_fts = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='trace_search_fts'"
            ).fetchone()
            is not None
        )
        if has_fts and "task_id" not in fts_cols:
            statements.extend(
                [
                    "CREATE VIRTUAL TABLE trace_search_fts_v5 USING fts5("
                    "task_id UNINDEXED, session_id UNINDEXED, "
                    "thread_key UNINDEXED, source UNINDEXED, "
                    "specialist UNINDEXED, occurred_at UNINDEXED, content)",
                    "INSERT INTO trace_search_fts_v5("
                    "session_id, thread_key, source, specialist, "
                    "occurred_at, content) "
                    "SELECT session_id, thread_key, source, specialist, "
                    "occurred_at, content FROM trace_search_fts",
                    "DROP TABLE trace_search_fts",
                    "ALTER TABLE trace_search_fts_v5 "
                    "RENAME TO trace_search_fts",
                ]
            )
        if statements:
            self._run_migration_statements(statements)

    def _migrate_v6_locked(self) -> None:
        thread_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(threads)")
        }
        if "custom_title" not in thread_cols:
            self._run_migration_statements(
                [
                    "ALTER TABLE threads ADD COLUMN "
                    "custom_title TEXT NOT NULL DEFAULT ''"
                ]
            )

    def _migrate_v7_locked(self) -> None:
        task_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        statements: list[str] = []
        if "async_wait" not in task_cols:
            statements.append(
                "ALTER TABLE tasks ADD COLUMN "
                "async_wait INTEGER NOT NULL DEFAULT 0"
            )
        if "reply_delivered_at" not in task_cols:
            statements.append(
                "ALTER TABLE tasks ADD COLUMN reply_delivered_at TEXT"
            )
        if statements:
            self._run_migration_statements(statements)

    def _migrate_v8_locked(self) -> None:
        thread_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(threads)")
        }
        statements = [
            _THREAD_GROUPS_TABLE_SQL.strip().rstrip(";"),
            "DROP INDEX IF EXISTS threads_group_idx",
        ]
        if "group_id" not in thread_cols:
            statements.append(
                "ALTER TABLE threads ADD COLUMN "
                "group_id TEXT REFERENCES thread_groups(group_id) "
                "ON DELETE SET NULL"
            )
        if "sort_order" not in thread_cols:
            statements.append(
                "ALTER TABLE threads ADD COLUMN "
                "sort_order INTEGER NOT NULL DEFAULT 0"
            )
        statements.extend(_THREAD_GROUP_INDEXES_SQL)
        self._run_migration_statements(statements)

    def _migrate_v9_locked(self) -> None:
        thread_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(threads)")
        }
        statements = [
            f"ALTER TABLE threads ADD COLUMN {col} TEXT"
            for col in (
                "forked_from_thread_key",
                "forked_from_task_id",
                "fork_request_id",
            )
            if col not in thread_cols
        ]
        statements.append(
            "CREATE UNIQUE INDEX IF NOT EXISTS threads_fork_request_idx "
            "ON threads(fork_request_id) WHERE fork_request_id IS NOT NULL"
        )
        self._run_migration_statements(statements)

    def _migrate_v10_locked(self) -> None:
        def has_table(table: str) -> bool:
            return (
                self._conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                is not None
            )

        def cols(table: str) -> set[str]:
            if not has_table(table):
                return set()
            return {
                str(row["name"])
                for row in self._conn.execute(
                    f"PRAGMA table_info({table})"
                )
            }

        statements: list[str] = []
        if has_table("threads") and "execution_mode" not in cols("threads"):
            statements.append(
                "ALTER TABLE threads ADD COLUMN execution_mode "
                "TEXT NOT NULL DEFAULT 'normal' "
                "CHECK (execution_mode IN ('normal','plan'))"
            )
        task_cols = cols("tasks")
        if task_cols:
            if "watch_id" not in task_cols:
                statements.append(
                    "ALTER TABLE tasks ADD COLUMN watch_id TEXT"
                )
            if "plan_taint" not in task_cols:
                statements.append(
                    "ALTER TABLE tasks ADD COLUMN "
                    "plan_taint INTEGER NOT NULL DEFAULT 0"
                )
            if "plan_json" not in task_cols:
                statements.append(
                    "ALTER TABLE tasks ADD COLUMN "
                    "plan_json TEXT NOT NULL DEFAULT ''"
                )
            statements.append(
                "CREATE INDEX IF NOT EXISTS tasks_watch_idx "
                "ON tasks(watch_id) WHERE watch_id IS NOT NULL"
            )
        if cols("usage_stats"):
            if "watch_id" not in cols("usage_stats"):
                statements.append(
                    "ALTER TABLE usage_stats ADD COLUMN watch_id TEXT"
                )
            statements.append(
                "CREATE INDEX IF NOT EXISTS usage_stats_watch_idx "
                "ON usage_stats(watch_id, day_utc) WHERE watch_id IS NOT NULL"
            )
        statements.insert(
            0, "DROP INDEX IF EXISTS output_events_kind_seq_idx"
        )
        if statements:
            self._run_migration_statements(statements)

    def _secure_db_files_after_commit(self) -> None:
        try:
            self._secure_db_files()
        except OSError as exc:
            logger.warning("Post-commit database chmod failed: %s", exc)

    def _has_legacy_tasks_locked(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='tasks'"
        ).fetchone()
        return row is not None

    def _run_legacy_migrations_locked(self, version: int) -> None:
        if version < 2:
            self._run_migration_statements(
                _MIGRATE_V2_SQL.strip().split(";")
            )
        if version < 3:
            self._migrate_v3_locked()
        if version < 4:
            self._migrate_v4_locked()
        if version < 5:
            self._migrate_v5_locked()
        if version < 6:
            self._migrate_v6_locked()
        if version < 7:
            self._migrate_v7_locked()
        if version < 8:
            self._migrate_v8_locked()
        if version < 9:
            self._migrate_v9_locked()
        if version < 10:
            self._migrate_v10_locked()

    def _init_or_migrate_locked(self) -> None:
        ver_row = self._conn.execute("PRAGMA user_version").fetchone()
        version = int(ver_row[0]) if ver_row is not None else 0
        if self._has_legacy_tasks_locked():
            self._run_legacy_migrations_locked(version)
        self._conn.executescript(SCHEMA_SQL)
        if version < 9:
            self._migrate_v9_locked()
        if version < 10:
            self._migrate_v10_locked()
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

    def _is_closed_for_caller(self) -> bool:
        return (
            self._close_task is not None
            and self._close_task is not asyncio.current_task()
        )

    async def _submit(self, fn: Callable[[], _T]) -> _T:
        """Run on the single ledger thread without wrap_future/context churn."""
        if self._is_closed_for_caller():
            raise RuntimeError("NikaLedger is closed")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[_T] = loop.create_future()

        def _deliver(outcome: tuple[bool, Any]) -> None:
            if fut.done():
                return
            ok, payload = outcome
            if ok:
                fut.set_result(payload)
            else:
                fut.set_exception(payload)

        def _work() -> None:
            try:
                res = fn()
            except BaseException as exc:
                loop.call_soon_threadsafe(_deliver, (False, exc))
            else:
                loop.call_soon_threadsafe(_deliver, (True, res))

        self._executor.submit(_work)
        return await fut

    async def _locked(self, fn: Callable[[], _T]) -> _T:
        def _call() -> _T:
            with self._lock:
                return fn()

        return await self._submit(_call)

    @staticmethod
    def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    async def _read_fast(
        self, fn: Callable[[sqlite3.Connection], _T]
    ) -> _T:
        """Serve bounded reads on the in-loop WAL snapshot when available."""
        if self._is_closed_for_caller():
            raise RuntimeError("NikaLedger is closed")
        if self._read_conn is not None:
            try:
                return fn(self._read_conn)
            except sqlite3.OperationalError as exc:
                if not self._is_busy_error(exc):
                    raise
        return await self._locked(lambda: fn(self._conn))

    def _insert_task_locked(
        self,
        spec: ChildTaskSpec,
        now: str,
        *,
        session_id: str | None = None,
    ) -> TaskRecord:
        task_id = new_id("task")
        plan_taint = 0
        watch_id: str | None = None
        if spec.parent_task_id:
            parent = self._conn.execute(
                "SELECT plan_taint, watch_id FROM tasks WHERE task_id = ?",
                (spec.parent_task_id,),
            ).fetchone()
            if parent is not None:
                plan_taint = int(parent["plan_taint"] or 0)
                watch_id = (
                    str(parent["watch_id"]) if parent["watch_id"] else None
                )
        row = self._conn.execute(
            _INSERT_TASK_SQL,
            (
                task_id,
                session_id or new_id("sess"),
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
                int(spec.async_wait),
                watch_id,
                plan_taint,
            ),
        ).fetchone()
        if row is None:
            raise LookupError(f"Task insert returned no row: {task_id}")
        return _row_to_task(row)

    def _resident_session_id_locked(
        self, conn: sqlite3.Connection, *, thread_key: str, specialist: str
    ) -> str | None:
        row = conn.execute(
            _LATEST_CARD_AGENT_SQL, (thread_key, specialist)
        ).fetchone()
        return str(row["session_id"]) if row is not None else None

    def _bind_active_thread_locked(
        self,
        thread_key: str,
        task_id: str,
        now: str,
        *,
        source: str | None = None,
        workspace: str | None = None,
        focus_specialist: str | None = None,
    ) -> None:
        src = source or "feishu"
        self._conn.execute(
            "INSERT INTO threads("
            "thread_key, source, workspace, active_task_id, updated_at, "
            "focus_specialist"
            ") VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET "
            "active_task_id = excluded.active_task_id, "
            "workspace = COALESCE(excluded.workspace, threads.workspace), "
            "archived_at = NULL, "
            "dreamed_at = NULL, "
            "exported_at = NULL, "
            "purged_at = NULL, "
            "updated_at = excluded.updated_at, "
            "focus_specialist = COALESCE(?, threads.focus_specialist)",
            (
                thread_key,
                src,
                workspace,
                task_id,
                now,
                focus_specialist or "main",
                focus_specialist,
            ),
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
        def _fetch(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute(sql, params).fetchone()
            return _row_to_task(row) if row is not None else None

        return await self._read_fast(_fetch)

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
        """Close connections and worker thread exactly once, safely on errors."""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_impl())
        await asyncio.shield(self._close_task)

    async def _close_impl(self) -> None:
        def _close() -> None:
            try:
                self._secure_db_files()
            except OSError as exc:
                logger.warning("Close-time database chmod failed: %s", exc)
            finally:
                self._conn.close()

        try:
            await self._locked(_close)
        finally:
            if self._read_conn is not None:
                self._read_conn.close()
                self._read_conn = None
            await asyncio.to_thread(self._executor.shutdown, wait=True)

    async def accept_ingress(
        self, envelope: IngressEnvelope
    ) -> IngressDecision:
        """Deduplicate event_id and route to the focused resident session."""
        return await self._submit(partial(self._accept_ingress_sync, envelope))

    def _insert_ingress_locked(
        self,
        envelope: IngressEnvelope,
        specialist: SpecialistId | str,
        *,
        now: str,
        src: str,
        session_id: str | None = None,
    ) -> TaskRecord:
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
            session_id=session_id,
        )
        if not created.plan_taint:
            mode_row = self._conn.execute(
                "SELECT execution_mode FROM threads WHERE thread_key = ?",
                (envelope.thread_key,),
            ).fetchone()
            if (
                mode_row is not None
                and str(mode_row["execution_mode"]) == "plan"
            ):
                self._conn.execute(
                    "UPDATE tasks SET plan_taint = 1 WHERE task_id = ?",
                    (created.task_id,),
                )
                created = replace(created, plan_taint=True)
        self._record_ingress_event_locked(envelope, created.task_id, now)
        self._bind_active_thread_locked(
            envelope.thread_key,
            created.task_id,
            now,
            source=src,
            workspace=envelope.requested_workspace,
            focus_specialist=str(specialist),
        )
        return created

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
            specialist = _resolve_card_focus(conn, envelope, now)
            agent_row = conn.execute(
                _LATEST_CARD_AGENT_SQL,
                (envelope.thread_key, str(specialist)),
            ).fetchone()
            if agent_row is not None:
                return self._route_agent_row_locked(
                    envelope, agent_row, now=now, src=src
                )
            created = self._insert_ingress_locked(
                envelope, specialist, now=now, src=src
            )
            return IngressDecision(IngressAction.START_NEW, created)

    def _route_agent_row_locked(
        self,
        envelope: IngressEnvelope,
        agent_row: sqlite3.Row,
        *,
        now: str,
        src: str,
    ) -> IngressDecision:
        sid = str(agent_row["session_id"])
        active_row = self._conn.execute(
            _ACTIVE_SESSION_TASK_SQL, (sid,)
        ).fetchone()
        if active_row is not None:
            active = _row_to_task(active_row)
            self._record_ingress_event_locked(envelope, active.task_id, now)
            return IngressDecision(IngressAction.STEER_ACTIVE, active)
        status = str(agent_row["status"])
        if status == "need_decision":
            self._conn.execute(
                "UPDATE tasks SET status = ?, pending_approval_scope = '', "
                "updated_at = ? WHERE task_id = ? AND status = 'need_decision'",
                (TaskStatus.DONE.value, now, str(agent_row["task_id"])),
            )
        created = self._insert_ingress_locked(
            envelope,
            parse_specialist(str(agent_row["specialist"])),
            now=now,
            src=src,
            session_id=sid,
        )
        action = (
            IngressAction.RESUME_DECISION
            if status == "need_decision"
            else IngressAction.START_NEW
        )
        return IngressDecision(action, created)

    async def create_child_task(self, spec: ChildTaskSpec) -> TaskRecord:
        """Insert a dispatch or idempotent consult child task atomically."""
        return await self._submit(partial(self._create_child_sync, spec))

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
                    spec.thread_key,
                    created.task_id,
                    now,
                    focus_specialist=str(spec.specialist),
                )
            return created

    async def get_focus_specialist(self, thread_key: str) -> str:
        """Return the specialist currently receiving user input on thread_key."""

        def _read(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT focus_specialist FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            return str(row["focus_specialist"]) if row is not None else "main"

        return await self._read_fast(_read)

    async def set_focus_specialist(
        self, thread_key: str, specialist: str
    ) -> bool:
        """Switch the focused specialist; return False if thread is missing."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET focus_specialist = ?, updated_at = ? "
                "WHERE thread_key = ?",
                (specialist, utc_now(), thread_key),
            ).rowcount
            > 0
        )

    async def compare_and_set_focus_specialist(
        self, thread_key: str, expected: str, specialist: str
    ) -> bool:
        """Switch focus only if it still matches expected (avoids clobbering)."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET focus_specialist = ?, updated_at = ? "
                "WHERE thread_key = ? AND focus_specialist = ?",
                (specialist, utc_now(), thread_key, expected),
            ).rowcount
            > 0
        )

    async def create_card_agent_task(self, spec: ChildTaskSpec) -> TaskRecord:
        """Append an idempotent run on the resident (thread_key, specialist)."""

        def _create(conn: sqlite3.Connection) -> TaskRecord:
            now = utc_now()
            if spec.parent_task_id and spec.origin_call_id:
                found = conn.execute(
                    "SELECT * FROM tasks WHERE parent_task_id = ? "
                    "AND origin_call_id = ?",
                    (spec.parent_task_id, spec.origin_call_id),
                ).fetchone()
                if found is not None:
                    return _row_to_task(found)
            sid = self._resident_session_id_locked(
                conn,
                thread_key=spec.thread_key,
                specialist=str(spec.specialist),
            )
            return self._insert_task_locked(spec, now, session_id=sid)

        return await self._run_write(_create)

    async def enqueue_resident_followup(
        self, spec: ChildTaskSpec
    ) -> TaskRecord:
        """Queue a follow-up on the resident session and bind active_task_id."""

        def _create(conn: sqlite3.Connection) -> TaskRecord:
            now = utc_now()
            sid = self._resident_session_id_locked(
                conn,
                thread_key=spec.thread_key,
                specialist=str(spec.specialist),
            )
            created = self._insert_task_locked(spec, now, session_id=sid)
            self._bind_active_thread_locked(
                spec.thread_key, created.task_id, now
            )
            return created

        return await self._run_write(_create)

    async def get_latest_need_decision_task(
        self, thread_key: str
    ) -> TaskRecord | None:
        """Return the most recent task awaiting owner decision on a card."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE thread_key = ? "
            "AND status = 'need_decision' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (thread_key,),
        )

    async def list_open_card_tasks(
        self, thread_key: str
    ) -> tuple[TaskRecord, ...]:
        """Return all unfinished non-consult tasks on a task card."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE thread_key = ? AND kind != 'consult' "
            "AND status IN ('queued', 'running', 'need_decision', 'blocked') "
            "ORDER BY created_at ASC, rowid ASC",
            (thread_key,),
        )

    async def cancel_open_card_tasks(self, thread_key: str) -> bool:
        """Mark every unfinished non-consult task on a card FAILED and unlock."""

        def _cancel() -> bool:
            now = utc_now()
            with self._write_tx() as conn:
                cur = conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? "
                    "WHERE thread_key = ? AND kind != 'consult' "
                    "AND status IN ('queued', 'running', 'need_decision', 'blocked')",
                    (TaskStatus.FAILED.value, now, thread_key),
                )
                conn.execute(
                    "UPDATE threads SET active_task_id = NULL, "
                    "focus_specialist = 'main', updated_at = ? "
                    "WHERE thread_key = ?",
                    (now, thread_key),
                )
                return cur.rowcount > 0

        return await self._submit(_cancel)

    async def get_latest_card_agent(
        self, thread_key: str, specialist: str
    ) -> TaskRecord | None:
        """Return the latest resident task for (thread_key, specialist)."""
        return await self._query_one_task(
            _LATEST_CARD_AGENT_SQL, (thread_key, specialist)
        )

    async def get_active_session_task(
        self, session_id: str
    ) -> TaskRecord | None:
        """Return the running (or next queued) task occupying session_id."""
        return await self._query_one_task(
            _ACTIVE_SESSION_TASK_SQL, (session_id,)
        )

    async def get_next_queued_session_task(
        self, session_id: str
    ) -> TaskRecord | None:
        """Return the oldest queued task on session_id when none is running."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ? AND status = 'queued' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM tasks r WHERE r.session_id = tasks.session_id "
            "  AND r.status = 'running'"
            ") ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (session_id,),
        )

    async def get_next_queued_specialist_task(
        self, specialist: str
    ) -> TaskRecord | None:
        """Return next queued task: human ingress first, then background FIFO."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE specialist = ? AND kind != 'consult' "
            "AND status = 'queued' AND NOT EXISTS ("
            "  SELECT 1 FROM tasks r WHERE r.specialist = tasks.specialist "
            "  AND r.kind != 'consult' AND r.status = 'running'"
            ") ORDER BY CASE WHEN kind = 'ingress' THEN 0 ELSE 1 END, "
            "created_at ASC, rowid ASC LIMIT 1",
            (specialist,),
        )

    async def list_specialist_queue(
        self, specialist: str, *, limit: int = 6
    ) -> tuple[TaskRecord, ...]:
        """Return running task then queued tasks (human priority, then FIFO)."""
        sql = (
            "SELECT * FROM tasks WHERE specialist = ? AND kind != 'consult' "
            "AND status IN ('running', 'queued') "
            "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
            "CASE WHEN kind = 'ingress' THEN 0 ELSE 1 END, "
            "created_at ASC, rowid ASC LIMIT ?"
        )

        def _read(conn: sqlite3.Connection) -> tuple[TaskRecord, ...]:
            rows = conn.execute(sql, (specialist, max(1, limit))).fetchall()
            return tuple(_row_to_task(r) for r in rows)

        return await self._read_fast(_read)

    async def list_specialist_queue_snapshot(
        self, specialist: str, *, limit: int = 6
    ) -> tuple[QueueRowSnapshot, ...]:
        """Fetch queue + parent specialist + thread title in one narrow read."""
        sql = (
            _PICKED_SPECIALIST_CTE
            + _QUEUE_SNAPSHOT_SELECT
            + f"ORDER BY {_QUEUE_ORDER_SQL}"
        )

        def _read(conn: sqlite3.Connection) -> tuple[QueueRowSnapshot, ...]:
            rows = conn.execute(sql, (specialist, max(1, limit))).fetchall()
            return tuple(_row_to_queue_snapshot(r) for r in rows)

        return await self._read_fast(_read)

    async def list_team_queue_snapshots(
        self, specialists: Sequence[str], *, limit: int = 6
    ) -> dict[str, tuple[QueueRowSnapshot, ...]]:
        """Fetch all worker queues in one windowed SQL query."""
        specs = list(dict.fromkeys(specialists))
        if not specs:
            return {}
        marks = ",".join("?" for _ in specs)
        sql = (
            "WITH ranked AS ("
            "SELECT t.rowid AS rid, t.specialist AS rk_spec, "
            "ROW_NUMBER() OVER (PARTITION BY t.specialist ORDER BY "
            f"{_QUEUE_ORDER_SQL}) AS rn "
            "FROM tasks t "
            f"WHERE t.specialist IN ({marks}) AND t.kind != 'consult' "
            "AND t.status IN ('running', 'queued')"
            ") "
            "SELECT r.rk_spec, t.task_id, t.session_id, t.parent_task_id, "
            "t.origin_call_id, t.thread_key, t.kind, t.specialist, t.status, "
            f"{_QUEUE_PREVIEW_EXPR} AS prompt, t.created_at, t.updated_at, "
            "p.specialist AS parent_specialist, "
            "th.source AS thread_source, th.custom_title AS thread_custom_title "
            "FROM ranked r "
            "JOIN tasks t ON t.rowid = r.rid "
            "LEFT JOIN tasks p ON p.task_id = t.parent_task_id "
            "LEFT JOIN threads th ON th.thread_key = t.thread_key "
            "WHERE r.rn <= ? ORDER BY r.rk_spec, r.rn"
        )

        def _read(
            conn: sqlite3.Connection,
        ) -> dict[str, tuple[QueueRowSnapshot, ...]]:
            out: dict[str, list[QueueRowSnapshot]] = {s: [] for s in specs}
            rows = conn.execute(sql, (*specs, max(1, limit))).fetchall()
            for row in rows:
                out[str(row["rk_spec"])].append(_row_to_queue_snapshot(row))
            return {k: tuple(v) for k, v in out.items()}

        return await self._read_fast(_read)

    async def load_envelope_snapshot(
        self,
        task: TaskRecord,
        *,
        queue_limit: int = 5,
        with_queue: bool = True,
    ) -> EnvelopeSnapshot:
        """Load parent, previous session task kind, and queue in one read."""

        def _read(conn: sqlite3.Connection) -> EnvelopeSnapshot:
            parent = None
            if task.parent_task_id:
                prow = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?",
                    (task.parent_task_id,),
                ).fetchone()
                parent = _row_to_task(prow) if prow is not None else None
            prev_row = conn.execute(
                "SELECT task_id, kind, parent_task_id, origin_call_id, "
                "specialist FROM tasks "
                "WHERE session_id = ? AND task_id != ? AND kind != 'consult' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (task.session_id, task.task_id),
            ).fetchone()
            previous = (
                _prev_task_from_row(prev_row) if prev_row is not None else None
            )
            queue: tuple[QueueRowSnapshot, ...] = ()
            if with_queue:
                qsql = (
                    _PICKED_SPECIALIST_CTE
                    + _QUEUE_SNAPSHOT_SELECT
                    + f"ORDER BY {_QUEUE_ORDER_SQL}"
                )
                qrows = conn.execute(
                    qsql, (str(task.specialist), max(1, queue_limit))
                ).fetchall()
                queue = tuple(_row_to_queue_snapshot(r) for r in qrows)
            return EnvelopeSnapshot(
                parent=parent, previous=previous, queue=queue
            )

        return await self._read_fast(_read)

    async def cancel_dispatch_task(
        self, task_id: str, *, thread_key: str
    ) -> TaskRecord | None:
        """Atomically cancel a queued or running dispatch task; return prior row."""

        def _cancel(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND thread_key = ? "
                "AND kind = 'dispatch' AND status IN ('queued', 'running')",
                (task_id, thread_key),
            ).fetchone()
            if row is None:
                return None
            prior = _row_to_task(row)
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (TaskStatus.FAILED.value, utc_now(), task_id),
            )
            return prior

        return await self._run_write(_cancel)

    async def cancel_queued_task(
        self, task_id: str, *, thread_key: str
    ) -> bool:
        """Atomically cancel a still-queued task on thread_key."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? "
                "WHERE task_id = ? AND thread_key = ? AND status = 'queued'",
                (TaskStatus.FAILED.value, utc_now(), task_id, thread_key),
            ).rowcount
            > 0
        )

    async def get_card_agents(self, thread_key: str) -> list[TaskRecord]:
        """List the latest resident task per specialist on one card/thread."""

        def _list() -> list[TaskRecord]:
            rows = self._conn.execute(
                "SELECT t.* FROM tasks t JOIN ("
                "  SELECT specialist, MAX(rowid) AS max_rowid FROM tasks "
                "  WHERE thread_key = ? AND kind != 'consult' "
                "  GROUP BY specialist"
                ") latest ON t.rowid = latest.max_rowid "
                "ORDER BY t.created_at ASC, t.rowid ASC",
                (thread_key,),
            ).fetchall()
            return [_row_to_task(r) for r in rows]

        return await self._locked(_list)

    async def _run_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        def _call() -> _T:
            with self._write_tx() as conn:
                return fn(conn)

        return await self._submit(_call)

    async def mark_task_running(self, task_id: str) -> bool:
        """Atomically transition QUEUED to RUNNING; False if occupied."""

        def _update(conn: sqlite3.Connection) -> bool:
            try:
                cur = conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'queued'",
                    (TaskStatus.RUNNING.value, utc_now(), task_id),
                )
            except sqlite3.IntegrityError:
                return False
            return cur.rowcount > 0

        return await self._run_write(_update)

    async def set_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        approval_scope: str | None = None,
    ) -> None:
        """Transition task status and release thread lock on terminal states."""

        def _update(conn: sqlite3.Connection) -> None:
            now = utc_now()
            task = self._require_task_locked(task_id)
            scope = task.pending_approval_scope
            if (
                status == TaskStatus.NEED_DECISION
                and approval_scope is not None
            ):
                scope = _validated_approval_scope(approval_scope)
            guard = (
                " AND status = 'queued'"
                if status == TaskStatus.RUNNING
                else ""
            )
            conn.execute(
                "UPDATE tasks SET status = ?, "
                "pending_approval_scope = ?, updated_at = ? "
                f"WHERE task_id = ?{guard}",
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

        await self._run_write(_update)

    async def record_report(
        self,
        task_id: str,
        status: ReportStatus,
        summary: str,
        *,
        approval_scope: str | None = None,
        handoff_target: str = "",
    ) -> None:
        """Persist a specialist report_task / message_peer outcome."""

        def _update(conn: sqlite3.Connection) -> None:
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
                "pending_approval_scope = ?, handoff_target = ?, "
                "updated_at = ? WHERE task_id = ?",
                (
                    status.value,
                    summary,
                    scope,
                    handoff_target,
                    utc_now(),
                    task_id,
                ),
            )

        await self._run_write(_update)

    async def set_live_card_id(self, task_id: str, card_id: str) -> None:
        """Persist the active Feishu card used for delivery and recovery."""
        normalized = card_id.strip()
        if not normalized:
            raise ValueError("card_id must be non-empty")
        await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET live_card_id = ?, updated_at = ? "
                "WHERE task_id = ?",
                (normalized, utc_now(), task_id),
            )
        )

    async def settle_delivered(
        self,
        task_id: str,
        final_message_id: str,
        content: str,
        *,
        policy: SettlePolicy | None = None,
    ) -> TaskRecord:
        """Settle a delivered task under the given thread/handoff policy."""
        return await self._submit(
            partial(
                self._settle_delivered_sync,
                task_id,
                final_message_id,
                content,
                policy or SettlePolicy(),
            )
        )

    async def cancel_task_if_open(self, task_id: str) -> bool:
        """Mark an open task and its open children FAILED and release thread."""
        return await self._submit(partial(self._cancel_open_sync, task_id))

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
                "WHERE active_task_id = ? OR active_task_id IN ("
                "  SELECT task_id FROM tasks WHERE parent_task_id = ?"
                ")",
                (now, task_id, task_id),
            )
            return cur.rowcount > 0

    def _insert_handoff_child_locked(
        self, task: TaskRecord, now: str
    ) -> str:
        call_id = f"handoff_{task.task_id}"
        found = self._conn.execute(
            "SELECT task_id FROM tasks WHERE parent_task_id = ? "
            "AND origin_call_id = ?",
            (task.task_id, call_id),
        ).fetchone()
        if found is not None:
            return str(found["task_id"])
        target = task.handoff_target or SpecialistId.MAIN.value
        resident_sid = self._resident_session_id_locked(
            self._conn, thread_key=task.thread_key, specialist=target
        )
        reply_target = task.reply_target or _thread_reply_target_locked(
            self._conn, task.thread_key
        )
        child = self._insert_task_locked(
            ChildTaskSpec(
                parent_task_id=task.task_id,
                origin_event_id=task.origin_event_id or task.task_id,
                origin_call_id=call_id,
                thread_key=task.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=target,
                depth=0,
                prompt=(
                    f"{task.prompt}\n\n"
                    f"[Handoff from {task.specialist}: {task.summary}]"
                ),
                reply_target=reply_target,
            ),
            now,
            session_id=resident_sid,
        )
        return child.task_id

    def _settle_delivered_sync(
        self,
        task_id: str,
        final_message_id: str,
        content: str,
        policy: SettlePolicy,
    ) -> TaskRecord:
        now = utc_now()
        with self._write_tx() as conn:
            task = self._require_task_locked(task_id)
            next_status = _SETTLE_STATUS.get(
                task.report_status, TaskStatus.DONE
            )
            updated = conn.execute(
                "UPDATE tasks SET status = ?, summary = ?, final_message_id = ?, "
                "updated_at = ? WHERE task_id = ? RETURNING *",
                (
                    next_status.value,
                    content or task.summary,
                    final_message_id,
                    now,
                    task_id,
                ),
            ).fetchone()
            if (
                policy.promote_handoff
                and next_status == TaskStatus.DONE
                and task.report_status == ReportStatus.HANDOFF
            ):
                cid = self._insert_handoff_child_locked(task, now)
                focus = task.handoff_target or SpecialistId.MAIN.value
                self._conn.execute(
                    "UPDATE threads SET active_task_id = ?, "
                    "focus_specialist = ?, last_specialist = NULL, "
                    "updated_at = ? WHERE thread_key = ?",
                    (cid, focus, now, task.thread_key),
                )
            elif policy.release_thread:
                self._update_thread_on_settle_locked(task, next_status, now)
            if updated is None:
                raise LookupError(f"Task not found: {task_id}")
            return _row_to_task(updated)

    def _settle_handoff_thread_locked(
        self, task: TaskRecord, now: str
    ) -> None:
        if task.specialist == SpecialistId.MAIN and not task.handoff_target:
            return
        cid = self._insert_handoff_child_locked(task, now)
        focus = task.handoff_target or SpecialistId.MAIN.value
        self._conn.execute(
            "UPDATE threads SET active_task_id = ?, focus_specialist = ?, "
            "last_specialist = NULL, updated_at = ? "
            "WHERE thread_key = ? AND active_task_id = ?",
            (cid, focus, now, task.thread_key, task.task_id),
        )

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
            self._settle_handoff_thread_locked(task, now)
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

    async def append_output_events_batch(
        self,
        *,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        items: Sequence[tuple[OutputEventKind, Mapping[str, Any]]],
    ) -> tuple[OutputEvent, ...]:
        """Persist multiple OutputEvents in one SQLite transaction."""
        if not items:
            return ()

        def _insert(conn: sqlite3.Connection) -> tuple[OutputEvent, ...]:
            now = utc_now()
            out: list[OutputEvent] = []
            last_seq = 0
            for kind, payload in items:
                raw_payload = json.dumps(dict(payload), ensure_ascii=False)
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
                last_seq = int(cur.lastrowid or 0)
                out.append(
                    OutputEvent(
                        seq=last_seq,
                        thread_key=thread_key,
                        task_id=task_id,
                        session_id=session_id,
                        specialist=specialist,
                        kind=kind,
                        payload=payload,
                        created_at=now,
                    )
                )
            conn.execute(
                "UPDATE threads SET last_output_seq = ?, updated_at = ? "
                "WHERE thread_key = ?",
                (last_seq, now, thread_key),
            )
            return tuple(out)

        return await self._run_write(_insert)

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
        batch = await self.append_output_events_batch(
            thread_key=thread_key,
            task_id=task_id,
            session_id=session_id,
            specialist=specialist,
            items=((kind, payload),),
        )
        return batch[0]

    async def list_output_events(
        self, thread_key: str, *, after_seq: int = 0, limit: int = 200
    ) -> tuple[OutputEvent, ...]:
        """Read ordered output events strictly after after_seq for SSE resume."""

        def _read(conn: sqlite3.Connection) -> tuple[OutputEvent, ...]:
            return tuple(
                _row_to_output(r)
                for r in conn.execute(
                    "SELECT * FROM output_events "
                    "WHERE thread_key = ? AND seq > ? "
                    "ORDER BY seq ASC LIMIT ?",
                    (thread_key, after_seq, limit),
                ).fetchall()
            )

        return await self._read_fast(_read)

    async def list_output_events_for_tasks(
        self,
        thread_key: str,
        task_ids: Sequence[str],
        *,
        include_thread_events: bool = True,
    ) -> list[OutputEvent]:
        """Read events for selected tasks via (thread_key, task_id, seq) index."""

        def _read() -> list[OutputEvent]:
            keys = list(dict.fromkeys(k for k in task_ids if k))
            if include_thread_events:
                keys.insert(0, "")
            rows: list[sqlite3.Row] = []
            for key in keys:
                rows.extend(
                    self._conn.execute(
                        "SELECT * FROM output_events "
                        "WHERE thread_key = ? AND task_id = ? ORDER BY seq ASC",
                        (thread_key, key),
                    ).fetchall()
                )
            rows.sort(key=lambda r: int(r["seq"]))
            return [_row_to_output(r) for r in rows]

        return await self._locked(_read)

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

        return await self._submit(_insert)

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
        now = utc_now()
        return await self._run_write(
            lambda conn: conn.execute(
                f"UPDATE threads SET {column} = ?, updated_at = ? "
                "WHERE thread_key = ?",
                (now, now, thread_key),
            ).rowcount
            > 0
        )

    async def get_latest_failed_task(
        self, thread_key: str
    ) -> TaskRecord | None:
        """Return the most recently updated FAILED ingress/dispatch task."""
        row = await self._locked(
            lambda: self._conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? AND status = 'failed' "
                "AND kind != 'consult' ORDER BY updated_at DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
        )
        return _row_to_task(row) if row is not None else None

    async def ensure_thread(self, thread_key: str, source: str) -> None:
        """Create an empty thread row if missing so early controls succeed."""
        await self._run_write(
            lambda conn: conn.execute(
                "INSERT OR IGNORE INTO threads("
                "thread_key, source, updated_at) VALUES (?, ?, ?)",
                (thread_key, normalize_source(source), utc_now()),
            )
        )

    async def set_thread_execution_mode(
        self, thread_key: str, mode: str
    ) -> None:
        """Set per-thread execution mode without bumping sidebar ordering."""
        if mode not in ("normal", "plan"):
            raise ValueError(f"invalid execution_mode: {mode}")

        def _set(conn: sqlite3.Connection) -> None:
            now = utc_now()
            conn.execute(
                "INSERT INTO threads(thread_key, source, execution_mode, "
                "updated_at) VALUES (?, 'web', ?, ?) "
                "ON CONFLICT(thread_key) DO UPDATE SET "
                "execution_mode = excluded.execution_mode",
                (thread_key, mode, now),
            )

        await self._run_write(_set)

    async def get_thread_execution_mode(self, thread_key: str) -> str:
        """Return the thread's execution mode (default 'normal')."""
        row = await self._read_fast(
            lambda conn: conn.execute(
                "SELECT execution_mode FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
        )
        if row is None or not row["execution_mode"]:
            return "normal"
        return str(row["execution_mode"])

    async def clear_session_plan_taint(self, session_id: str) -> None:
        """Clear plan taint for one session once its plan is approved."""

        def _clear(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET plan_taint = 0 WHERE session_id = ?",
                (session_id,),
            )

        await self._run_write(_clear)

    async def mark_task_plan_pending(
        self, task_id: str, plan_json: str
    ) -> bool:
        """Move a task to need_decision with a structured plan payload."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET status = 'need_decision', "
                "report_status = 'need_decision', "
                "pending_approval_scope = 'plan_approval', plan_json = ?, "
                "updated_at = ? WHERE task_id = ?",
                (plan_json, utc_now(), task_id),
            ).rowcount
            > 0
        )

    async def set_thread_workspace(
        self, thread_key: str, workspace: str
    ) -> None:
        """Persist the active workspace label for one thread."""
        cleaned = workspace.strip()
        if not cleaned:
            raise ValueError("workspace must be non-empty")

        def _upd(conn: sqlite3.Connection) -> None:
            now = utc_now()
            conn.execute(
                "INSERT INTO threads(thread_key, source, workspace, updated_at) "
                "VALUES (?, 'feishu', ?, ?) "
                "ON CONFLICT(thread_key) DO UPDATE SET "
                "workspace = excluded.workspace, updated_at = excluded.updated_at",
                (thread_key, cleaned, now),
            )

        await self._run_write(_upd)

    async def resolve_dm_thread_key(self, chat_id: str) -> str:
        """Return the latest unarchived DM topic, or mint a fresh one after /new."""
        base = f"feishu:dm:{chat_id.strip()}"
        row = await self._locked(
            lambda: self._conn.execute(
                "SELECT thread_key, archived_at FROM threads "
                "WHERE thread_key = ? OR thread_key LIKE ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (base, f"{base}#%"),
            ).fetchone()
        )
        if row is None:
            return base
        if row["archived_at"] is None:
            return str(row["thread_key"])
        return f"{base}#{int(time.time() * 1000)}"

    async def archive_thread(self, thread_key: str) -> bool:
        """Mark a thread archived (UI-hidden; not physically purged)."""
        return await self._set_thread_stamp(thread_key, "archived_at")

    async def unarchive_thread(self, thread_key: str) -> bool:
        """Restore an archived thread back to the default sidebar list."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET archived_at = NULL, updated_at = ? "
                "WHERE thread_key = ?",
                (utc_now(), thread_key),
            ).rowcount
            > 0
        )

    async def mark_thread_dreamed_if_idle(self, thread_key: str) -> bool:
        """Mark dreamed only if thread is still idle; never auto-archives."""

        def _upd(conn: sqlite3.Connection) -> bool:
            now = utc_now()
            cur = conn.execute(
                "UPDATE threads SET dreamed_at = ?, updated_at = ? "
                "WHERE thread_key = ? AND active_task_id IS NULL "
                f"AND {_NO_OPEN_CARD_TASKS_SQL}",
                (now, now, thread_key),
            )
            return cur.rowcount > 0

        return await self._run_write(_upd)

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

        await self._submit(_delete)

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
                f"AND {_NO_OPEN_CARD_TASKS_SQL} "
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
                    f"AND {_NO_OPEN_CARD_TASKS_SQL} "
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
        query: str | None = None,
    ) -> tuple[ThreadRecord, ...]:
        """List threads newest-first with optional source, archive, and text filters."""
        clauses, params = _thread_filter_clauses(
            source, include_archived, query
        )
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

    async def list_sidebar_payload(
        self,
        *,
        source: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
    ) -> tuple[tuple[ThreadRecord, ...], tuple[ThreadGroupRecord, ...]]:
        """Load sidebar threads and group metadata under a single lock."""
        bounded = max(1, min(int(limit), 200))
        clauses, base_params = _thread_filter_clauses(
            source, include_archived, None
        )
        where_sql = " AND ".join(clauses)
        term = (query or "").strip()

        def _load(
            conn: sqlite3.Connection,
        ) -> tuple[
            tuple[ThreadRecord, ...], tuple[ThreadGroupRecord, ...]
        ]:
            join_cond = "t.group_id = g.group_id AND t.purged_at IS NULL"
            join_params: list[Any] = []
            if source:
                norm = normalize_source(source)
                if norm == "feishu":
                    join_cond += (
                        " AND (t.source = 'feishu' OR "
                        "t.source LIKE 'feishu\\_%' ESCAPE '\\')"
                    )
                else:
                    join_cond += " AND t.source = ?"
                    join_params.append(norm)
            visible_cond = (
                "1 = 1" if include_archived else "t.archived_at IS NULL"
            )
            group_rows = conn.execute(
                "SELECT g.group_id, g.name, g.sort_order, g.collapsed, "
                "g.created_at, "
                "COUNT(t.thread_key) AS total_count, "
                "COUNT(CASE WHEN " + visible_cond
                + " THEN t.thread_key END) AS thread_count, "
                "COALESCE(SUM(CASE WHEN " + visible_cond
                + " AND t.active_task_id IS NOT NULL "
                "THEN 1 ELSE 0 END), 0) AS active_count "
                "FROM thread_groups g LEFT JOIN threads t ON "
                + join_cond
                + " GROUP BY g.group_id "
                "ORDER BY g.sort_order ASC, g.created_at ASC",
                join_params,
            ).fetchall()
            groups = tuple(_row_to_thread_group(r) for r in group_rows)
            if term:
                q_clauses, q_params = _thread_filter_clauses(
                    source, include_archived, term
                )
                q_params.append(bounded)
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE {' AND '.join(q_clauses)} "
                    "ORDER BY updated_at DESC LIMIT ?",
                    q_params,
                ).fetchall()
            elif group_id:
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE {where_sql} "
                    "AND group_id = ? "
                    "ORDER BY sort_order DESC, updated_at DESC LIMIT ?",
                    [*base_params, group_id, bounded],
                ).fetchall()
            elif not groups:
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE {where_sql} "
                    "ORDER BY updated_at DESC LIMIT ?",
                    [*base_params, bounded],
                ).fetchall()
            else:
                expanded = [g.group_id for g in groups if not g.collapsed][
                    :25
                ]
                branch_sql = (
                    "SELECT rowid AS _rid, updated_at, sort_order FROM threads "
                    f"WHERE {where_sql} "
                    "AND {gid_cond} "
                    "ORDER BY sort_order DESC, updated_at DESC LIMIT ?"
                )
                parts = [
                    "SELECT * FROM ("
                    + branch_sql.format(gid_cond="group_id IS NULL")
                    + ")"
                ]
                params: list[Any] = [*base_params, bounded]
                for gid in expanded:
                    parts.append(
                        "SELECT * FROM ("
                        + branch_sql.format(gid_cond="group_id = ?")
                        + ")"
                    )
                    params.extend([*base_params, gid, bounded])
                params.append(200)
                rows = conn.execute(
                    "SELECT th.* FROM threads th JOIN (SELECT * FROM ("
                    + " UNION ALL ".join(parts)
                    + ") ORDER BY updated_at DESC LIMIT ?) u "
                    "ON th.rowid = u._rid ORDER BY u.updated_at DESC",
                    params,
                ).fetchall()
            threads = tuple(_row_to_thread(r) for r in rows)
            return threads, groups

        return await self._read_fast(_load)

    async def create_thread_group(self, name: str) -> ThreadGroupRecord:
        """Create a sidebar session group appended after existing groups."""
        cleaned = normalize_group_name(name)

        def _create(conn: sqlite3.Connection) -> ThreadGroupRecord:
            gid = new_id("grp")
            now = utc_now()
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order) + 1, 0) AS nxt "
                "FROM thread_groups"
            ).fetchone()
            nxt = int(row["nxt"]) if row is not None else 0
            conn.execute(
                "INSERT INTO thread_groups("
                "group_id, name, sort_order, collapsed, created_at) "
                "VALUES (?, ?, ?, 0, ?)",
                (gid, cleaned, nxt, now),
            )
            return ThreadGroupRecord(gid, cleaned, nxt, False, now)

        return await self._run_write(_create)

    async def update_thread_group(
        self,
        group_id: str,
        *,
        name: str | None = None,
        collapsed: bool | None = None,
    ) -> ThreadGroupRecord | None:
        """Rename or collapse/expand a group; None if it does not exist."""
        cleaned: str | None = None
        if name is not None:
            cleaned = normalize_group_name(name)

        def _update(conn: sqlite3.Connection) -> ThreadGroupRecord | None:
            sets: list[str] = []
            params: list[Any] = []
            if cleaned is not None:
                sets.append("name = ?")
                params.append(cleaned)
            if collapsed is not None:
                sets.append("collapsed = ?")
                params.append(1 if collapsed else 0)
            if sets:
                params.append(group_id)
                cur = conn.execute(
                    "UPDATE thread_groups SET " + ", ".join(sets)
                    + " WHERE group_id = ?",
                    params,
                )
                if cur.rowcount == 0:
                    return None
            row = conn.execute(
                "SELECT * FROM thread_groups WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return _row_to_thread_group(row) if row is not None else None

        return await self._run_write(_update)

    async def delete_thread_group(self, group_id: str) -> bool:
        """Dissolve a group: unassign members without touching timestamps."""

        def _delete(conn: sqlite3.Connection) -> bool:
            conn.execute(
                "UPDATE threads SET group_id = NULL, sort_order = 0 "
                "WHERE group_id = ?",
                (group_id,),
            )
            return (
                conn.execute(
                    "DELETE FROM thread_groups WHERE group_id = ?",
                    (group_id,),
                ).rowcount
                > 0
            )

        return await self._run_write(_delete)

    async def set_thread_group(
        self,
        thread_key: str,
        group_id: str | None,
        *,
        target_thread_key: str | None = None,
        position: str = "before",
    ) -> bool:
        """Move a thread into a group slot (or ungroup) without touching updated_at."""
        if position not in ("before", "after"):
            raise ValueError("invalid_position")

        def _set(conn: sqlite3.Connection) -> bool:
            if group_id is not None:
                found = conn.execute(
                    "SELECT 1 FROM thread_groups WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if found is None:
                    raise ValueError("group_not_found")
            exists = conn.execute(
                "SELECT 1 FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            if exists is None:
                return False
            if group_id is None:
                conn.execute(
                    "UPDATE threads SET group_id = NULL, sort_order = 0 "
                    "WHERE thread_key = ?",
                    (thread_key,),
                )
                return True

            if target_thread_key:
                target_row = conn.execute(
                    "SELECT group_id FROM threads "
                    "WHERE thread_key = ? AND purged_at IS NULL",
                    (target_thread_key,),
                ).fetchone()
                if (
                    target_row is None
                    or str(target_row["group_id"] or "") != group_id
                ):
                    raise ValueError("invalid_drop_target")
            members = [
                (str(r["thread_key"]), int(r["sort_order"] or 0))
                for r in conn.execute(
                    "SELECT thread_key, sort_order FROM threads "
                    "WHERE group_id = ? AND purged_at IS NULL "
                    "AND thread_key != ? "
                    "ORDER BY sort_order DESC, updated_at DESC, thread_key ASC",
                    (group_id, thread_key),
                ).fetchall()
            ]
            idx = 0
            if target_thread_key:
                keys = [k for k, _ in members]
                if target_thread_key in keys:
                    hit = keys.index(target_thread_key)
                    idx = hit if position == "before" else hit + 1

            if not members:
                new_order = 1024
            elif idx <= 0:
                new_order = members[0][1] + 1024
            elif idx >= len(members):
                new_order = members[-1][1] - 1024
            else:
                upper = members[idx - 1][1]
                lower = members[idx][1]
                new_order = (upper + lower) // 2

            if (
                len(members) >= 2
                and 0 < idx < len(members)
                and members[idx - 1][1] - members[idx][1] < 2
            ):
                ordered = [k for k, _ in members]
                ordered.insert(idx, thread_key)
                count = len(ordered)
                for pos, tk in enumerate(ordered):
                    conn.execute(
                        "UPDATE threads SET sort_order = ? WHERE thread_key = ?",
                        ((count - pos) * 1024, tk),
                    )
                new_order = (count - idx) * 1024

            conn.execute(
                "UPDATE threads SET group_id = ?, sort_order = ? "
                "WHERE thread_key = ?",
                (group_id, new_order, thread_key),
            )
            return True

        return await self._run_write(_set)

    async def sort_thread_group_by_activity(self, group_id: str) -> bool:
        """Rewrite one group's manual order to match updated_at DESC."""

        def _sort(conn: sqlite3.Connection) -> bool:
            exists = conn.execute(
                "SELECT 1 FROM thread_groups WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if exists is None:
                return False
            rows = conn.execute(
                "SELECT thread_key FROM threads "
                "WHERE group_id = ? AND purged_at IS NULL "
                "ORDER BY updated_at DESC, thread_key ASC",
                (group_id,),
            ).fetchall()
            count = len(rows)
            for idx, row in enumerate(rows):
                conn.execute(
                    "UPDATE threads SET sort_order = ? WHERE thread_key = ?",
                    ((count - idx) * 1024, str(row["thread_key"])),
                )
            return True

        return await self._run_write(_sort)

    async def first_prompts_for_threads(
        self, thread_keys: list[str]
    ) -> dict[str, str]:
        """Return first ingress prompt line per thread for readable UI titles."""
        keys = [k for k in dict.fromkeys(thread_keys) if k]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)

        def _query() -> dict[str, str]:
            rows = self._conn.execute(
                "SELECT thread_key, prompt FROM tasks "
                f"WHERE kind = 'ingress' AND thread_key IN ({placeholders}) "
                "ORDER BY created_at ASC",
                keys,
            ).fetchall()
            titles: dict[str, str] = {}
            for row in rows:
                tk = str(row["thread_key"])
                if tk not in titles:
                    titles[tk] = auto_title_from_prompt(str(row["prompt"]))
            return titles

        return await self._locked(_query)

    async def set_thread_title(self, thread_key: str, title: str) -> bool:
        """Persist a user-defined title (<=20 chars; empty clears override)."""
        cleaned = normalize_custom_title(title)
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET custom_title = ?, updated_at = ? "
                "WHERE thread_key = ?",
                (cleaned, utc_now(), thread_key),
            ).rowcount
            > 0
        )

    async def search_threads_by_title(
        self, query: str, *, limit: int = 10
    ) -> list[ThreadTitleMatch]:
        """Find threads by custom title, thread_key, or first ingress prompt."""
        cleaned = query.strip()
        if not cleaned:
            return []
        like = f"%{cleaned}%"
        prefix = f"{cleaned}%"

        def _search() -> list[ThreadTitleMatch]:
            rows = self._conn.execute(
                "SELECT th.*, ("
                "  SELECT prompt FROM tasks t "
                "  WHERE t.thread_key = th.thread_key AND t.kind = 'ingress' "
                "  ORDER BY created_at ASC, rowid ASC LIMIT 1"
                ") AS first_prompt, COALESCE(th.last_session_id, ("
                "  SELECT session_id FROM tasks lt "
                "  WHERE lt.thread_key = th.thread_key "
                "  ORDER BY created_at DESC, rowid DESC LIMIT 1"
                "), '') AS resolved_sid "
                "FROM threads th WHERE th.purged_at IS NULL AND ("
                "  LOWER(th.custom_title) LIKE LOWER(?) "
                "  OR LOWER(th.thread_key) LIKE LOWER(?) "
                "  OR EXISTS ("
                "    SELECT 1 FROM tasks t "
                "    WHERE t.thread_key = th.thread_key AND t.kind = 'ingress' "
                "    AND LOWER(t.prompt) LIKE LOWER(?)"
                "  )"
                ") ORDER BY "
                "  CASE WHEN LOWER(th.custom_title) = LOWER(?) THEN 0 "
                "       WHEN LOWER(th.custom_title) LIKE LOWER(?) THEN 1 "
                "       ELSE 2 END, "
                "  th.updated_at DESC LIMIT ?",
                (like, like, like, cleaned, prefix, limit),
            ).fetchall()
            out: list[ThreadTitleMatch] = []
            for row in rows:
                th = _row_to_thread(row)
                auto = auto_title_from_prompt(str(row["first_prompt"] or ""))
                out.append(
                    ThreadTitleMatch(
                        thread=th,
                        title=display_thread_title(th, auto)
                        or th.thread_key,
                        session_id=str(row["resolved_sid"] or ""),
                    )
                )
            return out

        return await self._locked(_search)

    async def upsert_trace_fts(
        self,
        *,
        session_id: str,
        thread_key: str,
        source: str,
        specialist: str,
        content: str,
        task_id: str = "",
    ) -> None:
        """Index searchable trace text into Nika's independent FTS5 table."""

        def _write() -> None:
            with self._write_tx() as conn:
                if task_id:
                    conn.execute(
                        "DELETE FROM trace_search_fts WHERE task_id = ?",
                        (task_id,),
                    )
                else:
                    conn.execute(
                        "DELETE FROM trace_search_fts "
                        "WHERE session_id = ? AND task_id = ''",
                        (session_id,),
                    )
                conn.execute(
                    "INSERT INTO trace_search_fts("
                    "task_id, session_id, thread_key, source, specialist, "
                    "occurred_at, content"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        session_id,
                        thread_key,
                        source,
                        specialist,
                        utc_now(),
                        content,
                    ),
                )

        await self._submit(_write)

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
                "occurred_at, snippet(trace_search_fts, -1, '[', ']', '...', 18) "
                "AS snip FROM trace_search_fts WHERE trace_search_fts MATCH ?"
            )
            params: list[Any] = [safe_query]
            if source:
                normalized = normalize_source(source)
                if normalized == "feishu":
                    sql += (
                        " AND (source = 'feishu' OR "
                        "source LIKE 'feishu\\_%' ESCAPE '\\')"
                    )
                else:
                    sql += " AND source = ?"
                    params.append(normalized)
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
        target_source: str = IngressSource.FEISHU_DM,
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

        return await self._submit(_insert)

    async def list_due_schedules(
        self, now_iso: str
    ) -> tuple[ScheduleRecord, ...]:
        """Return enabled schedules whose next_run_at <= now_iso (Catch-up safe)."""
        cutoff = _parse_utc_iso(now_iso)

        def _fetch() -> tuple[ScheduleRecord, ...]:
            rows = self._conn.execute(
                "SELECT * FROM schedules WHERE enabled = 1 "
                "ORDER BY next_run_at ASC"
            ).fetchall()
            due: list[ScheduleRecord] = []
            for r in rows:
                rec = _row_to_schedule(r)
                try:
                    if _parse_utc_iso(rec.next_run_at) <= cutoff:
                        due.append(rec)
                except ValueError:
                    if rec.next_run_at <= now_iso:
                        due.append(rec)
            return tuple(due)

        return await self._locked(_fetch)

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
        return await self._run_write(
            lambda conn: conn.execute(
                "DELETE FROM schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).rowcount
            > 0
        )

    async def advance_schedule(
        self,
        schedule_id: str,
        *,
        last_run_at: str,
        next_run_at: str,
        enabled: bool,
    ) -> bool:
        """Advance last_run_at/next_run_at (or disable once-schedules) atomically."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE schedules SET last_run_at = ?, next_run_at = ?, "
                "enabled = ? WHERE schedule_id = ?",
                (last_run_at, next_run_at, 1 if enabled else 0, schedule_id),
            ).rowcount
            > 0
        )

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
        """Fetch the latest task for a nextloop session_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id,),
        )

    async def get_previous_session_task(
        self, session_id: str, *, exclude_task_id: str
    ) -> TaskRecord | None:
        """Fetch the prior non-consult task on session_id before exclude_task_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ? AND task_id != ? "
            "AND kind != 'consult' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id, exclude_task_id),
        )

    async def get_tasks_by_ids(
        self, task_ids: Sequence[str]
    ) -> dict[str, TaskRecord]:
        """Batch-fetch tasks by task_id."""
        ids = [tid for tid in dict.fromkeys(task_ids) if tid]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)

        def _query(conn: sqlite3.Connection) -> dict[str, TaskRecord]:
            rows = conn.execute(
                f"SELECT * FROM tasks WHERE task_id IN ({placeholders})", ids
            ).fetchall()
            return {str(r["task_id"]): _row_to_task(r) for r in rows}

        return await self._read_fast(_query)

    async def get_threads_by_keys(
        self, thread_keys: Sequence[str]
    ) -> dict[str, ThreadRecord]:
        """Batch-fetch threads by thread_key."""
        keys = [k for k in dict.fromkeys(thread_keys) if k]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)

        def _query(conn: sqlite3.Connection) -> dict[str, ThreadRecord]:
            rows = conn.execute(
                f"SELECT * FROM threads WHERE thread_key IN ({placeholders})",
                keys,
            ).fetchall()
            return {str(r["thread_key"]): _row_to_thread(r) for r in rows}

        return await self._read_fast(_query)

    async def get_thread_reply_target(
        self, thread_key: str
    ) -> ReplyTarget | None:
        """Return the most recent external reply target seen on thread_key."""
        return await self._read_fast(
            lambda conn: _thread_reply_target_locked(conn, thread_key)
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

        def _fetch(conn: sqlite3.Connection) -> ThreadRecord | None:
            row = conn.execute(
                "SELECT * FROM threads WHERE thread_key = ?", (thread_key,)
            ).fetchone()
            return _row_to_thread(row) if row is not None else None

        return await self._read_fast(_fetch)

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

    async def mark_async_reply_delivered(self, task_id: str) -> bool:
        """Record that an async child result was steered or queued to main."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET reply_delivered_at = ? "
                "WHERE task_id = ? AND reply_delivered_at IS NULL",
                (utc_now(), task_id),
            ).rowcount
            > 0
        )

    async def list_unwoken_detached_children(
        self, *, limit: int = 100
    ) -> tuple[tuple[TaskRecord, TaskRecord], ...]:
        """Find settled async_wait children (main DONE) never replied to main."""
        sql = (
            "SELECT c.*, p.task_id AS pid "
            "FROM tasks c INDEXED BY tasks_async_unwoken_idx "
            "JOIN tasks p ON p.task_id = c.parent_task_id "
            "WHERE c.async_wait = 1 AND c.kind = 'dispatch' "
            "AND c.reply_delivered_at IS NULL "
            "AND p.specialist = 'main' AND p.status = 'done' "
            "AND c.status IN ('done', 'need_decision', 'blocked') "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM tasks r WHERE r.parent_task_id = c.task_id "
            "  AND r.origin_call_id = 'peer_reply_' || c.task_id"
            ") ORDER BY c.updated_at DESC LIMIT ?"
        )

        def _read(
            conn: sqlite3.Connection,
        ) -> tuple[tuple[TaskRecord, TaskRecord], ...]:
            rows = conn.execute(sql, (max(1, limit),)).fetchall()
            pids = list(dict.fromkeys(str(r["pid"]) for r in rows))
            if not pids:
                return ()
            marks = ",".join("?" for _ in pids)
            parents = {
                str(r["task_id"]): _row_to_task(r)
                for r in conn.execute(
                    f"SELECT * FROM tasks WHERE task_id IN ({marks})",
                    pids,
                ).fetchall()
            }
            return tuple(
                (_row_to_task(r), parents[str(r["pid"])])
                for r in rows
                if str(r["pid"]) in parents
            )

        return await self._read_fast(_read)

    async def get_child_by_call_id(
        self, parent_task_id: str, call_id: str
    ) -> TaskRecord | None:
        """Look up a child task by (parent_task_id, origin_call_id)."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE parent_task_id = ? "
            "AND origin_call_id = ?",
            (parent_task_id, call_id),
        )

    async def get_handoff_child(self, parent_task_id: str) -> TaskRecord | None:
        """Look up the main handoff child created for parent_task_id."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE parent_task_id = ? "
            "AND origin_call_id = ?",
            (parent_task_id, f"handoff_{parent_task_id}"),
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
