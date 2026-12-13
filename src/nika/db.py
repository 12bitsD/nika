"""SQLite WAL task ledger, v2 schema migration, output log, FTS5, and schedules.

Spec / Ownership:
- Owns atomic ingress dedupe, per-thread active_task_id exclusivity, child
  task idempotency (consult_peer unique index), atomic handoff creation,
  schema migrations (user_version=19), output_events, search_docs/FTS5,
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
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from nextloop import new_id, utc_now

from .contracts import (
    QUEUE_TOMBSTONE_MARKERS,
    TASK_EXECUTABLE_STATUSES,
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_WAITING_APPROVAL_STATUSES,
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
from .error_view import redact_display_text
from .file_snapshot import put_blob
from .ledger_records import (
    APPROVAL_SCOPES as APPROVAL_SCOPES,
)
from .ledger_records import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from .ledger_records import (
    STOP_REASON_PARENT_CANCEL as STOP_REASON_PARENT_CANCEL,
)
from .ledger_records import (
    STOP_REASON_REJECT as STOP_REASON_REJECT,
)
from .ledger_records import (
    STOP_REASON_USER as STOP_REASON_USER,
)
from .ledger_records import (
    WATCH_AUTONOMIES as WATCH_AUTONOMIES,
)
from .ledger_records import (
    WATCH_STATES as WATCH_STATES,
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
    OutboxRecord as OutboxRecord,
)
from .ledger_records import (
    ScheduleRecord as ScheduleRecord,
)
from .ledger_records import (
    SearchHit as SearchHit,
)
from .ledger_records import (
    SettlePolicy as SettlePolicy,
)
from .ledger_records import (
    TaskRecord as TaskRecord,
)
from .ledger_records import (
    ThreadActivity as ThreadActivity,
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
    WatchEventRecord as WatchEventRecord,
)
from .ledger_records import (
    WatchRecord as WatchRecord,
)
from .ledger_records import (
    _approval_scope_from_text,
    _decode_target,
    _encode_target,
    _row_to_outbox,
    _row_to_output,
    _row_to_task,
    _row_to_thread,
    _row_to_thread_group,
    _row_to_watch,
    _row_to_watch_event,
    _validated_approval_scope,
    _watch_to_schedule,
    auto_title_from_prompt,
    display_thread_title,
    normalize_custom_title,
    normalize_group_name,
    normalize_watch_target_source,
    truncate_thread_title,
)
from .models import UsageEvent
from .progress import (
    encode_waiting_approval,
    fallback_waiting_approval_snapshot,
    plan_brief_from_json,
)
from .redaction import redact_secrets
from .search_index import (
    SEARCH_SCHEMA_SQL,
    clean_query,
    index_search_backlog,
    query_search_docs,
    search_backlog_size,
)
from .watch_expr import validate_expr
from .watch_fsm import (
    TERMINAL_WATCH_STATES as _WATCH_TERMINAL_STATES,
)
from .watch_fsm import (
    WatchSnapshot,
    step_watch,
)
from .wish_mode import (
    WISH_MISSION_PREFIX,
    WISH_SPECIALIST,
    is_wish_prompt,
    wish_requests_fix,
)
from .write_journal import JournalEntry

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

def _task_status_in(statuses: frozenset[TaskStatus]) -> str:
    """Render a deterministic SQL IN-list from an authoritative set."""
    return ", ".join(f"'{s.value}'" for s in TaskStatus if s in statuses)


_EXECUTABLE_STATUS_IN = _task_status_in(TASK_EXECUTABLE_STATUSES)
_OPEN_STATUS_IN = _task_status_in(TASK_OPEN_STATUSES)
_WAITING_APPROVAL_STATUS_IN = _task_status_in(
    TASK_WAITING_APPROVAL_STATUSES
)
_TERMINAL_STATUS_IN = _task_status_in(TASK_TERMINAL_STATUSES)

# Product policy exceptions (see P2-S2 FSM contract §1.1):
# 1. A blocked/need_decision latest run still suspends the Watch itself,
#    but only TASK_OPEN_STATUSES hold an active lease.
_WATCH_OPEN_TASK_STATUSES: frozenset[TaskStatus] = TASK_OPEN_STATUSES
_WATCH_SUSPENDED_STATUSES = TASK_OPEN_STATUSES | {TaskStatus.BLOCKED}
_WATCH_SUSPENDED_STATUS_IN = _task_status_in(_WATCH_SUSPENDED_STATUSES)
# 2. Read-only route check: need_decision/blocked decide START_NEW; a blocked
#    row is never rewritten or revived as a side effect of routing.
_ROUTE_DECISION_OR_BLOCKED = TASK_WAITING_APPROVAL_STATUSES | {
    TaskStatus.BLOCKED
}
_ROUTE_DECISION_OR_BLOCKED_IN = _task_status_in(_ROUTE_DECISION_OR_BLOCKED)
# 3. Detached children still wake main on terminal / interrupted outcomes.
_DETACHED_WAKE_STATUSES = frozenset(
    {
        TaskStatus.DONE,
        TaskStatus.NEED_DECISION,
        TaskStatus.BLOCKED,
        TaskStatus.INTERRUPTED,
        TaskStatus.FAILED,
    }
)
_DETACHED_WAKE_STATUS_IN = _task_status_in(_DETACHED_WAKE_STATUSES)

_WATCH_LEASE_SECONDS = 1800
_WATCH_REASON_CAP = 20
_WATCH_NOTE_CAP = 50


class _Unset:
    pass


_UNSET = _Unset()

_TASKS_COLUMNS = (
    "task_id, session_id, parent_task_id, origin_event_id, origin_call_id, "
    "thread_key, kind, specialist, depth, status, report_status, prompt, "
    "reply_target_json, summary, final_message_id, created_at, updated_at, "
    "pending_approval_scope, live_card_id, handoff_target"
)

_LOCAL_JOBS_TABLE_BODY = (
    "(job_id TEXT PRIMARY KEY, pgid INTEGER NOT NULL, "
    "status TEXT NOT NULL, command TEXT NOT NULL, cwd TEXT NOT NULL, "
    "created_at TEXT NOT NULL, exited_at TEXT, exit_code INTEGER, "
    "log_path TEXT NOT NULL, started_token TEXT NOT NULL DEFAULT '', "
    "timeout_seconds REAL, thread_key TEXT NOT NULL DEFAULT '')"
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
    reply_claimed_at TEXT,
    watch_id        TEXT,
    plan_taint      INTEGER NOT NULL DEFAULT 0,
    plan_json       TEXT NOT NULL DEFAULT '',
    stop_reason     TEXT NOT NULL DEFAULT '',
    granted_approval_scope TEXT NOT NULL DEFAULT '',
    waiting_approval_json TEXT NOT NULL DEFAULT ''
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

_OUTBOX_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS delivery_outbox (
    outbox_id           TEXT PRIMARY KEY,
    thread_key          TEXT NOT NULL,
    task_id             TEXT,
    kind                TEXT NOT NULL CHECK (
                        kind IN ('final', 'need_decision', 'error')),
    idempotency_key     TEXT NOT NULL UNIQUE,
    reply_target_json   TEXT,
    chunk_index         INTEGER NOT NULL DEFAULT 0,
    text                TEXT NOT NULL,
    footer              TEXT NOT NULL DEFAULT '',
    approval_brief_json TEXT NOT NULL DEFAULT '',
    alert_reason        TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (
                        status IN (
                            'pending', 'sent', 'acked', 'superseded'
                        )),
    claimed_at          TEXT NOT NULL DEFAULT '',
    attempts            INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT NOT NULL DEFAULT '',
    external_id         TEXT NOT NULL DEFAULT '',
    sent_at             TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delivery_outbox_status
    ON delivery_outbox (status, created_at);
CREATE INDEX IF NOT EXISTS idx_delivery_outbox_task
    ON delivery_outbox (task_id, status);
CREATE INDEX IF NOT EXISTS idx_delivery_outbox_gc
    ON delivery_outbox (status, updated_at);
"""

_V19_OBSERVABILITY_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS dreaming_runs (
    run_id          TEXT PRIMARY KEY,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    model_id        TEXT NOT NULL DEFAULT '',
    specialist      TEXT NOT NULL DEFAULT 'dreaming',
    input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    cached_tokens   INTEGER NOT NULL DEFAULT 0,
    est_cost_usd    REAL NOT NULL DEFAULT 0.0,
    latency_ms      REAL NOT NULL DEFAULT 0.0,
    threads_scanned INTEGER NOT NULL DEFAULT 0,
    added_count     INTEGER NOT NULL DEFAULT 0,
    updated_count   INTEGER NOT NULL DEFAULT 0,
    superseded_count INTEGER NOT NULL DEFAULT 0,
    archived_count  INTEGER NOT NULL DEFAULT 0,
    gate0_skipped   INTEGER NOT NULL DEFAULT 0,
    rejected_json   TEXT NOT NULL DEFAULT '[]',
    conflict_count  INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'running',
    error           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS dreaming_runs_started_idx
    ON dreaming_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS task_approvals (
    approval_id     TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    thread_key      TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (
                    action IN (
                        'requested', 'granted', 'rejected', 'cancelled'
                    )),
    actor           TEXT NOT NULL DEFAULT '',
    scope           TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_approvals_task_idx
    ON task_approvals(task_id, created_at);
CREATE INDEX IF NOT EXISTS task_approvals_thread_idx
    ON task_approvals(thread_key, created_at DESC);

CREATE TABLE IF NOT EXISTS attachments_meta (
    attachment_id   TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL DEFAULT '',
    thread_key      TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT '',
    filename        TEXT NOT NULL DEFAULT '',
    mime_type       TEXT NOT NULL DEFAULT '',
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attachments_meta_session_idx
    ON attachments_meta(session_id, created_at)
    WHERE session_id != '';
CREATE INDEX IF NOT EXISTS attachments_meta_thread_idx
    ON attachments_meta(thread_key, created_at)
    WHERE thread_key != '';
"""

_V19_USAGE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("day_local", "TEXT NOT NULL DEFAULT ''"),
    ("thread_key", "TEXT NOT NULL DEFAULT ''"),
    ("task_id", "TEXT NOT NULL DEFAULT ''"),
    ("session_id", "TEXT NOT NULL DEFAULT ''"),
    ("purpose", "TEXT NOT NULL DEFAULT 'inference'"),
    ("status", "TEXT NOT NULL DEFAULT 'success'"),
    ("error_kind", "TEXT NOT NULL DEFAULT ''"),
    ("ttft_ms", "REAL NOT NULL DEFAULT 0"),
    ("latency_ms", "REAL NOT NULL DEFAULT 0"),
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
CREATE TABLE IF NOT EXISTS control_receipts (
    event_id    TEXT PRIMARY KEY,
    action      TEXT NOT NULL,
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{{}}',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS control_receipts_thread_idx
    ON control_receipts(thread_key, created_at DESC);

CREATE TABLE IF NOT EXISTS tasks {_TASKS_TABLE_BODY};
CREATE TABLE IF NOT EXISTS local_jobs {_LOCAL_JOBS_TABLE_BODY};
CREATE TABLE IF NOT EXISTS file_checkpoints (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    checkpoint_id TEXT NOT NULL UNIQUE,
    thread_key    TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'turn',
    prompt        TEXT NOT NULL DEFAULT '',
    file_count    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_checkpoints_thread
    ON file_checkpoints(thread_key, seq DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_file_checkpoints_task
    ON file_checkpoints(thread_key, task_id, kind);

CREATE TABLE IF NOT EXISTS checkpoint_blobs (
    sha256 TEXT PRIMARY KEY,
    data   BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoint_entries (
    checkpoint_id TEXT NOT NULL,
    path          TEXT NOT NULL,
    before_hash   TEXT NOT NULL,
    after_hash    TEXT NOT NULL,
    PRIMARY KEY (checkpoint_id, path)
);
CREATE INDEX IF NOT EXISTS idx_checkpoint_entries_cp
    ON checkpoint_entries(checkpoint_id);

CREATE TABLE IF NOT EXISTS rewind_backups (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    backup_id   TEXT NOT NULL UNIQUE,
    thread_key  TEXT NOT NULL,
    anchor_task_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rewind_backups_thread
    ON rewind_backups(thread_key, seq DESC);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_consult_call_idx
    ON tasks(parent_task_id, origin_call_id) WHERE kind = 'consult';
CREATE INDEX IF NOT EXISTS tasks_session_idx ON tasks(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_running_session_idx
    ON tasks(session_id) WHERE status = 'running';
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
    fork_request_id TEXT,
    last_read_seq INTEGER NOT NULL DEFAULT 0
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
CREATE UNIQUE INDEX IF NOT EXISTS tasks_peer_reply_call_idx
    ON tasks (parent_task_id, origin_call_id)
    WHERE origin_call_id LIKE 'peer_reply_%';

{_OUTBOX_TABLE_SQL}

{SEARCH_SCHEMA_SQL}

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
    watch_id      TEXT,
    day_local     TEXT NOT NULL DEFAULT '',
    thread_key    TEXT NOT NULL DEFAULT '',
    task_id       TEXT NOT NULL DEFAULT '',
    session_id    TEXT NOT NULL DEFAULT '',
    purpose       TEXT NOT NULL DEFAULT 'inference',
    status        TEXT NOT NULL DEFAULT 'success',
    error_kind    TEXT NOT NULL DEFAULT '',
    ttft_ms       REAL NOT NULL DEFAULT 0,
    latency_ms    REAL NOT NULL DEFAULT 0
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
    updated_at     TEXT NOT NULL,
    schedule_id    TEXT,
    target_source  TEXT NOT NULL DEFAULT '',
    last_run_at    TEXT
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
CREATE UNIQUE INDEX IF NOT EXISTS watches_schedule_idx
    ON watches(schedule_id) WHERE schedule_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS watch_events_watch_idx
    ON watch_events(watch_id);
CREATE INDEX IF NOT EXISTS watches_lease_idx
    ON watches(lease_task_id) WHERE lease_task_id IS NOT NULL;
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
    "updated_at, async_wait, watch_id, plan_taint, granted_approval_scope) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, "
    "?, ?, ?, ?, ?, ?) RETURNING *"
)


_LATEST_CARD_AGENT_SQL = (
    "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
    "AND kind != 'consult' "
    "ORDER BY created_at DESC, rowid DESC LIMIT 1"
)
_ACTIVE_SESSION_TASK_SQL = (
    "SELECT * FROM tasks WHERE session_id = ? "
    f"AND status IN ({_EXECUTABLE_STATUS_IN}) "
    "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
    "created_at ASC, rowid ASC LIMIT 1"
)
_NO_OPEN_CARD_TASKS_SQL = (
    "NOT EXISTS (SELECT 1 FROM tasks open_t "
    "WHERE open_t.thread_key = threads.thread_key "
    "AND open_t.kind != 'consult' "
    f"AND open_t.status IN ({_OPEN_STATUS_IN}))"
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
    requested = parse_specialist(envelope.requested_specialist or prior)
    if (
        t_row is not None
        and str(requested) != prior
        and str(requested) != WISH_SPECIALIST
    ):
        conn.execute(
            "UPDATE threads SET focus_specialist = ?, updated_at = ? "
            "WHERE thread_key = ?",
            (str(requested), now, envelope.thread_key),
        )
    if is_wish_prompt(envelope.prompt):
        return WISH_SPECIALIST
    if str(requested) == WISH_SPECIALIST:
        return prior if str(prior) != WISH_SPECIALIST else "main"
    return requested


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


@dataclass(frozen=True)
class DispatchDetachGate:
    """Same-card approval gate and un-consumed detached dispatch siblings."""

    nd_gate: bool = False
    open_detached_sibling: bool = False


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
_PICKED_SESSION_CTE = (
    "WITH picked AS (SELECT t.rowid AS rid FROM tasks t "
    "WHERE t.session_id = ? AND t.kind != 'consult' "
    f"AND t.status IN ({_EXECUTABLE_STATUS_IN}) "
    f"ORDER BY {_QUEUE_ORDER_SQL} LIMIT ?) "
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
        self._snapshot_conn: sqlite3.Connection | None = None
        self._snapshot_lock = threading.Lock()
        self._daily_cost_cache: dict[str, float] = {}
        epoch_token = uuid4().hex[:16]
        if str(path) != ":memory:":
            with suppress(OSError):
                st = Path(path).stat()
                epoch_token = f"{epoch_token}:{st.st_dev:x}:{st.st_ino:x}"
        self._epoch = epoch_token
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
                self._snapshot_conn = (
                    self._open_fast_reader()
                    if self._read_conn is not None
                    else None
                )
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

    def _migrate_v11_locked(self) -> None:
        has_watches = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watches'"
        ).fetchone()
        if has_watches is None:
            return
        cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(watches)")
        }
        statements: list[str] = []
        if "schedule_id" not in cols:
            statements.append(
                "ALTER TABLE watches ADD COLUMN schedule_id TEXT"
            )
        if "target_source" not in cols:
            statements.append(
                "ALTER TABLE watches ADD COLUMN target_source "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "last_run_at" not in cols:
            statements.append(
                "ALTER TABLE watches ADD COLUMN last_run_at TEXT"
            )
        statements.append(
            "CREATE UNIQUE INDEX IF NOT EXISTS watches_schedule_idx "
            "ON watches(schedule_id) WHERE schedule_id IS NOT NULL"
        )
        statements.extend(
            [
                "DROP INDEX IF EXISTS watch_events_watch_idx",
                "DROP INDEX IF EXISTS watches_lease_idx",
                "CREATE INDEX IF NOT EXISTS watch_events_watch_idx "
                "ON watch_events(watch_id)",
                "CREATE INDEX IF NOT EXISTS watches_lease_idx "
                "ON watches(lease_task_id) WHERE lease_task_id IS NOT NULL",
            ]
        )
        has_sched = self._conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='schedules'"
        ).fetchone()
        if has_sched is not None:
            statements.append(
                "INSERT INTO watches("
                "watch_id, schedule_id, owner_thread_key, name, goal, "
                "step_prompt, wake_spec_json, match_expr, until_expr, "
                "autonomy, state, next_check_at, target_source, "
                "last_run_at, created_at, updated_at"
                ") SELECT "
                "'watch_' || s.schedule_id, s.schedule_id, "
                "'cron:' || s.schedule_id, substr(s.prompt, 1, 40), "
                "s.prompt, s.prompt, "
                "json_object('kind', s.kind, 'expr', s.expr, 'schedule', 1), "
                "'true', "
                "CASE WHEN s.kind = 'once' THEN 'once' ELSE 'false' END, "
                "'full', "
                "CASE WHEN s.enabled = 1 THEN 'sleeping' ELSE 'paused' END, "
                "s.next_run_at, s.target_source, s.last_run_at, "
                "s.created_at, s.created_at "
                "FROM schedules s WHERE NOT EXISTS ("
                "SELECT 1 FROM watches w WHERE w.schedule_id = s.schedule_id"
                ")"
            )
        if statements:
            self._run_migration_statements(statements)

    def _migrate_v12_locked(self) -> None:
        self._run_migration_statements(
            [
                "DROP INDEX IF EXISTS tasks_running_specialist_idx",
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "tasks_running_specialist_idx "
                "ON tasks(specialist) WHERE status = 'running' "
                "AND kind != 'consult' "
                "AND specialist NOT IN ('main', 'wish')",
            ]
        )

    def _migrate_v13_locked(self) -> None:
        self._conn.executescript(SEARCH_SCHEMA_SQL)
        self._conn.execute("DROP TABLE IF EXISTS trace_search_fts")
        self._conn.execute(
            "INSERT OR IGNORE INTO search_index_state(k, v) "
            "VALUES ('session_events_rowid', 0)"
        )

    def _migrate_v14_locked(self) -> None:
        thread_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(threads)")
        }
        if "last_read_seq" not in thread_cols:
            self._conn.execute(
                "ALTER TABLE threads ADD COLUMN "
                "last_read_seq INTEGER NOT NULL DEFAULT 0"
            )

    def _migrate_v15_locked(self) -> None:
        task_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        if task_cols:
            if "stop_reason" not in task_cols:
                self._conn.execute(
                    "ALTER TABLE tasks ADD COLUMN "
                    "stop_reason TEXT NOT NULL DEFAULT ''"
                )
            if "granted_approval_scope" not in task_cols:
                self._conn.execute(
                    "ALTER TABLE tasks ADD COLUMN "
                    "granted_approval_scope TEXT NOT NULL DEFAULT ''"
                )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS control_receipts ("
            "event_id TEXT PRIMARY KEY, "
            "action TEXT NOT NULL, "
            "thread_key TEXT NOT NULL, "
            "task_id TEXT NOT NULL DEFAULT '', "
            "result_json TEXT NOT NULL DEFAULT '{}', "
            "created_at TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS control_receipts_thread_idx "
            "ON control_receipts(thread_key, created_at DESC)"
        )

    def _migrate_v16_locked(self) -> None:
        task_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        if task_cols and "waiting_approval_json" not in task_cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN "
                "waiting_approval_json TEXT NOT NULL DEFAULT ''"
            )

    def _migrate_v17_locked(self) -> None:
        task_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        if "reply_claimed_at" not in task_cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN reply_claimed_at TEXT"
            )
        outbox_cols = {
            str(row["name"])
            for row in self._conn.execute(
                "PRAGMA table_info(delivery_outbox)"
            )
        }
        if outbox_cols and "external_id" not in outbox_cols:
            self._conn.execute(
                "ALTER TABLE delivery_outbox ADD COLUMN "
                "external_id TEXT NOT NULL DEFAULT ''"
            )
        if outbox_cols and "footer" not in outbox_cols:
            self._conn.execute(
                "ALTER TABLE delivery_outbox ADD COLUMN "
                "footer TEXT NOT NULL DEFAULT ''"
            )
        if outbox_cols and "claimed_at" not in outbox_cols:
            self._conn.execute(
                "ALTER TABLE delivery_outbox ADD COLUMN "
                "claimed_at TEXT NOT NULL DEFAULT ''"
            )
        for stmt in _OUTBOX_TABLE_SQL.strip().split(";"):
            if stmt.strip():
                self._conn.execute(stmt)
        self._dedupe_peer_reply_wakes_locked()
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS tasks_peer_reply_call_idx "
            "ON tasks (parent_task_id, origin_call_id) "
            "WHERE origin_call_id LIKE 'peer_reply_%'"
        )

    def _migrate_v18_locked(self) -> None:
        self._conn.execute("DROP INDEX IF EXISTS tasks_running_specialist_idx")

    def _migrate_v19_locked(self) -> None:
        usage_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(usage_stats)")
        }
        if usage_cols:
            for col_name, col_ddl in _V19_USAGE_COLUMNS:
                if col_name not in usage_cols:
                    self._conn.execute(
                        "ALTER TABLE usage_stats ADD COLUMN "
                        f"{col_name} {col_ddl}"
                    )
            self._conn.execute(
                "UPDATE usage_stats SET day_local = COALESCE("
                "date(substr(created_at, 1, 19) || 'Z', '+8 hours'), day_utc"
                ") WHERE day_local = ''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS usage_stats_local_cover_idx "
                "ON usage_stats("
                "day_local, model_id, specialist, purpose, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS usage_stats_task_idx "
                "ON usage_stats(task_id) WHERE task_id != ''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS usage_stats_thread_idx "
                "ON usage_stats(thread_key, created_at) WHERE thread_key != ''"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS usage_stats_created_idx "
                "ON usage_stats(created_at)"
            )
        self._conn.executescript(_V19_OBSERVABILITY_TABLES_SQL)

    def _dedupe_peer_reply_wakes_locked(self) -> None:
        dupes = self._conn.execute(
            "SELECT parent_task_id, origin_call_id FROM tasks "
            "WHERE origin_call_id LIKE 'peer_reply_%' "
            "GROUP BY parent_task_id, origin_call_id HAVING COUNT(*) > 1"
        ).fetchall()
        for row in dupes:
            pid = row["parent_task_id"]
            cid = row["origin_call_id"]
            self._conn.execute(
                "UPDATE tasks SET origin_call_id = '' "
                "WHERE parent_task_id IS ? AND origin_call_id = ? "
                "AND rowid NOT IN ("
                "  SELECT rowid FROM tasks "
                "  WHERE parent_task_id IS ? AND origin_call_id = ? "
                "  ORDER BY CASE WHEN status IN "
                "  ('queued', 'running', 'need_decision') THEN 0 ELSE 1 END, "
                "  rowid DESC LIMIT 1"
                ")",
                (pid, cid, pid, cid),
            )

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
        if version < 11:
            self._migrate_v11_locked()
        if version < 12:
            self._migrate_v12_locked()
        if version < 13:
            self._migrate_v13_locked()
        if version < 14:
            self._migrate_v14_locked()
        if version < 15:
            self._migrate_v15_locked()
        if version < 16:
            self._migrate_v16_locked()
        if version < 17:
            self._migrate_v17_locked()
        if version < 18:
            self._migrate_v18_locked()
        if version < 19:
            self._migrate_v19_locked()

    def _init_or_migrate_locked(self) -> None:
        ver_row = self._conn.execute("PRAGMA user_version").fetchone()
        version = int(ver_row[0]) if ver_row is not None else 0
        if self._has_legacy_tasks_locked():
            self._run_legacy_migrations_locked(version)
        self._conn.executescript(SCHEMA_SQL)
        job_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(local_jobs)")
        }
        if "started_token" not in job_cols:
            self._conn.execute(
                "ALTER TABLE local_jobs ADD COLUMN "
                "started_token TEXT NOT NULL DEFAULT ''"
            )
        if "timeout_seconds" not in job_cols:
            self._conn.execute(
                "ALTER TABLE local_jobs ADD COLUMN timeout_seconds REAL"
            )
        if "thread_key" not in job_cols:
            self._conn.execute(
                "ALTER TABLE local_jobs ADD COLUMN "
                "thread_key TEXT NOT NULL DEFAULT ''"
            )
        if version < 9:
            self._migrate_v9_locked()
        if version < 10:
            self._migrate_v10_locked()
        if version < 11:
            self._migrate_v11_locked()
        if version < 12:
            self._migrate_v12_locked()
        if version < 13:
            self._migrate_v13_locked()
        if version < 14:
            self._migrate_v14_locked()
        if version < 15:
            self._migrate_v15_locked()
        if version < 16:
            self._migrate_v16_locked()
        if version < 17:
            self._migrate_v17_locked()
        if version < 18:
            self._migrate_v18_locked()
        if version < 19:
            self._migrate_v19_locked()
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

    def get_db_epoch(self) -> str:
        """Process + DB file identity; changes on daemon restart or DB swap."""
        return self._epoch

    @staticmethod
    def _pin_snapshot(
        conn: sqlite3.Connection,
        fn: Callable[[sqlite3.Connection, int], _T],
    ) -> tuple[int, _T]:
        if conn.in_transaction:
            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM output_events"
                ).fetchone()[0]
            )
            return seq, fn(conn, seq)
        conn.execute("BEGIN")
        try:
            # First read inside BEGIN pins the WAL snapshot before any
            # business query runs, so MAX(seq) can never outrun the data.
            seq = int(
                conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM output_events"
                ).fetchone()[0]
            )
            result = fn(conn, seq)
            conn.execute("COMMIT")
            return seq, result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    async def read_snapshot(
        self,
        fn: Callable[[sqlite3.Connection, int], _T],
    ) -> tuple[int, _T]:
        """Run fn(conn, activity_seq) on one pinned WAL read snapshot."""
        return await self._read_fast(
            lambda conn: self._pin_snapshot(conn, fn)
        )

    async def read_snapshot_locked(
        self,
        fn: Callable[[sqlite3.Connection, int], _T],
    ) -> tuple[int, _T]:
        """Pin a WAL snapshot off-loop without blocking the writer lock."""
        if self._is_closed_for_caller():
            raise RuntimeError("NikaLedger is closed")
        if self._snapshot_conn is not None:
            conn = self._snapshot_conn

            def _run() -> tuple[int, _T]:
                with self._snapshot_lock:
                    return self._pin_snapshot(conn, fn)

            try:
                return await asyncio.to_thread(_run)
            except sqlite3.OperationalError as exc:
                if not self._is_busy_error(exc):
                    raise
        return await self._locked(
            lambda: self._pin_snapshot(self._conn, fn)
        )

    def _insert_task_locked(
        self,
        spec: ChildTaskSpec,
        now: str,
        *,
        session_id: str | None = None,
        granted_approval_scope: str = "",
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
                granted_approval_scope,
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
        task_id: str | None,
        now: str,
        *,
        source: str | None = None,
        workspace: str | None = None,
        focus_specialist: str | None = None,
        bind_active: bool = True,
    ) -> None:
        src = source or "feishu"
        active_sql = (
            "active_task_id = excluded.active_task_id, "
            if bind_active
            else ""
        )
        self._conn.execute(
            "INSERT INTO threads("
            "thread_key, source, workspace, active_task_id, updated_at, "
            "focus_specialist"
            ") VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(thread_key) DO UPDATE SET "
            f"{active_sql}"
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
                task_id if bind_active else None,
                now,
                focus_specialist or "main",
                focus_specialist,
            ),
        )

    def _touch_thread_locked(
        self,
        thread_key: str,
        now: str,
        *,
        source: str | None = None,
        workspace: str | None = None,
        focus_specialist: str | None = None,
    ) -> None:
        """Update thread metadata without hijacking threads.active_task_id."""
        self._bind_active_thread_locked(
            thread_key,
            None,
            now,
            source=source,
            workspace=workspace,
            focus_specialist=focus_specialist,
            bind_active=False,
        )

    def _record_ingress_event_locked(
        self, envelope: IngressEnvelope, task_id: str, now: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO ingress_events("
            "event_id, source, thread_key, task_id, received_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO UPDATE SET "
            "task_id = excluded.task_id, "
            "thread_key = excluded.thread_key, "
            "source = excluded.source",
            (
                envelope.event_id,
                normalize_source(envelope.source),
                envelope.thread_key,
                task_id,
                now,
            ),
        )
        if normalize_source(envelope.source) in ("feishu", "pocket"):
            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM output_events "
                "WHERE thread_key = ?",
                (envelope.thread_key,),
            ).fetchone()
            seen_seq = int(seq_row[0] or 0) if seq_row else 0
            self._conn.execute(
                "UPDATE threads SET last_read_seq = MAX("
                "COALESCE(last_read_seq, 0), ?) WHERE thread_key = ?",
                (seen_seq, envelope.thread_key),
            )

    async def insert_local_job(self, record: Mapping[str, Any]) -> None:
        """Persist a newly spawned local background job row."""
        await self._run_write(
            lambda conn: conn.execute(
                "INSERT INTO local_jobs (job_id, pgid, status, command, cwd, "
                "created_at, log_path, started_token, timeout_seconds, "
                "thread_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["job_id"],
                    record["pgid"],
                    record["status"],
                    record["command"],
                    record["cwd"],
                    record["created_at"],
                    record["log_path"],
                    record.get("started_token", ""),
                    record.get("timeout_seconds"),
                    record.get("thread_key", ""),
                ),
            )
        )

    async def finish_local_job(
        self, job_id: str, *, status: str, exited_at: str, exit_code: int | None
    ) -> None:
        """Record terminal state for a local background job."""
        await self._run_write(
            lambda conn: conn.execute(
                "UPDATE local_jobs SET status = ?, exited_at = ?, "
                "exit_code = ? WHERE job_id = ?",
                (status, exited_at, exit_code, job_id),
            )
        )

    async def get_local_job(self, job_id: str) -> dict[str, Any] | None:
        """Fetch one local background job row by id."""

        def _read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT job_id, pgid, status, command, cwd, created_at, "
                "exited_at, exit_code, log_path, started_token, "
                "timeout_seconds, thread_key FROM local_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._read_fast(_read)

    async def list_running_local_jobs(self) -> tuple[dict[str, Any], ...]:
        """Return all rows still marked running in local_jobs."""

        def _read(conn: sqlite3.Connection) -> tuple[dict[str, Any], ...]:
            rows = conn.execute(
                "SELECT job_id, pgid, status, command, cwd, created_at, "
                "exited_at, exit_code, log_path, started_token, "
                "timeout_seconds, thread_key FROM local_jobs "
                "WHERE status = 'running' ORDER BY created_at ASC"
            ).fetchall()
            return tuple(dict(row) for row in rows)

        return await self._read_fast(_read)

    @staticmethod
    def _checkpoint_prompt_locked(
        conn: sqlite3.Connection, task_id: str
    ) -> str:
        row = conn.execute(
            "SELECT prompt, parent_task_id FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        seen: set[str] = set()
        while (
            row is not None
            and row["parent_task_id"] is not None
            and str(row["parent_task_id"]) not in seen
        ):
            seen.add(str(row["parent_task_id"]))
            parent = conn.execute(
                "SELECT prompt, parent_task_id FROM tasks WHERE task_id = ?",
                (str(row["parent_task_id"]),),
            ).fetchone()
            if parent is None:
                break
            row = parent
        if row is None:
            return ""
        first = next(
            (
                ln.strip()
                for ln in str(row["prompt"] or "").splitlines()
                if ln.strip() and not ln.strip().startswith("[")
            ),
            "",
        )
        return first[:120]

    async def archive_checkpoint(
        self,
        *,
        thread_key: str,
        task_id: str,
        entries: Sequence[JournalEntry],
        keep: int = 50,
    ) -> None:
        """Persist one task file snapshot and prune old thread anchors."""

        def _write(conn: sqlite3.Connection) -> None:
            cp_id = f"cp_{task_id}"
            prompt = self._checkpoint_prompt_locked(conn, task_id)
            conn.execute(
                "INSERT OR REPLACE INTO file_checkpoints("
                "checkpoint_id, thread_key, task_id, kind, prompt, "
                "file_count, created_at) VALUES (?, ?, ?, 'turn', ?, ?, ?)",
                (
                    cp_id,
                    thread_key,
                    task_id,
                    prompt,
                    len(entries),
                    utc_now(),
                ),
            )
            conn.execute(
                "DELETE FROM checkpoint_entries WHERE checkpoint_id = ?",
                (cp_id,),
            )
            for entry in entries:
                before_hash = put_blob(conn, entry.before)
                conn.execute(
                    "INSERT OR REPLACE INTO checkpoint_entries("
                    "checkpoint_id, path, before_hash, after_hash"
                    ") VALUES (?, ?, ?, ?)",
                    (cp_id, entry.path, before_hash, entry.after_hash),
                )
            stale = conn.execute(
                "SELECT checkpoint_id FROM file_checkpoints "
                "WHERE thread_key = ? AND kind = 'turn' AND rowid NOT IN ("
                "SELECT rowid FROM file_checkpoints "
                "WHERE thread_key = ? AND kind = 'turn' "
                "ORDER BY rowid DESC LIMIT ?)",
                (thread_key, thread_key, max(1, keep)),
            ).fetchall()
            if not stale:
                return
            ids = [str(r["checkpoint_id"]) for r in stale]
            marks = ",".join("?" for _ in ids)
            conn.execute(
                "DELETE FROM checkpoint_entries "
                f"WHERE checkpoint_id IN ({marks})",
                ids,
            )
            conn.execute(
                "DELETE FROM file_checkpoints "
                f"WHERE checkpoint_id IN ({marks})",
                ids,
            )
            self._gc_checkpoint_blobs_locked(conn)

        await self._run_write(_write)

    @staticmethod
    def _gc_checkpoint_blobs_locked(conn: sqlite3.Connection) -> None:
        """Drop blobs unreferenced by both checkpoint_entries and rewind_backups."""
        backup_shas: set[str] = set()
        sha_re = re.compile(r'"([0-9a-f]{64})"')
        for (snap,) in conn.execute("SELECT snapshot_json FROM rewind_backups"):
            backup_shas.update(sha_re.findall(str(snap)))
        sql = (
            "DELETE FROM checkpoint_blobs WHERE sha256 NOT IN ("
            "SELECT DISTINCT before_hash FROM checkpoint_entries "
            "WHERE before_hash != '')"
        )
        if backup_shas:
            marks = ",".join("?" for _ in backup_shas)
            conn.execute(
                f"{sql} AND sha256 NOT IN ({marks})", tuple(backup_shas)
            )
        else:
            conn.execute(sql)

    async def list_thread_checkpoints(
        self, thread_key: str, *, limit: int = 20
    ) -> tuple[dict[str, Any], ...]:
        """Return recent checkpoint anchors for one thread, newest first."""

        def _read(conn: sqlite3.Connection) -> tuple[dict[str, Any], ...]:
            rows = conn.execute(
                "SELECT checkpoint_id, thread_key, task_id, kind, prompt, "
                "file_count, created_at FROM file_checkpoints "
                "WHERE thread_key = ? ORDER BY rowid DESC LIMIT ?",
                (thread_key, max(1, min(limit, 100))),
            ).fetchall()
            return tuple(dict(r) for r in rows)

        return await self._read_fast(_read)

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

    @staticmethod
    def _read_tasks_sync(
        conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
    ) -> tuple[TaskRecord, ...]:
        return tuple(
            _row_to_task(r) for r in conn.execute(sql, params).fetchall()
        )

    async def _query_tasks(
        self, sql: str, params: Sequence[Any] = ()
    ) -> tuple[TaskRecord, ...]:
        return await self._locked(
            lambda: self._read_tasks_sync(self._conn, sql, params)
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
            if self._snapshot_conn is not None:
                snap_conn = self._snapshot_conn
                self._snapshot_conn = None

                def _close_snap() -> None:
                    with self._snapshot_lock:
                        snap_conn.close()

                await asyncio.to_thread(_close_snap)
            await asyncio.to_thread(self._executor.shutdown, wait=True)

    async def has_ingress_event(self, event_id: str) -> bool:
        """Return True when event_id was already claimed or routed."""
        cleaned = event_id.strip()
        if not cleaned:
            return False
        return await self._read_fast(
            lambda conn: conn.execute(
                "SELECT 1 FROM ingress_events WHERE event_id = ?",
                (cleaned,),
            ).fetchone()
            is not None
        )

    async def try_claim_ingress_event(
        self, event_id: str, *, source: str, thread_key: str
    ) -> bool:
        """Atomically reserve an inbound event before side effects."""
        cleaned = event_id.strip()
        if not cleaned:
            return True
        return await self._run_write(
            lambda conn: conn.execute(
                "INSERT INTO ingress_events("
                "event_id, source, thread_key, task_id, received_at) "
                "VALUES (?, ?, ?, '', ?) "
                "ON CONFLICT(event_id) DO NOTHING",
                (
                    cleaned,
                    normalize_source(source),
                    thread_key,
                    utc_now(),
                ),
            ).rowcount
            > 0
        )

    async def finalize_ingress_claim(
        self,
        event_id: str,
        *,
        source: str,
        thread_key: str,
        task_id: str,
    ) -> None:
        """Bind a pre-claimed side-effect event (e.g. slash) to an ID."""
        cleaned = event_id.strip()
        if not cleaned:
            return
        await self._run_write(
            lambda conn: conn.execute(
                "INSERT INTO ingress_events("
                "event_id, source, thread_key, task_id, received_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(event_id) DO UPDATE SET "
                "task_id = excluded.task_id",
                (
                    cleaned,
                    normalize_source(source),
                    thread_key,
                    task_id,
                    utc_now(),
                ),
            )
        )

    async def release_ingress_claim(self, event_id: str) -> None:
        """Drop an unused pre-claim (e.g. empty/ignored message)."""
        cleaned = event_id.strip()
        if not cleaned:
            return
        await self._run_write(
            lambda conn: conn.execute(
                "DELETE FROM ingress_events "
                "WHERE event_id = ? AND task_id = ''",
                (cleaned,),
            )
        )

    async def alias_ingress_event(
        self, alias_event_id: str, canonical_event_id: str
    ) -> None:
        """Record a transport event_id alias for an accepted message."""
        alias = alias_event_id.strip()
        canonical = canonical_event_id.strip()
        if not alias or not canonical or alias == canonical:
            return

        def _alias(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT source, thread_key, task_id FROM ingress_events "
                "WHERE event_id = ? AND task_id != ''",
                (canonical,),
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "INSERT INTO ingress_events("
                "event_id, source, thread_key, task_id, received_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(event_id) DO UPDATE SET "
                "task_id = excluded.task_id, "
                "thread_key = excluded.thread_key, "
                "source = excluded.source "
                "WHERE ingress_events.task_id = ''",
                (
                    alias,
                    str(row["source"]),
                    str(row["thread_key"]),
                    str(row["task_id"]),
                    utc_now(),
                ),
            )

        await self._run_write(_alias)

    async def consume_task_grant_on_close(self, task_id: str) -> str:
        """Atomically pop any unconsumed task grant when its turn closes."""

        def _pop(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT granted_approval_scope FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            scope = (
                str(row["granted_approval_scope"] or "")
                if row is not None
                else ""
            )
            if scope:
                conn.execute(
                    "UPDATE tasks SET granted_approval_scope = '' "
                    "WHERE task_id = ?",
                    (task_id,),
                )
            return scope

        return await self._run_write(_pop)

    async def clear_terminal_task_grants(self) -> int:
        """Clear persisted grants on tasks already settled before a crash."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET granted_approval_scope = '' "
                f"WHERE status IN ({_TERMINAL_STATUS_IN}) "
                "AND granted_approval_scope != ''"
            ).rowcount
        )

    async def reap_unfinalized_ingress_claims(self) -> int:
        """Drop pre-hydration claims left behind by a crashed process."""
        return await self._run_write(
            lambda conn: conn.execute(
                "DELETE FROM ingress_events WHERE task_id = ''"
            ).rowcount
        )

    async def get_control_receipt(
        self,
        event_id: str,
        *,
        thread_key: str = "",
        action: str = "",
    ) -> dict[str, Any] | None:
        """Return a committed control receipt scoped to thread and action."""
        cleaned = event_id.strip()
        if not cleaned:
            return None

        def _read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT thread_key, action, result_json "
                "FROM control_receipts WHERE event_id = ?",
                (cleaned,),
            ).fetchone()
            if row is None:
                return None
            if thread_key and str(row["thread_key"]) != thread_key:
                return None
            if action and str(row["action"]) != action:
                return None
            data = json.loads(str(row["result_json"] or "{}"))
            return dict(data) if isinstance(data, Mapping) else None

        return await self._read_fast(_read)

    def _put_control_receipt_locked(
        self,
        conn: sqlite3.Connection,
        event_id: str,
        *,
        action: str,
        thread_key: str,
        task_id: str,
        result: Mapping[str, Any],
        now: str,
    ) -> None:
        cleaned = event_id.strip()
        if not cleaned:
            return
        conn.execute(
            "INSERT INTO control_receipts("
            "event_id, action, thread_key, task_id, result_json, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO NOTHING",
            (
                cleaned,
                action,
                thread_key,
                task_id,
                json.dumps(dict(result), ensure_ascii=False),
                now,
            ),
        )

    async def record_control_receipt(
        self,
        event_id: str,
        *,
        action: str,
        thread_key: str,
        task_id: str = "",
        result: Mapping[str, Any],
    ) -> None:
        """Persist a non-transactional control receipt idempotently."""
        await self._run_write(
            lambda conn: self._put_control_receipt_locked(
                conn,
                event_id,
                action=action,
                thread_key=thread_key,
                task_id=task_id,
                result=result,
                now=utc_now(),
            )
        )

    async def decide_approval_task(
        self,
        *,
        thread_key: str,
        approval_task_id: str,
        latch_event_id: str,
        action: str,
        decision: str,
        source: str,
        caller_event_id: str = "",
        prompt: str = "",
        granted_scope: str = "",
        plan_json: str = "",
        switch_normal: bool = False,
    ) -> tuple[dict[str, Any], TaskRecord | None, bool]:
        """Atomically latch approval, close old task, and enqueue resume."""

        def _decide(
            conn: sqlite3.Connection,
        ) -> tuple[dict[str, Any], TaskRecord | None, bool]:
            for key in (latch_event_id, caller_event_id):
                if not key:
                    continue
                prior = conn.execute(
                    "SELECT thread_key, action, result_json "
                    "FROM control_receipts WHERE event_id = ?",
                    (key,),
                ).fetchone()
                if (
                    prior is not None
                    and str(prior["thread_key"]) == thread_key
                    and str(prior["action"]) == action
                ):
                    return (
                        dict(json.loads(str(prior["result_json"]))),
                        None,
                        True,
                    )
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (approval_task_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "need_decision"
                or str(row["stop_reason"] or "")
            ):
                return (
                    {"ok": False, "action": action, "decision": decision},
                    None,
                    False,
                )
            now = utc_now()
            audit_action = "rejected" if decision == "reject" else "granted"
            conn.execute(
                "INSERT OR IGNORE INTO task_approvals("
                "approval_id, task_id, thread_key, action, actor, "
                "scope, summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"appr_{uuid4().hex[:16]}",
                    approval_task_id,
                    thread_key,
                    audit_action,
                    source,
                    granted_scope or str(row["pending_approval_scope"] or ""),
                    str(row["summary"] or row["prompt"] or "")[:240],
                    now,
                ),
            )
            if decision == "reject":
                conn.execute(
                    "UPDATE tasks SET status = 'failed', "
                    "report_status = NULL, pending_approval_scope = '', "
                    "waiting_approval_json = '', "
                    "granted_approval_scope = '', stop_reason = ?, "
                    "updated_at = ? WHERE task_id = ? "
                    "AND status = 'need_decision'",
                    (STOP_REASON_REJECT, now, approval_task_id),
                )
                conn.execute(
                    "UPDATE threads SET active_task_id = NULL, "
                    "updated_at = ? WHERE active_task_id = ?",
                    (now, approval_task_id),
                )
                result: dict[str, Any] = {
                    "ok": True,
                    "action": action,
                    "decision": decision,
                    "task_id": approval_task_id,
                }
                created: TaskRecord | None = None
            else:
                conn.execute(
                    "UPDATE tasks SET status = 'done', "
                    "report_status = NULL, pending_approval_scope = '', "
                    "waiting_approval_json = '', updated_at = ? "
                    "WHERE task_id = ? AND status = 'need_decision'",
                    (now, approval_task_id),
                )
                target = _decode_target(
                    row["reply_target_json"]
                ) or _thread_reply_target_locked(conn, thread_key)
                if target is None:
                    kind = (
                        ReplyKind.FEISHU_CARD
                        if source.startswith("feishu")
                        else ReplyKind.WEB_ONLY
                    )
                    target = ReplyTarget(kind)
                envelope = IngressEnvelope(
                    latch_event_id,
                    source,
                    thread_key,
                    prompt,
                    target,
                )
                if switch_normal:
                    conn.execute(
                        "UPDATE threads SET execution_mode = 'normal' "
                        "WHERE thread_key = ?",
                        (thread_key,),
                    )
                    conn.execute(
                        "UPDATE tasks SET plan_taint = 0 WHERE session_id = ?",
                        (str(row["session_id"]),),
                    )
                    self._approve_watch_plan_locked(
                        conn, thread_key, plan_json
                    )
                created = self._insert_ingress_locked(
                    envelope,
                    parse_specialist(str(row["specialist"])),
                    now=now,
                    src=normalize_source(source),
                    session_id=str(row["session_id"]),
                    granted_approval_scope=granted_scope,
                )
                result = {"ok": True, "action": action}
                if decision == "revise":
                    result["decision"] = "revise"
                result["task_id"] = created.task_id
            conn.execute(
                "UPDATE delivery_outbox SET status = 'superseded', "
                "updated_at = ? WHERE task_id = ? "
                "AND kind = 'need_decision' AND status = 'pending'",
                (now, approval_task_id),
            )
            receipt_tid = (
                created.task_id if created is not None else approval_task_id
            )
            for key in (latch_event_id, caller_event_id):
                self._put_control_receipt_locked(
                    conn,
                    key,
                    action=action,
                    thread_key=thread_key,
                    task_id=receipt_tid,
                    result=result,
                    now=now,
                )
            return result, created, False

        return await self._run_write(_decide)

    async def resume_interrupted_task(
        self, thread_key: str, *, note: str = "", source: str = "web"
    ) -> TaskRecord | None:
        """Atomically close latest interrupted task and enqueue resume."""

        def _resume(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? "
                "AND status = 'interrupted' AND kind != 'consult' "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
            if row is None:
                inflight = conn.execute(
                    "SELECT t.* FROM tasks t JOIN ingress_events ie "
                    "ON ie.task_id = t.task_id WHERE t.thread_key = ? "
                    "AND ie.event_id LIKE 'resume:%' AND t.status IN ("
                    f"{_OPEN_STATUS_IN}) "
                    "ORDER BY t.created_at DESC, t.rowid DESC LIMIT 1",
                    (thread_key,),
                ).fetchone()
                return _row_to_task(inflight) if inflight is not None else None
            event_id = f"resume:{row['task_id']}"
            seen = conn.execute(
                "SELECT task_id FROM ingress_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if seen is not None and str(seen["task_id"]):
                return self._get_task_locked(str(seen["task_id"]))
            now = utc_now()
            conn.execute(
                "UPDATE tasks SET status = 'failed', "
                "waiting_approval_json = '', updated_at = ? "
                "WHERE task_id = ? AND status = 'interrupted'",
                (now, row["task_id"]),
            )
            conn.execute(
                "UPDATE threads SET active_task_id = NULL, updated_at = ? "
                "WHERE active_task_id = ?",
                (now, row["task_id"]),
            )
            prompt = f"[从中断任务 {row['task_id']} 续跑] {row['prompt']}"
            if note.strip():
                prompt += f"\n[续跑补充] {note.strip()}"
            target = (
                _decode_target(row["reply_target_json"])
                or ReplyTarget(ReplyKind.WEB_ONLY)
            )
            src = normalize_source(source)
            envelope = IngressEnvelope(
                event_id, src, thread_key, prompt, target
            )
            return self._insert_ingress_locked(
                envelope,
                parse_specialist(str(row["specialist"])),
                now=now,
                src=src,
                session_id=str(row["session_id"]),
            )

        return await self._run_write(_resume)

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
        bind_active: bool = True,
        granted_approval_scope: str = "",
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
            granted_approval_scope=granted_approval_scope,
        )
        if not created.plan_taint and str(specialist) != WISH_SPECIALIST:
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
        focus = (
            None
            if str(specialist) == WISH_SPECIALIST
            else str(specialist)
        )
        if bind_active:
            self._bind_active_thread_locked(
                envelope.thread_key,
                created.task_id,
                now,
                source=src,
                workspace=envelope.requested_workspace,
                focus_specialist=focus,
            )
        else:
            self._touch_thread_locked(
                envelope.thread_key,
                now,
                source=src,
                workspace=envelope.requested_workspace,
                focus_specialist=focus,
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
            if existing is not None and str(existing["task_id"]):
                return IngressDecision(
                    IngressAction.DUPLICATE,
                    self._get_task_locked(str(existing["task_id"])),
                )
            specialist = _resolve_card_focus(conn, envelope, now)
            if str(specialist) == WISH_SPECIALIST:
                created = self._insert_ingress_locked(
                    envelope, specialist, now=now, src=src
                )
                return IngressDecision(IngressAction.START_NEW, created)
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
        spec = str(agent_row["specialist"])
        sid = str(agent_row["session_id"])
        decision_row = self._conn.execute(
            "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
            f"AND status IN ({_ROUTE_DECISION_OR_BLOCKED_IN}) "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (envelope.thread_key, spec),
        ).fetchone()
        active_row = self._conn.execute(
            _ACTIVE_SESSION_TASK_SQL, (sid,)
        ).fetchone()
        if envelope.send_mode == "queue":
            # Read-only check: blocked rows decide START_NEW,
            # never get rewritten.
            agent_decision_or_blocked = (
                str(agent_row["status"])
                in {s.value for s in _ROUTE_DECISION_OR_BLOCKED}
            )
            if (
                decision_row is not None
                or active_row is not None
                or agent_decision_or_blocked
            ):
                created = self._insert_ingress_locked(
                    envelope,
                    parse_specialist(spec),
                    now=now,
                    src=src,
                    session_id=sid,
                    bind_active=False,
                )
                return IngressDecision(IngressAction.START_NEW, created)
        else:
            if (
                decision_row is not None
                and str(decision_row["status"]) == "need_decision"
            ):
                # Resume the awaiting decision before any later queued rows.
                agent_row = decision_row
                sid = str(agent_row["session_id"])
            elif active_row is not None:
                active = _row_to_task(active_row)
                self._record_ingress_event_locked(envelope, active.task_id, now)
                return IngressDecision(IngressAction.STEER_ACTIVE, active)
        status = str(agent_row["status"])
        if status == "need_decision":
            self._conn.execute(
                "UPDATE tasks SET status = ?, report_status = NULL, "
                "pending_approval_scope = '', granted_approval_scope = '', "
                "waiting_approval_json = '', updated_at = ? "
                "WHERE task_id = ? AND status = 'need_decision'",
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

    async def create_card_agent_task_unstopped(
        self, spec: ChildTaskSpec
    ) -> TaskRecord | None:
        """Create peer_reply wake atomically only if card was not stopped."""

        def _create(conn: sqlite3.Connection) -> TaskRecord | None:
            if spec.parent_task_id:
                child = conn.execute(
                    "SELECT stop_reason FROM tasks WHERE task_id = ?",
                    (spec.parent_task_id,),
                ).fetchone()
                if child is None or str(child["stop_reason"] or ""):
                    return None
            latest_main = conn.execute(
                "SELECT stop_reason FROM tasks WHERE thread_key = ? "
                "AND kind != 'consult' AND specialist = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (
                    spec.thread_key,
                    str(SpecialistId.MAIN.value),
                ),
            ).fetchone()
            if latest_main is not None and str(
                latest_main["stop_reason"] or ""
            ):
                return None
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

    async def create_async_reply_wake(
        self, spec: ChildTaskSpec
    ) -> TaskRecord | None:
        """Create or requeue peer_reply wake and mark child delivered."""

        def _create(conn: sqlite3.Connection) -> TaskRecord | None:
            child = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (spec.parent_task_id,),
            ).fetchone()
            if child is None or str(child["stop_reason"] or ""):
                return None
            latest_main = conn.execute(
                "SELECT stop_reason FROM tasks WHERE thread_key = ? "
                "AND kind != 'consult' AND specialist = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (spec.thread_key, str(SpecialistId.MAIN.value)),
            ).fetchone()
            if latest_main is not None and str(
                latest_main["stop_reason"] or ""
            ):
                return None
            now = utc_now()
            stale_claim = (
                datetime.now(UTC) - timedelta(seconds=60)
            ).isoformat()
            claimed = str(child["reply_claimed_at"] or "")
            if child["reply_delivered_at"] is not None or (
                claimed and claimed >= stale_claim
            ):
                return None
            found = conn.execute(
                "SELECT * FROM tasks WHERE parent_task_id = ? "
                "AND origin_call_id = ?",
                (spec.parent_task_id, spec.origin_call_id),
            ).fetchone()
            if found is not None:
                status = str(found["status"])
                if str(found["stop_reason"] or "") or status in (
                    "running",
                    "done",
                    "need_decision",
                    "blocked",
                ):
                    return None
                if status == "queued":
                    conn.execute(
                        "UPDATE tasks SET reply_delivered_at = ?, "
                        "reply_claimed_at = NULL WHERE task_id = ? "
                        "AND reply_delivered_at IS NULL",
                        (now, spec.parent_task_id),
                    )
                    return None
                if status in ("interrupted", "failed"):
                    conn.execute(
                        "UPDATE tasks SET status = 'queued', "
                        "waiting_approval_json = '', updated_at = ? "
                        "WHERE task_id = ?",
                        (now, str(found["task_id"])),
                    )
                    conn.execute(
                        "UPDATE tasks SET reply_delivered_at = ?, "
                        "reply_claimed_at = NULL WHERE task_id = ? "
                        "AND reply_delivered_at IS NULL",
                        (now, spec.parent_task_id),
                    )
                    return self._require_task_locked(str(found["task_id"]))
                return None
            sid = self._resident_session_id_locked(
                conn,
                thread_key=spec.thread_key,
                specialist=str(spec.specialist),
            )
            created = self._insert_task_locked(spec, now, session_id=sid)
            conn.execute(
                "UPDATE tasks SET reply_delivered_at = ?, "
                "reply_claimed_at = NULL WHERE task_id = ? "
                "AND reply_delivered_at IS NULL",
                (now, spec.parent_task_id),
            )
            return created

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

    async def enqueue_wish_main_followup(
        self, spec: ChildTaskSpec
    ) -> TaskRecord:
        """Idempotently queue main's wish followup and bind active_task_id.

        Never clobbers a genuinely running non-wish task; mark_task_running
        binds active_task_id when the queued followup actually starts.
        """

        def _create(conn: sqlite3.Connection) -> TaskRecord:
            if spec.parent_task_id and spec.origin_call_id:
                found = conn.execute(
                    "SELECT * FROM tasks WHERE parent_task_id = ? "
                    "AND origin_call_id = ?",
                    (spec.parent_task_id, spec.origin_call_id),
                ).fetchone()
                if found is not None:
                    return _row_to_task(found)
            now = utc_now()
            sid = self._resident_session_id_locked(
                conn,
                thread_key=spec.thread_key,
                specialist=str(spec.specialist),
            )
            created = self._insert_task_locked(spec, now, session_id=sid)
            conn.execute(
                "UPDATE threads SET active_task_id = ?, "
                "last_specialist = NULL, updated_at = ? "
                "WHERE thread_key = ? AND (active_task_id IS NULL OR "
                "NOT EXISTS ("
                "  SELECT 1 FROM tasks r "
                "  WHERE r.task_id = threads.active_task_id "
                "  AND r.status = 'running' AND r.specialist != ?"
                "))",
                (created.task_id, now, spec.thread_key, WISH_SPECIALIST),
            )
            return created

        return await self._run_write(_create)

    async def list_thread_queue(
        self, thread_key: str, specialist: str, *, limit: int = 50
    ) -> list[TaskRecord]:
        """List queued human ingress rows scoped to thread + specialist."""
        sql = (
            "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
            "AND status = 'queued' AND kind = 'ingress' "
            "ORDER BY created_at ASC, rowid ASC LIMIT ?"
        )

        def _read(conn: sqlite3.Connection) -> list[TaskRecord]:
            rows = conn.execute(
                sql, (thread_key, specialist, max(1, min(limit, 200)))
            ).fetchall()
            return [_row_to_task(r) for r in rows]

        return await self._read_fast(_read)

    async def get_running_specialist_task(
        self, thread_key: str, specialist: str
    ) -> TaskRecord | None:
        """Return the running non-consult task for thread + specialist."""

        def _read(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
                "AND kind != 'consult' AND status = 'running' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (thread_key, specialist),
            ).fetchone()
            return _row_to_task(row) if row is not None else None

        return await self._read_fast(_read)

    async def has_pending_decision(
        self, thread_key: str, specialist: str, *, exclude_task_id: str = ""
    ) -> bool:
        """Return True if an unresolved need_decision blocks this role."""
        row = await self._query_one_task(
            "SELECT * FROM tasks WHERE thread_key = ? AND specialist = ? "
            "AND status = 'need_decision' AND task_id != ? LIMIT 1",
            (thread_key, specialist, exclude_task_id),
        )
        return row is not None

    async def get_dispatch_detach_gate(
        self,
        thread_key: str,
        specialist: str,
        *,
        exclude_task_id: str = "",
    ) -> DispatchDetachGate:
        """Read same-card approval gate + detached sibling stickiness once."""
        sql = (
            "SELECT "
            "EXISTS(SELECT 1 FROM tasks nd "
            "WHERE nd.thread_key = ? AND nd.specialist = ? "
            "AND nd.status = 'need_decision' AND nd.kind != 'consult') "
            "AS nd_gate, "
            "(EXISTS(SELECT 1 FROM tasks c "
            "WHERE c.thread_key = ? AND c.specialist = ? "
            "AND c.kind = 'dispatch' AND c.kind != 'consult' "
            "AND c.async_wait = 1 "
            f"AND c.status IN ({_EXECUTABLE_STATUS_IN}) "
            "AND c.reply_delivered_at IS NULL) "
            "OR EXISTS(SELECT 1 FROM tasks c "
            "CROSS JOIN tasks r ON r.parent_task_id = c.task_id "
            "AND r.origin_call_id = 'peer_reply_' || c.task_id "
            "WHERE c.thread_key = ? AND c.specialist = ? "
            "AND c.kind = 'dispatch' AND c.kind != 'consult' "
            "AND c.async_wait = 1 "
            f"AND r.status IN ({_EXECUTABLE_STATUS_IN}) "
            "AND r.task_id != ?)) AS open_detached_sibling"
        )
        params = (
            thread_key,
            specialist,
            thread_key,
            specialist,
            thread_key,
            specialist,
            exclude_task_id,
        )

        def _read(conn: sqlite3.Connection) -> DispatchDetachGate:
            row = conn.execute(sql, params).fetchone()
            if row is None:
                return DispatchDetachGate()
            return DispatchDetachGate(
                nd_gate=bool(row["nd_gate"]),
                open_detached_sibling=bool(row["open_detached_sibling"]),
            )

        return await self._read_fast(_read)

    async def update_queued_prompt(
        self,
        task_id: str,
        *,
        thread_key: str,
        specialist: str,
        prompt: str,
    ) -> bool:
        """CAS-edit a queued ingress prompt scoped to thread + specialist."""

        def _update(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "UPDATE tasks SET prompt = ?, updated_at = ? "
                "WHERE task_id = ? AND thread_key = ? AND specialist = ? "
                "AND status = 'queued' AND kind = 'ingress'",
                (prompt, utc_now(), task_id, thread_key, specialist),
            )
            return cur.rowcount > 0

        return await self._run_write(_update)

    async def supersede_queued_ingress(
        self,
        task_id: str,
        *,
        thread_key: str,
        specialist: str,
        marker: str,
    ) -> TaskRecord | None:
        """Atomically retire a queued ingress row once (edit/delete/steer)."""

        def _update(conn: sqlite3.Connection) -> TaskRecord | None:
            before = self._get_task_locked(task_id)
            if (
                before is None
                or before.thread_key != thread_key
                or str(before.specialist) != specialist
                or before.status != TaskStatus.QUEUED
                or before.kind != TaskKind.INGRESS
            ):
                return None
            cur = conn.execute(
                "UPDATE tasks SET status = ?, summary = ?, "
                "granted_approval_scope = '', waiting_approval_json = '', "
                "updated_at = ? "
                "WHERE task_id = ? AND thread_key = ? AND specialist = ? "
                "AND status = 'queued' AND kind = 'ingress'",
                (
                    TaskStatus.FAILED.value,
                    marker,
                    utc_now(),
                    task_id,
                    thread_key,
                    specialist,
                ),
            )
            if cur.rowcount == 0:
                return None
            retired = self._get_task_locked(task_id)
            if retired is None:
                return None
            # Surface the pre-tombstone scope so the caller can revoke it.
            return replace(
                retired,
                granted_approval_scope=before.granted_approval_scope,
            )

        return await self._run_write(_update)

    async def restore_queued_ingress(
        self,
        task_id: str,
        *,
        thread_key: str,
        specialist: str,
        marker: str,
        granted_approval_scope: str = "",
    ) -> TaskRecord | None:
        """CAS-roll back a claimed queue tombstone to QUEUED on steer miss."""

        def _update(conn: sqlite3.Connection) -> TaskRecord | None:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, summary = '', "
                "granted_approval_scope = ?, waiting_approval_json = '', "
                "updated_at = ? "
                "WHERE task_id = ? AND thread_key = ? AND specialist = ? "
                "AND status = ? AND kind = 'ingress' AND summary = ?",
                (
                    TaskStatus.QUEUED.value,
                    granted_approval_scope,
                    utc_now(),
                    task_id,
                    thread_key,
                    specialist,
                    TaskStatus.FAILED.value,
                    marker,
                ),
            )
            if cur.rowcount == 0:
                return None
            return self._get_task_locked(task_id)

        return await self._run_write(_update)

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

    def _read_open_activity_sync(
        self,
        conn: sqlite3.Connection,
    ) -> tuple[dict[str, ThreadActivity], dict[str, int]]:
        rows = conn.execute(
            "SELECT t.thread_key, t.specialist, t.status, "
            "th.group_id, th.archived_at "
            "FROM tasks t JOIN threads th ON th.thread_key = t.thread_key "
            f"WHERE t.status IN ({_OPEN_STATUS_IN}) "
            "AND t.kind != 'consult' AND th.purged_at IS NULL"
        ).fetchall()
        running: dict[str, int] = {}
        queued: dict[str, int] = {}
        waiting: dict[str, int] = {}
        specs: dict[str, set[str]] = {}
        seen_threads: set[str] = set()
        group_active: dict[str, int] = {}
        for row in rows:
            tk = str(row["thread_key"])
            status = str(row["status"])
            if tk not in seen_threads:
                seen_threads.add(tk)
                gid = row["group_id"]
                if gid and row["archived_at"] is None:
                    key = str(gid)
                    group_active[key] = group_active.get(key, 0) + 1
            if status == "running":
                running[tk] = running.get(tk, 0) + 1
                specs.setdefault(tk, set()).add(str(row["specialist"]))
            elif status == "queued":
                queued[tk] = queued.get(tk, 0) + 1
            else:
                waiting[tk] = waiting.get(tk, 0) + 1
        by_thread = {
            tk: ThreadActivity(
                running=running.get(tk, 0),
                queued=queued.get(tk, 0),
                waiting=waiting.get(tk, 0),
                running_specs=tuple(sorted(specs.get(tk, ()))),
            )
            for tk in seen_threads
        }
        return by_thread, group_active

    async def get_open_activity(
        self,
    ) -> tuple[dict[str, ThreadActivity], dict[str, int]]:
        """Scan only open non-consult tasks via status index; derive card/group activity."""
        return await self._read_fast(self._read_open_activity_sync)

    _OPEN_CARD_TASKS_SQL = (
        "SELECT * FROM tasks WHERE thread_key = ? AND kind != 'consult' "
        f"AND status IN ({_OPEN_STATUS_IN}) "
        "ORDER BY created_at ASC, rowid ASC"
    )

    async def list_open_card_tasks(
        self, thread_key: str
    ) -> tuple[TaskRecord, ...]:
        """Return all unfinished non-consult tasks on a task card."""
        return await self._query_tasks(
            self._OPEN_CARD_TASKS_SQL,
            (thread_key,),
        )

    async def cancel_open_card_tasks_detailed(
        self,
        thread_key: str,
        *,
        stop_reason: str = STOP_REASON_USER,
    ) -> tuple[TaskRecord, ...]:
        """Cancel open card tasks and all open descendants recursively."""

        def _cancel() -> tuple[TaskRecord, ...]:
            now = utc_now()
            with self._write_tx() as conn:
                rows = conn.execute(
                    "WITH RECURSIVE tree(task_id, is_root) AS ("
                    "  SELECT task_id, 1 FROM tasks "
                    "  WHERE thread_key = ? AND kind != 'consult' "
                    f"  AND status IN ({_OPEN_STATUS_IN}) "
                    "  UNION "
                    "  SELECT t.task_id, 0 FROM tasks t "
                    "  JOIN tree p ON t.parent_task_id = p.task_id "
                    f"  WHERE t.status IN ({_OPEN_STATUS_IN})"
                    ") SELECT t.*, MAX(tree.is_root) AS _is_root "
                    "FROM tasks t JOIN tree ON t.task_id = tree.task_id "
                    "GROUP BY t.task_id",
                    (thread_key,),
                ).fetchall()
                if not rows:
                    return ()
                priors = tuple(_row_to_task(r) for r in rows)
                ids = [str(r["task_id"]) for r in rows]
                root_ids = [
                    str(r["task_id"]) for r in rows if int(r["_is_root"])
                ]
                ph = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE tasks SET status = 'failed', "
                    "report_status = NULL, pending_approval_scope = '', "
                    "waiting_approval_json = '', granted_approval_scope = '', "
                    f"stop_reason = ?, updated_at = ? "
                    f"WHERE task_id IN ({ph})",
                    (STOP_REASON_PARENT_CANCEL, now, *ids),
                )
                if root_ids:
                    rph = ",".join("?" for _ in root_ids)
                    conn.execute(
                        f"UPDATE tasks SET stop_reason = ? "
                        f"WHERE task_id IN ({rph})",
                        (stop_reason, *root_ids),
                    )
                conn.execute(
                    f"UPDATE threads SET active_task_id = NULL, "
                    "updated_at = ? WHERE active_task_id IN "
                    f"({ph})",
                    (now, *ids),
                )
                conn.execute(
                    "UPDATE threads SET active_task_id = NULL, "
                    "focus_specialist = 'main', updated_at = ? "
                    "WHERE thread_key = ?",
                    (now, thread_key),
                )
                return priors

        return await self._submit(_cancel)

    async def cancel_open_card_tasks(self, thread_key: str) -> bool:
        """Mark every unfinished task tree on a card FAILED and unlock."""
        cancelled = await self.cancel_open_card_tasks_detailed(thread_key)
        return bool(cancelled)

    async def get_latest_card_agent(
        self, thread_key: str, specialist: str
    ) -> TaskRecord | None:
        """Return the latest resident task for (thread_key, specialist)."""
        return await self._query_one_task(
            _LATEST_CARD_AGENT_SQL, (thread_key, specialist)
        )

    async def get_latest_non_wish_card_task(
        self, thread_key: str, *, exclude_task_id: str = ""
    ) -> TaskRecord | None:
        """Return the latest non-`wish` card task to seed `/wish` context."""

        def _read(conn: sqlite3.Connection) -> TaskRecord | None:
            t_row = conn.execute(
                "SELECT focus_specialist FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            focus = (
                str(t_row["focus_specialist"])
                if t_row is not None and t_row["focus_specialist"]
                else ""
            )
            if focus and focus != WISH_SPECIALIST:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE thread_key = ? "
                    "AND specialist = ? AND kind = 'ingress' "
                    "AND task_id != ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (thread_key, focus, exclude_task_id),
                ).fetchone()
                if row is not None:
                    return _row_to_task(row)
            row = conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? "
                "AND kind = 'ingress' AND specialist != ? AND task_id != ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (thread_key, WISH_SPECIALIST, exclude_task_id),
            ).fetchone()
            return _row_to_task(row) if row is not None else None

        return await self._read_fast(_read)

    async def list_unfollowed_done_wish_tasks(self) -> tuple[TaskRecord, ...]:
        """List recent settled `wish` tasks whose main follow-up is missing."""
        return await self._query_tasks(
            "SELECT w.* FROM tasks w "
            "JOIN threads th ON th.thread_key = w.thread_key "
            "WHERE w.specialist = ? AND w.kind = 'ingress' "
            "AND w.status = 'done' AND th.archived_at IS NULL "
            "AND datetime(w.updated_at) >= datetime('now', '-1 day') "
            "AND length(trim(substr(ltrim(w.prompt, "
            "char(9) || char(10) || char(13) || ' '), 6))) > 0 "
            "AND COALESCE(w.report_status, '') "
            "NOT IN ('handoff', 'dispatched') "
            "AND COALESCE(w.summary, '') != '' AND NOT EXISTS ("
            "  SELECT 1 FROM tasks c WHERE c.parent_task_id = w.task_id "
            "  AND c.origin_call_id = ? || w.task_id"
            ") ORDER BY w.created_at ASC, w.rowid ASC",
            (WISH_SPECIALIST, WISH_MISSION_PREFIX),
        )

    async def get_wish_chain_mode(self, task: TaskRecord) -> str | None:
        """Classify a task's `/wish` ancestry as 'read_only', 'fix', or None."""

        def _read(conn: sqlite3.Connection) -> str | None:
            event_id = (task.origin_event_id or "").strip()
            if not event_id:
                return None
            root = conn.execute(
                "SELECT t.specialist, t.prompt FROM ingress_events ie "
                "JOIN tasks t ON t.task_id = ie.task_id "
                "WHERE ie.event_id = ?",
                (event_id,),
            ).fetchone()
            if root is None:
                root = conn.execute(
                    "SELECT specialist, prompt FROM tasks WHERE task_id = ?",
                    (event_id,),
                ).fetchone()
            if (
                root is None
                or str(root["specialist"]) != WISH_SPECIALIST
                or not is_wish_prompt(str(root["prompt"]))
            ):
                return None
            mission_row = conn.execute(
                "SELECT prompt FROM tasks WHERE origin_event_id = ? "
                "AND origin_call_id LIKE ? ORDER BY rowid ASC LIMIT 1",
                (event_id, f"{WISH_MISSION_PREFIX}%"),
            ).fetchone()
            if mission_row is None:
                return "read_only"
            mission_prompt = str(mission_row["prompt"])
            if wish_requests_fix(str(root["prompt"]), mission_prompt):
                return "fix"
            return "read_only"

        return await self._read_fast(_read)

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
        """Return the next queued task on session_id when none is running."""
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ? AND kind != 'consult' "
            "AND status = 'queued' AND NOT EXISTS ("
            "  SELECT 1 FROM tasks r WHERE r.session_id = tasks.session_id "
            "  AND r.kind != 'consult' AND r.status = 'running'"
            ") AND NOT EXISTS ("
            "  SELECT 1 FROM tasks nd WHERE nd.session_id = tasks.session_id "
            "  AND nd.kind != 'consult' AND nd.status = 'need_decision'"
            ") ORDER BY CASE WHEN origin_event_id LIKE 'decide:%' "
            "THEN 0 ELSE 1 END, CASE WHEN kind = 'ingress' THEN 0 ELSE 1 END, "
            "created_at ASC, rowid ASC LIMIT 1",
            (session_id,),
        )

    async def list_specialist_queue(
        self, specialist: str, *, limit: int = 6
    ) -> tuple[TaskRecord, ...]:
        """Return running task then queued tasks (human priority, then FIFO)."""
        sql = (
            "SELECT * FROM tasks WHERE specialist = ? AND kind != 'consult' "
            f"AND status IN ({_EXECUTABLE_STATUS_IN}) "
            "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
            "CASE WHEN kind = 'ingress' THEN 0 ELSE 1 END, "
            "created_at ASC, rowid ASC LIMIT ?"
        )

        def _read(conn: sqlite3.Connection) -> tuple[TaskRecord, ...]:
            rows = conn.execute(sql, (specialist, max(1, limit))).fetchall()
            return tuple(_row_to_task(r) for r in rows)

        return await self._read_fast(_read)

    async def list_session_queue(
        self, session_id: str, *, limit: int = 6
    ) -> tuple[TaskRecord, ...]:
        """Return running then queued tasks for one specialist session."""
        sql = (
            "SELECT * FROM tasks t WHERE t.session_id = ? AND t.kind != 'consult' "
            f"AND t.status IN ({_EXECUTABLE_STATUS_IN}) "
            f"ORDER BY {_QUEUE_ORDER_SQL} LIMIT ?"
        )

        def _read(conn: sqlite3.Connection) -> tuple[TaskRecord, ...]:
            rows = conn.execute(sql, (session_id, max(1, limit))).fetchall()
            return tuple(_row_to_task(r) for r in rows)

        return await self._read_fast(_read)

    async def list_session_queue_snapshot(
        self, session_id: str, *, limit: int = 6
    ) -> tuple[QueueRowSnapshot, ...]:
        """Fetch one session's queue + parent specialist in one narrow read."""
        sql = (
            _PICKED_SESSION_CTE
            + _QUEUE_SNAPSHOT_SELECT
            + f"ORDER BY {_QUEUE_ORDER_SQL}"
        )

        def _read(conn: sqlite3.Connection) -> tuple[QueueRowSnapshot, ...]:
            rows = conn.execute(sql, (session_id, max(1, limit))).fetchall()
            return tuple(_row_to_queue_snapshot(r) for r in rows)

        return await self._read_fast(_read)

    async def list_team_queue_snapshots(
        self,
        specialists: Sequence[str],
        *,
        limit: int = 6,
        thread_key: str | None = None,
    ) -> dict[str, tuple[QueueRowSnapshot, ...]]:
        """Fetch worker queues in one windowed SQL query, optionally per card."""
        specs = list(dict.fromkeys(specialists))
        if not specs:
            return {}
        sql = self._team_queue_sql(specs, thread_key=thread_key)
        params: tuple[object, ...] = (
            (*specs, thread_key, max(1, limit))
            if thread_key is not None
            else (*specs, max(1, limit))
        )
        return await self._read_fast(
            lambda conn: self._read_team_queue_sync(conn, sql, specs, params)
        )

    def _team_queue_sql(
        self, specs: Sequence[str], *, thread_key: str | None = None
    ) -> str:
        marks = ",".join("?" for _ in specs)
        scope = "AND t.thread_key = ? " if thread_key is not None else ""
        return (
            "WITH ranked AS ("
            "SELECT t.rowid AS rid, t.specialist AS rk_spec, "
            "ROW_NUMBER() OVER (PARTITION BY t.specialist ORDER BY "
            f"{_QUEUE_ORDER_SQL}) AS rn "
            "FROM tasks t "
            f"WHERE t.specialist IN ({marks}) AND t.kind != 'consult' "
            f"{scope}"
            f"AND t.status IN ({_EXECUTABLE_STATUS_IN})"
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

    @staticmethod
    def _read_team_queue_sync(
        conn: sqlite3.Connection,
        sql: str,
        specs: Sequence[str],
        params: Sequence[object],
    ) -> dict[str, tuple[QueueRowSnapshot, ...]]:
        out: dict[str, list[QueueRowSnapshot]] = {s: [] for s in specs}
        rows = conn.execute(sql, tuple(params)).fetchall()
        for row in rows:
            out[str(row["rk_spec"])].append(_row_to_queue_snapshot(row))
        return {k: tuple(v) for k, v in out.items()}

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
                    _PICKED_SESSION_CTE
                    + _QUEUE_SNAPSHOT_SELECT
                    + f"ORDER BY {_QUEUE_ORDER_SQL}"
                )
                qrows = conn.execute(
                    qsql, (task.session_id, max(1, queue_limit))
                ).fetchall()
                queue = tuple(_row_to_queue_snapshot(r) for r in qrows)
            return EnvelopeSnapshot(
                parent=parent, previous=previous, queue=queue
            )

        return await self._read_fast(_read)

    async def cancel_dispatch_tree(
        self,
        task_id: str,
        *,
        thread_key: str,
        stop_reason: str = STOP_REASON_PARENT_CANCEL,
    ) -> tuple[TaskRecord | None, tuple[TaskRecord, ...]]:
        """Cancel a dispatch/consult task and all open descendants."""

        def _cancel(
            conn: sqlite3.Connection,
        ) -> tuple[TaskRecord | None, tuple[TaskRecord, ...]]:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND thread_key = ? "
                "AND kind IN ('dispatch', 'consult') AND status IN ("
                f"{_OPEN_STATUS_IN})",
                (task_id, thread_key),
            ).fetchone()
            if row is None:
                return None, ()
            prior = _row_to_task(row)
            rows = conn.execute(
                "WITH RECURSIVE tree(task_id, is_root) AS ("
                "  SELECT task_id, 1 FROM tasks WHERE task_id = ? "
                "  UNION "
                "  SELECT t.task_id, 0 FROM tasks t "
                "  JOIN tree p ON t.parent_task_id = p.task_id "
                f"  WHERE t.status IN ({_OPEN_STATUS_IN})"
                ") SELECT t.*, tree.is_root AS _is_root "
                "FROM tasks t JOIN tree ON t.task_id = tree.task_id",
                (task_id,),
            ).fetchall()
            now = utc_now()
            ids = [str(r["task_id"]) for r in rows]
            root_ids = [
                str(r["task_id"]) for r in rows if int(r["_is_root"])
            ]
            ph = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE tasks SET status = 'failed', "
                "report_status = NULL, pending_approval_scope = '', "
                "waiting_approval_json = '', granted_approval_scope = '', "
                f"stop_reason = ?, updated_at = ? WHERE task_id IN ({ph})",
                (STOP_REASON_PARENT_CANCEL, now, *ids),
            )
            rph = ",".join("?" for _ in root_ids)
            conn.execute(
                f"UPDATE tasks SET stop_reason = ? WHERE task_id IN ({rph})",
                (stop_reason, *root_ids),
            )
            conn.execute(
                "UPDATE threads SET active_task_id = NULL, updated_at = ? "
                f"WHERE active_task_id IN ({ph})",
                (now, *ids),
            )
            return prior, tuple(_row_to_task(r) for r in rows)

        return await self._run_write(_cancel)

    async def cancel_dispatch_task(
        self, task_id: str, *, thread_key: str
    ) -> TaskRecord | None:
        """Atomically cancel a queued or running dispatch task tree."""
        prior, _ = await self.cancel_dispatch_tree(
            task_id, thread_key=thread_key
        )
        return prior

    async def cancel_queued_task(
        self, task_id: str, *, thread_key: str
    ) -> bool:
        """Atomically cancel a still-queued task on thread_key."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET status = ?, waiting_approval_json = '', "
                "updated_at = ? "
                "WHERE task_id = ? AND thread_key = ? AND status = 'queued'",
                (TaskStatus.FAILED.value, utc_now(), task_id, thread_key),
            ).rowcount
            > 0
        )

    def _read_card_agents_sync(
        self, conn: sqlite3.Connection, thread_key: str
    ) -> list[TaskRecord]:
        rows = conn.execute(
            "SELECT t.* FROM tasks t JOIN ("
            "  SELECT specialist, MAX(rowid) AS max_rowid FROM tasks "
            "  WHERE thread_key = ? AND kind != 'consult' "
            "  GROUP BY specialist"
            ") latest ON t.rowid = latest.max_rowid "
            "ORDER BY t.created_at ASC, t.rowid ASC",
            (thread_key,),
        ).fetchall()
        return [_row_to_task(r) for r in rows]

    async def get_card_agents(self, thread_key: str) -> list[TaskRecord]:
        """List the latest resident task per specialist on one card/thread."""
        return await self._locked(
            lambda: self._read_card_agents_sync(self._conn, thread_key)
        )

    async def _run_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        def _call() -> _T:
            with self._write_tx() as conn:
                return fn(conn)

        return await self._submit(_call)

    async def mark_task_running_with_grant(
        self, task_id: str
    ) -> tuple[bool, str]:
        """Transition QUEUED->RUNNING and consume granted_approval_scope."""

        def _update(conn: sqlite3.Connection) -> tuple[bool, str]:
            now = utc_now()
            try:
                cur = conn.execute(
                    "UPDATE tasks SET status = ?, "
                    "waiting_approval_json = '', updated_at = ? "
                    "WHERE task_id = ? AND status = 'queued' "
                    "AND stop_reason = ''",
                    (TaskStatus.RUNNING.value, now, task_id),
                )
            except sqlite3.IntegrityError:
                return False, ""
            if cur.rowcount <= 0:
                return False, ""
            grant_row = conn.execute(
                "SELECT granted_approval_scope FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            granted = (
                str(grant_row["granted_approval_scope"] or "")
                if grant_row is not None
                else ""
            )
            if granted:
                tk_row = conn.execute(
                    "SELECT thread_key, substr(prompt, 1, 240) AS title "
                    "FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                conn.execute(
                    "INSERT OR IGNORE INTO task_approvals("
                    "approval_id, task_id, thread_key, action, actor, "
                    "scope, summary, created_at) "
                    "VALUES (?, ?, ?, 'granted', '', ?, ?, ?)",
                    (
                        f"appr_{uuid4().hex[:16]}",
                        task_id,
                        str(tk_row["thread_key"]) if tk_row else "",
                        granted,
                        str(tk_row["title"] or "") if tk_row else "",
                        now,
                    ),
                )
            conn.execute(
                "UPDATE threads SET active_task_id = ?, updated_at = ? "
                "WHERE thread_key = ("
                "  SELECT thread_key FROM tasks WHERE task_id = ?"
                ") AND (active_task_id IS NULL OR NOT EXISTS ("
                "  SELECT 1 FROM tasks r "
                "  WHERE r.task_id = threads.active_task_id "
                "  AND r.status = 'running'))",
                (task_id, now, task_id),
            )
            return True, granted

        return await self._run_write(_update)

    async def mark_task_running(self, task_id: str) -> bool:
        """Atomically transition QUEUED to RUNNING; False if occupied."""
        started, _ = await self.mark_task_running_with_grant(task_id)
        return started

    async def set_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        approval_scope: str | None = None,
        stop_reason: str | None = None,
        waiting_approval_json: str = "",
    ) -> bool:
        """Transition task status; stopped/settled tasks reject revival."""

        def _update(conn: sqlite3.Connection) -> bool:
            now = utc_now()
            task = self._require_task_locked(task_id)
            if task.stop_reason:
                return False
            if task.status in TASK_TERMINAL_STATUSES:
                retry_consult = (
                    task.status == TaskStatus.FAILED
                    and status == TaskStatus.QUEUED
                )
                close_interrupted = (
                    task.status == TaskStatus.INTERRUPTED
                    and status == TaskStatus.FAILED
                )
                if not (retry_consult or close_interrupted):
                    return False
            if (
                status == TaskStatus.RUNNING
                and task.status != TaskStatus.QUEUED
            ):
                return False
            snapshot = ""
            scope = ""
            if status == TaskStatus.NEED_DECISION:
                scope = (
                    _validated_approval_scope(approval_scope)
                    if approval_scope is not None
                    else task.pending_approval_scope
                )
                snapshot = waiting_approval_json
                if not snapshot and scope == task.pending_approval_scope:
                    snapshot = task.waiting_approval_json
                if not snapshot:
                    snapshot = fallback_waiting_approval_snapshot(
                        plan_json=task.plan_json,
                        summary=task.summary or "",
                        scope=scope,
                        requested_at=now,
                    )
            reason = (
                stop_reason if stop_reason is not None else task.stop_reason
            )
            cur = conn.execute(
                "UPDATE tasks SET status = ?, "
                "pending_approval_scope = ?, stop_reason = ?, "
                "waiting_approval_json = ?, "
                "report_status = CASE WHEN ? != 'need_decision' "
                "AND report_status = 'need_decision' "
                "THEN NULL ELSE report_status END, "
                "updated_at = ? WHERE task_id = ? AND stop_reason = ''",
                (
                    status.value,
                    scope,
                    reason,
                    snapshot,
                    status.value,
                    now,
                    task_id,
                ),
            )
            if cur.rowcount == 0:
                return False
            if status == TaskStatus.NEED_DECISION:
                conn.execute(
                    "INSERT OR IGNORE INTO task_approvals("
                    "approval_id, task_id, thread_key, action, actor, "
                    "scope, summary, created_at) "
                    "VALUES (?, ?, ?, 'requested', '', ?, ?, ?)",
                    (
                        f"appr_{uuid4().hex[:16]}",
                        task_id,
                        task.thread_key,
                        scope,
                        (task.summary or task.prompt or "")[:240],
                        now,
                    ),
                )
            elif task.status == TaskStatus.NEED_DECISION and reason in (
                STOP_REASON_REJECT,
                STOP_REASON_USER,
                STOP_REASON_PARENT_CANCEL,
            ):
                action = (
                    "rejected"
                    if reason == STOP_REASON_REJECT
                    else "cancelled"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO task_approvals("
                    "approval_id, task_id, thread_key, action, actor, "
                    "scope, summary, created_at) "
                    "VALUES (?, ?, ?, ?, '', ?, ?, ?)",
                    (
                        f"appr_{uuid4().hex[:16]}",
                        task_id,
                        task.thread_key,
                        action,
                        task.pending_approval_scope,
                        (task.summary or task.prompt or "")[:240],
                        now,
                    ),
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
                if str(task.origin_call_id or "").startswith("peer_reply_"):
                    conn.execute(
                        "UPDATE tasks SET reply_delivered_at = NULL "
                        "WHERE task_id = ? AND async_wait = 1",
                        (task.parent_task_id,),
                    )
            elif status in (
                TaskStatus.DONE,
                TaskStatus.FAILED,
                TaskStatus.BLOCKED,
            ):
                conn.execute(
                    "UPDATE threads SET active_task_id = NULL, "
                    "updated_at = ? WHERE active_task_id = ?",
                    (now, task_id),
                )
            return True

        return await self._run_write(_update)

    async def record_report(
        self,
        task_id: str,
        status: ReportStatus,
        summary: str,
        *,
        approval_scope: str | None = None,
        handoff_target: str = "",
    ) -> bool:
        """Persist a specialist report_task / message_peer outcome."""

        def _update(conn: sqlite3.Connection) -> bool:
            task = self._require_task_locked(task_id)
            if task.stop_reason or task.status in TASK_TERMINAL_STATUSES:
                return False
            scope = task.pending_approval_scope
            snapshot = task.waiting_approval_json
            if status == ReportStatus.NEED_DECISION:
                scope = _validated_approval_scope(
                    approval_scope
                    if approval_scope is not None
                    else _approval_scope_from_text(summary)
                )
                if (
                    scope != task.pending_approval_scope
                    or summary != (task.summary or "")
                ):
                    # Scope/reason changed: drop stale snapshot so delivery
                    # rebuilds the brief from the live store (no IO in lock).
                    snapshot = ""
            elif task.status == TaskStatus.NEED_DECISION:
                scope = ""
                snapshot = ""
            conn.execute(
                "UPDATE tasks SET report_status = ?, summary = ?, "
                "pending_approval_scope = ?, handoff_target = ?, "
                "waiting_approval_json = ?, "
                "updated_at = ? WHERE task_id = ?",
                (
                    status.value,
                    summary,
                    scope,
                    handoff_target,
                    snapshot,
                    utc_now(),
                    task_id,
                ),
            )
            return True

        return await self._run_write(_update)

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
        waiting_approval_json: str = "",
    ) -> TaskRecord:
        """Settle a delivered task under the given thread/handoff policy."""
        return await self._submit(
            partial(
                self._settle_delivered_sync,
                task_id,
                final_message_id,
                content,
                policy or SettlePolicy(),
                waiting_approval_json=waiting_approval_json,
            )
        )

    async def cancel_task_if_open(self, task_id: str) -> bool:
        """Mark an open task and its open children FAILED and release thread."""
        return await self._submit(partial(self._cancel_open_sync, task_id))

    def _cancel_open_sync(self, task_id: str) -> bool:
        now = utc_now()
        with self._write_tx() as conn:
            updated = conn.execute(
                "WITH RECURSIVE tree(task_id) AS ("
                "  SELECT task_id FROM tasks WHERE task_id = ? "
                "  UNION "
                "  SELECT t.task_id FROM tasks t "
                "  JOIN tree p ON t.parent_task_id = p.task_id"
                ") UPDATE tasks SET status = ?, report_status = NULL, "
                "pending_approval_scope = '', waiting_approval_json = '', "
                "granted_approval_scope = '', "
                "stop_reason = CASE WHEN stop_reason != '' "
                f"THEN stop_reason ELSE '{STOP_REASON_PARENT_CANCEL}' END, "
                "updated_at = ? WHERE task_id IN ("
                "  SELECT task_id FROM tree) AND status IN ("
                f"  {_OPEN_STATUS_IN}) "
                "RETURNING task_id",
                (task_id, TaskStatus.FAILED.value, now),
            ).fetchall()
            if updated:
                ids = [str(r["task_id"]) for r in updated]
                marks = ",".join("?" for _ in ids)
                conn.execute(
                    "UPDATE threads SET active_task_id = NULL, updated_at = ? "
                    f"WHERE active_task_id IN ({marks})",
                    (now, *ids),
                )
            return bool(updated)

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
        *,
        waiting_approval_json: str = "",
    ) -> TaskRecord:
        now = utc_now()
        with self._write_tx() as conn:
            task = self._require_task_locked(task_id)
            blocked_retry = (
                task.status == TaskStatus.BLOCKED
                and not task.final_message_id
            )
            if task.stop_reason or (
                task.status not in TASK_OPEN_STATUSES and not blocked_retry
            ):
                return task
            next_status = _SETTLE_STATUS.get(
                task.report_status, TaskStatus.DONE
            )
            snapshot = ""
            if next_status == TaskStatus.NEED_DECISION:
                snapshot = (
                    waiting_approval_json or task.waiting_approval_json
                )
                if not snapshot:
                    snapshot = fallback_waiting_approval_snapshot(
                        plan_json=task.plan_json,
                        summary=content or (task.summary or ""),
                        scope=task.pending_approval_scope,
                        requested_at=now,
                    )
            updated = conn.execute(
                "UPDATE tasks SET status = ?, summary = ?, "
                "final_message_id = ?, waiting_approval_json = ?, "
                "updated_at = ? WHERE task_id = ? RETURNING *",
                (
                    next_status.value,
                    content or task.summary,
                    final_message_id,
                    snapshot,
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
            conn.execute(
                "UPDATE delivery_outbox SET status = 'acked', "
                "updated_at = ? WHERE task_id = ? AND status = 'sent'",
                (now, task_id),
            )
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
            next_status in (TaskStatus.FAILED, TaskStatus.BLOCKED)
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
        touch_updated_at: bool = True,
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
            if touch_updated_at:
                conn.execute(
                    "UPDATE threads SET last_output_seq = ?, updated_at = ? "
                    "WHERE thread_key = ?",
                    (last_seq, now, thread_key),
                )
            else:
                conn.execute(
                    "UPDATE threads SET last_output_seq = ? "
                    "WHERE thread_key = ?",
                    (last_seq, thread_key),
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

    @staticmethod
    def _read_task_started_map_sync(
        conn: sqlite3.Connection,
        thread_key: str,
        task_ids: Sequence[str] = (),
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if task_ids:
            keys = list(dict.fromkeys(k for k in task_ids if k))
            marks = ",".join("?" for _ in keys)
            if not keys:
                return out
            rows = conn.execute(
                "SELECT task_id, payload_json FROM output_events "
                f"WHERE thread_key = ? AND kind = 'task_started' "
                f"AND task_id IN ({marks}) ORDER BY seq ASC",
                (thread_key, *keys),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT task_id, payload_json FROM output_events "
                "WHERE thread_key = ? AND kind = 'task_started' "
                "ORDER BY seq ASC",
                (thread_key,),
            ).fetchall()
        for r in rows:
            tid = str(r["task_id"])
            if tid not in out:
                data = json.loads(str(r["payload_json"]))
                if isinstance(data, dict):
                    out[tid] = data
        return out

    async def get_task_started_map(
        self, thread_key: str, task_ids: Sequence[str] = ()
    ) -> dict[str, dict[str, Any]]:
        """Read persisted task_started payloads via (thread_key, task_id, seq)."""
        return await self._read_fast(
            lambda conn: self._read_task_started_map_sync(
                conn, thread_key, task_ids
            )
        )

    async def list_output_events_for_tasks(
        self,
        thread_key: str,
        task_ids: Sequence[str],
        *,
        include_thread_events: bool = True,
    ) -> list[OutputEvent]:
        """Read events for selected tasks via (thread_key, task_id, seq) index."""

        return await self._locked(
            lambda: self._read_events_for_tasks_sync(
                self._conn,
                thread_key,
                task_ids,
                include_thread_events=include_thread_events,
            )
        )

    @staticmethod
    def _read_events_for_tasks_sync(
        conn: sqlite3.Connection,
        thread_key: str,
        task_ids: Sequence[str],
        *,
        include_thread_events: bool = True,
    ) -> list[OutputEvent]:
        keys = list(dict.fromkeys(k for k in task_ids if k))
        if include_thread_events:
            keys.insert(0, "")
        rows: list[sqlite3.Row] = []
        for key in keys:
            rows.extend(
                conn.execute(
                    "SELECT * FROM output_events "
                    "WHERE thread_key = ? AND task_id = ? ORDER BY seq ASC",
                    (thread_key, key),
                ).fetchall()
            )
        rows.sort(key=lambda r: int(r["seq"]))
        return [_row_to_output(r) for r in rows]

    async def record_usage(self, event: UsageEvent) -> float:
        """Insert one usage_stats row and return cumulative daily USD total."""

        def _insert() -> float:
            now = utc_now()
            day = now[:10]
            try:
                parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
                day_local = (
                    parsed.astimezone(UTC) + timedelta(hours=8)
                ).strftime("%Y-%m-%d")
            except ValueError:
                day_local = day
            wid = event.watch_id.strip() or None
            inp = max(0, int(event.input_tokens))
            outp = max(0, int(event.output_tokens))
            cached = max(0, int(event.cached_tokens))
            raw_cost = float(event.est_cost_usd)
            cost = raw_cost if raw_cost == raw_cost else 0.0
            purpose = str(event.purpose or "inference").strip() or "inference"
            status = str(event.status or "success").strip() or "success"
            error_kind = str(event.error_kind or "")
            ttft_ms = max(0.0, float(event.ttft_ms or 0.0))
            latency_ms = max(0.0, float(event.latency_ms or 0.0))
            try:
                with self._write_tx() as conn:
                    conn.execute(
                        "INSERT INTO usage_stats("
                        "day_utc, specialist, provider_name, model_id, "
                        "input_tokens, output_tokens, cached_tokens, "
                        "est_cost_usd, created_at, watch_id, "
                        "day_local, thread_key, task_id, session_id, "
                        "purpose, status, error_kind, ttft_ms, latency_ms"
                        ") VALUES ("
                        "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                        "?, ?, ?, ?, ?, ?, ?, ?, ?"
                        ")",
                        (
                            day,
                            event.specialist,
                            event.provider_name,
                            event.model_id,
                            inp,
                            outp,
                            cached,
                            cost,
                            now,
                            wid,
                            day_local,
                            str(event.thread_key or ""),
                            str(event.task_id or ""),
                            str(event.session_id or ""),
                            purpose,
                            status,
                            error_kind,
                            ttft_ms,
                            latency_ms,
                        ),
                    )
                    if wid and (inp or outp):
                        conn.execute(
                            "UPDATE watches SET tokens_used = tokens_used + ? "
                            "WHERE watch_id = ?",
                            (inp + outp, wid),
                        )
                    total = self._daily_cost_cache.get(day)
                    if total is None:
                        row = conn.execute(
                            "SELECT COALESCE(SUM(est_cost_usd), 0.0) AS total "
                            "FROM usage_stats WHERE day_utc = ?",
                            (day,),
                        ).fetchone()
                        total = (
                            float(row["total"]) if row is not None else 0.0
                        )
                    else:
                        total += cost
                    self._daily_cost_cache[day] = total
                    if len(self._daily_cost_cache) > 8:
                        oldest = next(iter(self._daily_cost_cache))
                        if oldest != day:
                            self._daily_cost_cache.pop(oldest, None)
                    return total
            except BaseException:
                self._daily_cost_cache.pop(day, None)
                raise

        return await self._submit(_insert)

    async def daily_usage_summary(self, day_utc: str) -> dict[str, Any]:
        """Return token & estimated cost totals for one UTC day."""

        def _fetch(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN status != 'error' "
                "THEN 1 ELSE 0 END), 0) AS calls, "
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

        return await self._read_fast(_fetch)

    async def record_dreaming_run(
        self,
        *,
        run_id: str,
        started_at: str | None = None,
        model_id: str = "",
        specialist: str = "dreaming",
        status: str = "running",
    ) -> str:
        now = started_at or utc_now()

        def _tx(conn: sqlite3.Connection) -> str:
            conn.execute(
                "INSERT OR REPLACE INTO dreaming_runs("
                "run_id, started_at, model_id, specialist, status"
                ") VALUES (?, ?, ?, ?, ?)",
                (run_id, now, model_id, specialist, status),
            )
            return run_id

        return await self._run_write(_tx)

    async def finish_dreaming_run(
        self,
        run_id: str,
        *,
        status: str = "done",
        finished_at: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        est_cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        threads_scanned: int = 0,
        added_count: int = 0,
        updated_count: int = 0,
        superseded_count: int = 0,
        archived_count: int = 0,
        gate0_skipped: int = 0,
        rejected_reasons: Sequence[str] = (),
        conflict_count: int = 0,
        error: str = "",
    ) -> None:
        now = finished_at or utc_now()
        reasons_json = json.dumps(
            [redact_secrets(str(r))[:240] for r in rejected_reasons[:100]],
            ensure_ascii=False,
        )
        clean_err = redact_secrets(str(error))[:1000]

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE dreaming_runs SET finished_at = ?, status = ?, "
                "input_tokens = ?, output_tokens = ?, cached_tokens = ?, "
                "est_cost_usd = ?, latency_ms = ?, threads_scanned = ?, "
                "added_count = ?, updated_count = ?, superseded_count = ?, "
                "archived_count = ?, gate0_skipped = ?, rejected_json = ?, "
                "conflict_count = ?, error = ? WHERE run_id = ?",
                (
                    now,
                    status,
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    max(0, int(cached_tokens)),
                    float(est_cost_usd),
                    max(0.0, float(latency_ms)),
                    max(0, int(threads_scanned)),
                    max(0, int(added_count)),
                    max(0, int(updated_count)),
                    max(0, int(superseded_count)),
                    max(0, int(archived_count)),
                    max(0, int(gate0_skipped)),
                    reasons_json,
                    max(0, int(conflict_count)),
                    clean_err,
                    run_id,
                ),
            )

        await self._run_write(_tx)

    async def list_dreaming_runs(
        self, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        cap = min(200, max(1, int(limit)))

        def _fetch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT * FROM dreaming_runs ORDER BY started_at DESC, "
                "rowid DESC LIMIT ?",
                (cap,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                try:
                    item["rejected_reasons"] = json.loads(
                        str(item.pop("rejected_json", "[]"))
                    )
                except ValueError:
                    item["rejected_reasons"] = []
                out.append(item)
            return out

        return await self._read_fast(_fetch)

    async def record_task_approval(
        self,
        *,
        approval_id: str,
        task_id: str,
        thread_key: str,
        action: str,
        actor: str = "",
        scope: str = "",
        summary: str = "",
        created_at: str | None = None,
    ) -> None:
        if action not in ("requested", "granted", "rejected", "cancelled"):
            raise ValueError(f"invalid approval action: {action}")
        now = created_at or utc_now()
        clean_summary = redact_secrets(str(summary))[:2000]

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO task_approvals("
                "approval_id, task_id, thread_key, action, actor, scope, "
                "summary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    approval_id,
                    task_id,
                    thread_key,
                    action,
                    actor,
                    scope,
                    clean_summary,
                    now,
                ),
            )

        await self._run_write(_tx)

    async def list_task_approvals(
        self,
        *,
        task_id: str = "",
        thread_key: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        cap = min(200, max(1, int(limit)))

        def _fetch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM task_approvals WHERE task_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (task_id, cap),
                ).fetchall()
            elif thread_key:
                rows = conn.execute(
                    "SELECT * FROM task_approvals WHERE thread_key = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (thread_key, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM task_approvals "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (cap,),
                ).fetchall()
            return [dict(r) for r in rows]

        return await self._read_fast(_fetch)

    async def upsert_attachment_meta(
        self,
        *,
        attachment_id: str,
        session_id: str = "",
        thread_key: str = "",
        kind: str = "",
        filename: str = "",
        mime_type: str = "",
        size_bytes: int = 0,
        created_at: str | None = None,
    ) -> None:
        now = created_at or utc_now()
        clean_name = redact_secrets(str(filename))[:512]

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO attachments_meta("
                "attachment_id, session_id, thread_key, kind, filename, "
                "mime_type, size_bytes, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attachment_id,
                    session_id,
                    thread_key,
                    kind,
                    clean_name,
                    mime_type,
                    max(0, int(size_bytes)),
                    now,
                ),
            )

        await self._run_write(_tx)

    async def list_attachments_meta(
        self,
        *,
        session_id: str = "",
        thread_key: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        cap = min(500, max(1, int(limit)))

        def _fetch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM attachments_meta WHERE session_id = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (session_id, cap),
                ).fetchall()
            elif thread_key:
                rows = conn.execute(
                    "SELECT * FROM attachments_meta WHERE thread_key = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (thread_key, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM attachments_meta "
                    "ORDER BY created_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
            return [dict(r) for r in rows]

        return await self._read_fast(_fetch)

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
        excluded = tuple(QUEUE_TOMBSTONE_MARKERS)
        row = await self._locked(
            lambda: self._conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? AND status = 'failed' "
                "AND stop_reason = '' AND kind != 'consult' "
                "AND COALESCE(summary, '') NOT IN (?, ?) "
                "ORDER BY updated_at DESC LIMIT 1",
                (thread_key, *excluded),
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
        self,
        task_id: str,
        plan_json: str,
        *,
        waiting_approval_json: str = "",
    ) -> bool:
        """Move a task to need_decision with a structured plan payload."""

        def _mark(conn: sqlite3.Connection) -> bool:
            now = utc_now()
            snapshot = waiting_approval_json
            if not snapshot:
                brief = plan_brief_from_json(
                    plan_json, scope="plan_approval"
                )
                snapshot = (
                    encode_waiting_approval(brief, requested_at=now)
                    if brief is not None
                    else fallback_waiting_approval_snapshot(
                        summary="[NEED_DECISION] 等待计划审批",
                        scope="plan_approval",
                        requested_at=now,
                    )
                )
            cur = conn.execute(
                "UPDATE tasks SET status = 'need_decision', "
                "report_status = 'need_decision', "
                "pending_approval_scope = 'plan_approval', plan_json = ?, "
                "waiting_approval_json = ?, updated_at = ? "
                "WHERE task_id = ? "
                f"AND status IN ({_EXECUTABLE_STATUS_IN}) "
                "AND stop_reason = ''",
                (plan_json, snapshot, now, task_id),
            )
            return cur.rowcount > 0

        return await self._run_write(_mark)

    async def set_thread_workspace(
        self, thread_key: str, workspace: str
    ) -> None:
        """Persist (or clear with ``""``) the workspace label for one thread."""
        cleaned = workspace.strip()
        prefix = thread_key.split(":", 1)[0].strip()
        source = (
            normalize_source(prefix)
            if prefix and prefix != thread_key
            else "feishu"
        )

        def _upd(conn: sqlite3.Connection) -> None:
            now = utc_now()
            conn.execute(
                "INSERT INTO threads(thread_key, source, workspace, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(thread_key) DO UPDATE SET "
                "workspace = excluded.workspace, updated_at = excluded.updated_at",
                (thread_key, source, cleaned or None, now),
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
                    "DELETE FROM delivery_outbox WHERE thread_key = ?",
                    (thread_key,),
                )
                conn.execute(
                    "DELETE FROM search_docs WHERE thread_key = ?",
                    (thread_key,),
                )
                for sid in session_ids:
                    conn.execute(
                        "DELETE FROM search_docs WHERE session_id = ?",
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

    def _read_sidebar_sync(
        self,
        conn: sqlite3.Connection,
        *,
        source: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
        ungrouped_after: str | None = None,
    ) -> tuple[tuple[ThreadRecord, ...], tuple[ThreadGroupRecord, ...]]:
        bounded = max(1, min(int(limit), 200))
        clauses, base_params = _thread_filter_clauses(
            source, include_archived, None
        )
        where_sql = " AND ".join(clauses)
        term = (query or "").strip()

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
        elif ungrouped_after:
            if "|" in ungrouped_after:
                after_ts, _, after_key = ungrouped_after.partition("|")
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE {where_sql} "
                    "AND group_id IS NULL "
                    "AND (updated_at < ? "
                    "OR (updated_at = ? AND thread_key < ?)) "
                    "ORDER BY updated_at DESC, thread_key DESC LIMIT ?",
                    [*base_params, after_ts, after_ts, after_key, bounded],
                ).fetchall()
            else:
                # Legacy bare-timestamp cursor: include boundary ties in a
                # deterministic thread_key DESC order so equal-timestamp
                # sessions at the page edge are never skipped; callers
                # deduplicate by thread_key.
                rows = conn.execute(
                    f"SELECT * FROM threads WHERE {where_sql} "
                    "AND group_id IS NULL AND updated_at <= ? "
                    "ORDER BY updated_at DESC, thread_key DESC LIMIT ?",
                    [*base_params, ungrouped_after, bounded],
                ).fetchall()
        elif not groups:
            rows = conn.execute(
                f"SELECT * FROM threads WHERE {where_sql} "
                "ORDER BY updated_at DESC, thread_key DESC LIMIT ?",
                [*base_params, bounded],
            ).fetchall()
        else:
            expanded = [g.group_id for g in groups if not g.collapsed][
                :25
            ]
            branch_sql = (
                "SELECT rowid AS _rid, thread_key, updated_at, sort_order "
                f"FROM threads WHERE {where_sql} "
                "AND {gid_cond} "
                "ORDER BY sort_order DESC, updated_at DESC, "
                "thread_key DESC LIMIT ?"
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
                + ") ORDER BY updated_at DESC, thread_key DESC LIMIT ?) u "
                "ON th.rowid = u._rid "
                "ORDER BY u.updated_at DESC, u.thread_key DESC",
                params,
            ).fetchall()
        threads = tuple(_row_to_thread(r) for r in rows)
        return threads, groups

    async def list_sidebar_payload(
        self,
        *,
        source: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
        ungrouped_after: str | None = None,
    ) -> tuple[tuple[ThreadRecord, ...], tuple[ThreadGroupRecord, ...]]:
        """Load sidebar threads and group metadata under a single lock."""
        return await self._read_fast(
            lambda conn: self._read_sidebar_sync(
                conn,
                source=source,
                include_archived=include_archived,
                query=query,
                group_id=group_id,
                limit=limit,
                ungrouped_after=ungrouped_after,
            )
        )

    async def list_threads_snapshot(
        self,
        *,
        source: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        group_id: str | None = None,
        limit: int = 50,
        ungrouped_after: str | None = None,
        include_prompts: bool = True,
    ) -> tuple[
        int,
        tuple[ThreadRecord, ...],
        tuple[ThreadGroupRecord, ...],
        dict[str, ThreadActivity],
        dict[str, int],
        dict[str, str],
    ]:
        """Pin sidebar rows, open activity, and titles on one WAL snapshot."""

        def _read(
            conn: sqlite3.Connection, activity_seq: int
        ) -> tuple[
            tuple[ThreadRecord, ...],
            tuple[ThreadGroupRecord, ...],
            dict[str, ThreadActivity],
            dict[str, int],
            dict[str, str],
        ]:
            threads, groups = self._read_sidebar_sync(
                conn,
                source=source,
                include_archived=include_archived,
                query=query,
                group_id=group_id,
                limit=limit,
                ungrouped_after=ungrouped_after,
            )
            open_activity, group_active = self._read_open_activity_sync(
                conn
            )
            prompts: dict[str, str] = {}
            if include_prompts:
                keys = [t.thread_key for t in threads if not t.custom_title]
                if keys:
                    prompts = self._read_first_prompts_sync(
                        conn, keys, ",".join("?" for _ in keys)
                    )
            return threads, groups, open_activity, group_active, prompts

        activity_seq, bundle = await self.read_snapshot(_read)
        return (activity_seq, *bundle)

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
            return self._read_first_prompts_sync(
                self._conn, keys, placeholders
            )

        return await self._locked(_query)

    @staticmethod
    def _read_first_prompts_sync(
        conn: sqlite3.Connection,
        keys: list[str],
        placeholders: str,
    ) -> dict[str, str]:
        rows = conn.execute(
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

    async def mark_thread_read(self, thread_key: str, seq: int) -> int:
        """Monotonically advance last_read_seq clamped to last_output_seq."""
        target = max(0, int(seq))
        key = str(thread_key).strip()
        if not key:
            return 0

        def _mark(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "UPDATE threads SET last_read_seq = MAX("
                "COALESCE(last_read_seq, 0), "
                "MIN(?, COALESCE(last_output_seq, 0))) "
                "WHERE thread_key = ?",
                (target, key),
            )
            if cur.rowcount == 0:
                return 0
            row = conn.execute(
                "SELECT last_read_seq FROM threads WHERE thread_key = ?",
                (key,),
            ).fetchone()
            return max(0, int(row[0] or 0)) if row else 0

        return await self._run_write(_mark)

    async def mark_thread_read_current(self, thread_key: str) -> int:
        """Mark a thread read up to its latest persisted OutputEvent seq."""
        row = await self._read_fast(
            lambda conn: conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM output_events "
                "WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
        )
        return await self.mark_thread_read(
            thread_key, int(row[0] or 0) if row else 0
        )

    async def max_global_output_seq(self) -> int:
        row = await self._read_fast(
            lambda conn: conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM output_events"
            ).fetchone()
        )
        return int(row[0] or 0) if row else 0

    _ATTENTION_TASKS_SQL = (
        "SELECT t.* FROM tasks t "
        "JOIN threads th ON th.thread_key = t.thread_key "
        f"WHERE t.kind != 'consult' AND t.status IN ({_OPEN_STATUS_IN}) "
        "AND th.archived_at IS NULL "
        "ORDER BY t.created_at ASC, t.rowid ASC"
    )

    async def list_attention_tasks(self) -> tuple[TaskRecord, ...]:
        """Unfinished non-consult tasks on non-archived cards for SSE."""
        return await self._query_tasks(self._ATTENTION_TASKS_SQL)

    async def task_output_seq_ranges(
        self, thread_key: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[int, int]]:
        """Raw [first_seq, last_seq] per task before history compaction."""
        ids = [str(tid) for tid in dict.fromkeys(task_ids) if tid]
        if not ids:
            return {}
        out: dict[str, tuple[int, int]] = {}
        for start in range(0, len(ids), 200):
            chunk = ids[start : start + 200]
            def _read_chunk(
                conn: sqlite3.Connection, batch: Sequence[str] = chunk
            ) -> list[sqlite3.Row]:
                return self._read_seq_ranges_chunk_sync(
                    conn, thread_key, batch
                )

            rows = await self._read_fast(_read_chunk)
            self._collect_seq_ranges(rows, out)
        return out

    @staticmethod
    def _read_seq_ranges_chunk_sync(
        conn: sqlite3.Connection, thread_key: str, batch: Sequence[str]
    ) -> list[sqlite3.Row]:
        placeholders = ", ".join("?" for _ in batch)
        return conn.execute(
            "SELECT task_id, MIN(seq) AS first_seq, "
            "MAX(seq) AS last_seq FROM output_events "
            f"WHERE thread_key = ? AND task_id IN ({placeholders}) "
            "GROUP BY task_id",
            (thread_key, *batch),
        ).fetchall()

    @staticmethod
    def _collect_seq_ranges(
        rows: Sequence[sqlite3.Row], out: dict[str, tuple[int, int]]
    ) -> None:
        for row in rows:
            out[str(row["task_id"])] = (
                int(row["first_seq"]),
                int(row["last_seq"]),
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

    async def index_search_backlog(
        self,
        *,
        max_rows: int = 150,
        max_bytes: int = 750_000,
        tx_budget_ms: float = 80.0,
    ) -> int:
        """Index one bounded batch of session_events into search_docs/FTS."""
        return await index_search_backlog(
            self,
            max_rows=max_rows,
            max_bytes=max_bytes,
            tx_budget_ms=tx_budget_ms,
        )

    async def search_backlog_size(self) -> int:
        """Return pending session_events rowid span for lazy catch-up."""
        return await self._read_fast(search_backlog_size)

    async def search_messages(
        self,
        query: str,
        *,
        thread_key: str | None = None,
        specialist: str | None = None,
        source: str | None = None,
        kind: str | None = None,
        since: str | None = None,
        until: str | None = None,
        match_case: bool = False,
        before_doc_id: int | None = None,
        limit: int = 50,
        with_reason: bool = False,
        include_archived: bool = True,
        extra_filter: tuple[str, list[Any]] | None = None,
    ) -> Any:
        """Search redacted messages/tool traces without holding the write lock."""
        hits, truncated, reason = await self._read_fast(
            partial(
                query_search_docs,
                query=clean_query(query),
                thread_key=thread_key,
                specialist=specialist,
                source=source,
                kind=kind,
                since=since,
                until=until,
                match_case=match_case,
                before_doc_id=before_doc_id,
                limit=limit,
                include_archived=include_archived,
                extra_filter=extra_filter,
            )
        )
        if not hits:
            return (hits, truncated, reason) if with_reason else (hits, truncated)
        keys = list(dict.fromkeys(h.thread_key for h in hits))
        threads = await self.get_threads_by_keys(keys)
        visible = [
            h
            for h in hits
            if (th := threads.get(h.thread_key)) is not None
            and th.purged_at is None
        ]
        return (visible, truncated, reason) if with_reason else (visible, truncated)

    async def create_schedule(
        self,
        *,
        kind: str,
        expr: str,
        prompt: str,
        next_run_at: str,
        target_source: str = IngressSource.FEISHU_DM,
    ) -> ScheduleRecord:
        """Insert a once/cron schedule as a schedule-backed Watch row."""
        if kind not in ("once", "cron"):
            raise ValueError(f"invalid schedule kind: {kind}")
        sid = new_id("sched")
        wid = f"watch_{sid}"
        now = utc_now()
        wake_spec = {"kind": kind, "expr": expr, "schedule": 1}
        until = "once" if kind == "once" else "false"

        def _insert(conn: sqlite3.Connection) -> ScheduleRecord:
            conn.execute(
                "INSERT INTO watches("
                "watch_id, schedule_id, owner_thread_key, name, goal, "
                "step_prompt, wake_spec_json, match_expr, until_expr, "
                "autonomy, state, next_check_at, target_source, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'true', ?, 'full', "
                "'sleeping', ?, ?, ?, ?)",
                (
                    wid,
                    sid,
                    f"cron:{sid}",
                    prompt[:40],
                    prompt,
                    prompt,
                    json.dumps(wake_spec, ensure_ascii=False),
                    until,
                    next_run_at,
                    str(target_source),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (wid,)
            ).fetchone()
            assert row is not None
            return _watch_to_schedule(_row_to_watch(row))

        return await self._run_write(_insert)

    @staticmethod
    def _due_window(now_iso: str) -> tuple[str, str]:
        utc_dt = _parse_utc_iso(now_iso)
        prefix_bound = utc_dt.strftime("%Y-%m-%dT%H:%M:%S") + "~"
        return prefix_bound, utc_dt.isoformat()

    async def list_due_watches(
        self, now_iso: str
    ) -> tuple[WatchRecord, ...]:
        """Indexed range scan for sleeping watches due at or before now_iso."""
        bound, utc_iso = self._due_window(now_iso)

        def _fetch(conn: sqlite3.Connection) -> tuple[WatchRecord, ...]:
            rows = conn.execute(
                "SELECT * FROM watches "
                "WHERE state IN ('sleeping', 'waiting_event') "
                "AND next_check_at IS NOT NULL "
                "AND next_check_at <= ? "
                "AND julianday(next_check_at) <= julianday(?) "
                "ORDER BY julianday(next_check_at) ASC, rowid ASC",
                (bound, utc_iso),
            ).fetchall()
            return tuple(_row_to_watch(r) for r in rows)

        return await self._read_fast(_fetch)

    async def list_due_schedules(
        self, now_iso: str
    ) -> tuple[ScheduleRecord, ...]:
        """Return enabled schedules whose next_check_at <= now_iso."""
        due = await self.list_due_watches(now_iso)
        return tuple(
            _watch_to_schedule(w) for w in due if w.schedule_id is not None
        )

    async def list_schedules(
        self, *, include_disabled: bool = False
    ) -> tuple[ScheduleRecord, ...]:
        """List schedule-backed watches projected as ScheduleRecords."""

        def _fetch(conn: sqlite3.Connection) -> tuple[ScheduleRecord, ...]:
            sql = "SELECT * FROM watches WHERE schedule_id IS NOT NULL "
            if not include_disabled:
                sql += "AND state NOT IN ('paused', 'done', 'failed') "
            rows = conn.execute(
                sql + "ORDER BY next_check_at ASC, rowid ASC"
            ).fetchall()
            return tuple(_watch_to_schedule(_row_to_watch(r)) for r in rows)

        return await self._read_fast(_fetch)

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule-backed watch by schedule_id."""
        return await self._run_write(
            lambda conn: conn.execute(
                "DELETE FROM watches WHERE schedule_id = ?",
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
        """Advance schedule timestamps or pause/disable it atomically."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE watches SET last_run_at = ?, next_check_at = ?, "
                "state = CASE "
                "WHEN state IN ('active', 'need_decision') THEN state "
                "WHEN ? = 1 THEN 'sleeping' ELSE 'paused' END, "
                "updated_at = ? WHERE schedule_id = ?",
                (
                    last_run_at,
                    next_run_at,
                    1 if enabled else 0,
                    utc_now(),
                    schedule_id,
                ),
            ).rowcount
            > 0
        )

    async def create_watch(
        self,
        *,
        owner_thread_key: str,
        name: str,
        goal: str,
        step_prompt: str = "",
        wake_spec: Mapping[str, Any] | None = None,
        match_expr: str = "true",
        until_expr: str = "false",
        check_spec: Mapping[str, Any] | None = None,
        autonomy: str = "read_only",
        state: str = "sleeping",
        next_check_at: str | None = None,
        max_wakes: int = 0,
        token_budget: int = 0,
        target_source: str = "web",
    ) -> WatchRecord:
        """Validate and insert a durable Watch definition."""
        cleaned_name = name.strip()
        cleaned_goal = goal.strip()
        if not cleaned_name or not cleaned_goal:
            raise ValueError("watch name and goal must be non-empty")
        if autonomy not in WATCH_AUTONOMIES:
            raise ValueError(f"invalid watch autonomy: {autonomy}")
        cleaned_target = normalize_watch_target_source(
            target_source, default="web"
        )
        if state not in WATCH_STATES:
            raise ValueError(f"invalid watch state: {state}")
        if max_wakes < 0 or token_budget < 0:
            raise ValueError("watch budgets must be >= 0 (0 = unlimited)")
        match = match_expr.strip() or "true"
        until = until_expr.strip() or "false"
        validate_expr(match)
        validate_expr(until)
        wid = new_id("watch")
        now = utc_now()
        prompt = step_prompt.strip() or cleaned_goal

        def _insert(conn: sqlite3.Connection) -> WatchRecord:
            conn.execute(
                "INSERT INTO watches("
                "watch_id, owner_thread_key, name, goal, step_prompt, "
                "wake_spec_json, match_expr, until_expr, check_spec_json, "
                "autonomy, state, next_check_at, max_wakes, token_budget, "
                "target_source, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    wid,
                    owner_thread_key.strip(),
                    cleaned_name,
                    cleaned_goal,
                    prompt,
                    json.dumps(dict(wake_spec or {}), ensure_ascii=False),
                    match,
                    until,
                    json.dumps(dict(check_spec or {}), ensure_ascii=False),
                    autonomy,
                    state,
                    next_check_at,
                    max_wakes,
                    token_budget,
                    cleaned_target,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (wid,)
            ).fetchone()
            assert row is not None
            return _row_to_watch(row)

        return await self._run_write(_insert)

    async def get_watch(self, watch_id: str) -> WatchRecord | None:
        """Fetch one watch by primary key."""

        def _fetch(conn: sqlite3.Connection) -> WatchRecord | None:
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            return _row_to_watch(row) if row is not None else None

        return await self._read_fast(_fetch)

    async def get_watch_by_schedule(
        self, schedule_id: str
    ) -> WatchRecord | None:
        """Fetch the schedule-backed watch row for schedule_id."""

        def _fetch(conn: sqlite3.Connection) -> WatchRecord | None:
            row = conn.execute(
                "SELECT * FROM watches WHERE schedule_id = ?", (schedule_id,)
            ).fetchone()
            return _row_to_watch(row) if row is not None else None

        return await self._read_fast(_fetch)

    async def list_leased_watches(self) -> tuple[WatchRecord, ...]:
        """Return all watches currently holding a task lease (indexed)."""

        def _fetch(conn: sqlite3.Connection) -> tuple[WatchRecord, ...]:
            rows = conn.execute(
                "SELECT * FROM watches WHERE lease_task_id IS NOT NULL "
                "ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
            return tuple(_row_to_watch(r) for r in rows)

        return await self._read_fast(_fetch)

    async def list_event_watches(self) -> tuple[WatchRecord, ...]:
        """Return non-terminal watches subscribed to github/internal events."""

        def _fetch(conn: sqlite3.Connection) -> tuple[WatchRecord, ...]:
            rows = conn.execute(
                "SELECT * FROM watches WHERE state IN "
                "('sleeping', 'waiting_event', 'active', 'need_decision') "
                "AND (wake_spec_json LIKE '%\"github\"%' "
                "OR wake_spec_json LIKE '%\"internal\"%') "
                "ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
            return tuple(_row_to_watch(r) for r in rows)

        return await self._read_fast(_fetch)

    async def list_watches(
        self, *, states: Sequence[str] | None = None
    ) -> tuple[WatchRecord, ...]:
        """List watches ordered by creation, optionally filtered by state."""

        def _fetch(conn: sqlite3.Connection) -> tuple[WatchRecord, ...]:
            if states is not None:
                if not states:
                    return ()
                marks = ", ".join("?" for _ in states)
                rows = conn.execute(
                    f"SELECT * FROM watches WHERE state IN ({marks}) "
                    "ORDER BY created_at ASC, rowid ASC",
                    tuple(states),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM watches ORDER BY created_at ASC, rowid ASC"
                ).fetchall()
            return tuple(_row_to_watch(r) for r in rows)

        return await self._read_fast(_fetch)

    async def list_watches_enriched(self) -> list[dict[str, Any]]:
        """List watches with lease status, group, and recent runs."""

        def _fetch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT w.*, th.group_id AS group_id, "
                "tg.name AS group_name FROM watches w "
                "LEFT JOIN threads th ON th.thread_key = w.owner_thread_key "
                "LEFT JOIN thread_groups tg ON tg.group_id = th.group_id "
                "ORDER BY w.created_at ASC, w.rowid ASC"
            ).fetchall()
            if not rows:
                return []
            lease_ids = [
                str(r["lease_task_id"])
                for r in rows
                if r["lease_task_id"]
            ]
            leases: dict[str, str] = {}
            for start in range(0, len(lease_ids), 200):
                chunk = lease_ids[start : start + 200]
                marks = ", ".join("?" for _ in chunk)
                for t in conn.execute(
                    f"SELECT task_id, status FROM tasks "
                    f"WHERE task_id IN ({marks})",
                    chunk,
                ).fetchall():
                    leases[str(t["task_id"])] = str(t["status"])
            recent: dict[str, list[dict[str, Any]]] = {}
            recent_sql = (
                "SELECT task_id, thread_key, status, created_at, updated_at, "
                "prompt, summary, stop_reason "
                "FROM tasks WHERE watch_id = ? AND kind = 'ingress' "
                "ORDER BY created_at DESC, task_id DESC LIMIT 3"
            )
            for row in rows:
                wid = str(row["watch_id"])
                runs = []
                for r in conn.execute(recent_sql, (wid,)).fetchall():
                    title = auto_title_from_prompt(
                        redact_display_text(str(r["prompt"] or ""))
                    )
                    err = ""
                    if str(r["status"]) in (
                        "failed",
                        "blocked",
                        "interrupted",
                        "need_decision",
                    ):
                        err = truncate_thread_title(
                            redact_display_text(
                                str(r["summary"] or r["stop_reason"] or "")
                            ),
                            limit=120,
                        )
                    runs.append(
                        {
                            "task_id": str(r["task_id"]),
                            "thread_key": str(r["thread_key"]),
                            "status": str(r["status"]),
                            "created_at": str(r["created_at"]),
                            "updated_at": str(
                                r["updated_at"] or r["created_at"]
                            ),
                            "title": truncate_thread_title(title, limit=60),
                            "error_summary": err,
                        }
                    )
                if runs:
                    recent[wid] = runs
            out: list[dict[str, Any]] = []
            open_values = {s.value for s in TASK_OPEN_STATUSES}
            for r in rows:
                w = _row_to_watch(r)
                lease_status = (
                    leases.get(w.lease_task_id) if w.lease_task_id else None
                )
                is_open = lease_status in open_values
                budget_exhausted = bool(
                    (w.max_wakes > 0 and w.wake_count >= w.max_wakes)
                    or (w.token_budget > 0 and w.tokens_used >= w.token_budget)
                )
                runs = recent.get(w.watch_id, [])
                failure_summary = next(
                    (x["error_summary"] for x in runs if x["error_summary"]),
                    "",
                )
                out.append(
                    {
                        "watch": w,
                        "lease_open": is_open,
                        "lease_status": lease_status if is_open else None,
                        "active_task_id": (
                            w.lease_task_id if is_open else None
                        ),
                        "group_id": (
                            str(r["group_id"]) if r["group_id"] else None
                        ),
                        "group_name": (
                            str(r["group_name"]) if r["group_name"] else None
                        ),
                        "recent_runs": runs,
                        "budget_exhausted": budget_exhausted,
                        "failure_summary": failure_summary,
                    }
                )
            return out

        return await self._read_fast(_fetch)

    async def delete_watch_safe(self, key: str) -> str:
        """Atomically delete an ended/paused watch with no open tasks."""
        open_vals = sorted(s.value for s in TASK_OPEN_STATUSES)
        open_in = ", ".join(f"'{v}'" for v in open_vals)

        def _tx(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ? OR schedule_id = ? "
                "LIMIT 1",
                (key, key),
            ).fetchone()
            if row is None:
                return "not_found"
            w = _row_to_watch(row)
            if w.state not in ("done", "failed", "paused"):
                return "active"
            if w.lease_task_id:
                lease = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?",
                    (w.lease_task_id,),
                ).fetchone()
                if lease is not None and str(lease["status"]) in {
                    s.value for s in TASK_OPEN_STATUSES
                }:
                    return "lease_active"
            keys = {w.owner_thread_key, f"watch:{w.watch_id}"}
            if w.schedule_id:
                keys.add(f"cron:{w.schedule_id}")
            marks = ", ".join("?" for _ in keys)
            params: list[Any] = sorted(keys)
            busy = conn.execute(
                f"SELECT 1 FROM tasks WHERE (thread_key IN ({marks}) "
                "OR watch_id = ?) "
                f"AND status IN ({open_in}) LIMIT 1",
                (*params, w.watch_id),
            ).fetchone()
            if busy is not None:
                return "busy"
            conn.execute(
                "DELETE FROM watches WHERE watch_id = ?", (w.watch_id,)
            )
            if w.schedule_id:
                has_sched = conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='schedules'"
                ).fetchone()
                if has_sched is not None:
                    conn.execute(
                        "DELETE FROM schedules WHERE schedule_id = ?",
                        (w.schedule_id,),
                    )
            return "deleted"

        return await self._run_write(_tx)

    async def adjust_watch_budget(
        self,
        watch_id: str,
        *,
        add_wakes: int = 0,
        add_token_budget: int = 0,
        reset_tokens: bool = False,
    ) -> WatchRecord | None:
        """Raise wake/token caps or reset usage to unblock budget holds."""
        if add_wakes < 0 or add_token_budget < 0:
            raise ValueError("budget increments must be non-negative")

        def _tx(conn: sqlite3.Connection) -> WatchRecord | None:
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            if row is None:
                return None
            w = _row_to_watch(row)
            max_wakes = w.max_wakes
            token_budget = w.token_budget
            tokens_used = 0 if reset_tokens else w.tokens_used
            if add_wakes > 0:
                base = max(max_wakes, w.wake_count)
                max_wakes = base + int(add_wakes)
            if add_token_budget > 0:
                base_tok = max(token_budget, tokens_used)
                token_budget = base_tok + int(add_token_budget)
            conn.execute(
                "UPDATE watches SET max_wakes = ?, token_budget = ?, "
                "tokens_used = ?, updated_at = ? WHERE watch_id = ?",
                (max_wakes, token_budget, tokens_used, utc_now(), watch_id),
            )
            fresh = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_watch(fresh)

        return await self._run_write(_tx)

    async def update_watch_state(
        self,
        watch_id: str,
        state: str,
        *,
        next_check_at: str | None | _Unset = _UNSET,
        release_lease: bool = False,
        lease_task_id: str | None = None,
        lease_until: str | None = None,
        dirty: bool | None = None,
        last_receipt: Mapping[str, Any] | None = None,
        consecutive_failures: int | None = None,
        tokens_used: int | None = None,
    ) -> WatchRecord | None:
        """Transition watch state and update scheduling/receipt metadata."""
        if state not in WATCH_STATES:
            raise ValueError(f"invalid watch state: {state}")

        def _update(conn: sqlite3.Connection) -> WatchRecord | None:
            sets = ["state = ?", "updated_at = ?"]
            params: list[Any] = [state, utc_now()]
            if isinstance(next_check_at, _Unset):
                if state in ("paused", "done", "failed", "need_decision"):
                    sets.append("next_check_at = NULL")
            else:
                sets.append("next_check_at = ?")
                params.append(next_check_at)
            if release_lease:
                sets.extend(["lease_task_id = NULL", "lease_until = NULL"])
            elif lease_task_id is not None:
                sets.append("lease_task_id = ?")
                params.append(lease_task_id)
            if not release_lease and lease_until is not None:
                sets.append("lease_until = ?")
                params.append(lease_until)
            if dirty is not None:
                sets.append("dirty = ?")
                params.append(int(dirty))
            if last_receipt is not None:
                sets.append("last_receipt_json = ?")
                params.append(
                    json.dumps(dict(last_receipt), ensure_ascii=False)
                )
            if consecutive_failures is not None:
                sets.append("consecutive_failures = ?")
                params.append(consecutive_failures)
            if tokens_used is not None:
                sets.append("tokens_used = ?")
                params.append(tokens_used)
            params.append(watch_id)
            cur = conn.execute(
                f"UPDATE watches SET {', '.join(sets)} WHERE watch_id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            assert row is not None
            return _row_to_watch(row)

        return await self._run_write(_update)

    def _approve_watch_plan_locked(
        self, conn: sqlite3.Connection, thread_key: str, plan_json: str
    ) -> str | None:
        wid = ""
        plan_watch: Mapping[str, Any] = {}
        if thread_key.startswith("watch:"):
            wid = thread_key.split(":", 1)[1]
        if plan_json:
            try:
                parsed = json.loads(plan_json)
            except ValueError:
                parsed = {}
            if isinstance(parsed, Mapping):
                raw_w = parsed.get("watch")
                if isinstance(raw_w, Mapping):
                    plan_watch = raw_w
                    if not wid:
                        wid = str(raw_w.get("watch_id") or "").strip()
        if not wid:
            row = conn.execute(
                "SELECT watch_id FROM watches WHERE owner_thread_key = ? "
                "AND schedule_id IS NULL "
                "AND state IN ('planning', 'need_decision') "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
            if row is None:
                return None
            wid = str(row["watch_id"])
        cur = conn.execute(
            "SELECT state, wake_spec_json, schedule_id, check_spec_json "
            "FROM watches WHERE watch_id = ?",
            (wid,),
        ).fetchone()
        if cur is None or cur["schedule_id"] is not None:
            return None
        now = utc_now()
        wake_spec: dict[str, Any] = json.loads(
            str(cur["wake_spec_json"] or "{}")
        )
        interval = plan_watch.get("wake_interval_sec") or plan_watch.get(
            "interval_sec"
        )
        if interval:
            wake_spec["interval_sec"] = max(5, int(interval))
        if plan_watch.get("cron"):
            wake_spec["cron"] = str(plan_watch["cron"])
        sets = [
            "state = 'sleeping'",
            "next_check_at = ?",
            "lease_task_id = NULL",
            "lease_until = NULL",
            "wake_spec_json = ?",
            "updated_at = ?",
        ]
        params: list[Any] = [
            now,
            json.dumps(wake_spec, ensure_ascii=False),
            now,
        ]
        match = str(plan_watch.get("match") or "").strip()
        if match:
            validate_expr(match)
            sets.append("match_expr = ?")
            params.append(match)
        until = str(plan_watch.get("until") or "").strip()
        if until:
            validate_expr(until)
            sets.append("until_expr = ?")
            params.append(until)
        autonomy = str(plan_watch.get("autonomy") or "").strip()
        if autonomy in WATCH_AUTONOMIES:
            sets.append("autonomy = ?")
            params.append(autonomy)
        check_spec: dict[str, Any] = json.loads(
            str(cur["check_spec_json"] or "{}")
        )
        plan_argv = plan_watch.get("check_argv")
        if isinstance(plan_argv, list) and plan_argv:
            check_spec["argv"] = [str(a) for a in plan_argv][:64]
        if check_spec.get("argv"):
            check_spec["approved"] = True
            sets.append("check_spec_json = ?")
            params.append(json.dumps(check_spec, ensure_ascii=False))
        params.append(wid)
        conn.execute(
            f"UPDATE watches SET {', '.join(sets)} WHERE watch_id = ?",
            tuple(params),
        )
        conn.execute(
            "UPDATE threads SET execution_mode = 'normal' "
            "WHERE thread_key = ?",
            (f"watch:{wid}",),
        )
        conn.execute(
            "UPDATE tasks SET plan_taint = 0 WHERE watch_id = ?",
            (wid,),
        )
        return wid

    async def approve_watch_plan(
        self, thread_key: str, plan_json: str
    ) -> str | None:
        """Activate a planning watch when its plan card is approved."""
        return await self._run_write(
            lambda conn: self._approve_watch_plan_locked(
                conn, thread_key, plan_json
            )
        )

    async def release_watch_lease(
        self, watch_id: str, *, expected_task_id: str | None = None
    ) -> bool:
        """Clear a finished or orphaned watch lease (optional CAS on task)."""

        def _release(conn: sqlite3.Connection) -> bool:
            if expected_task_id is not None:
                cur = conn.execute(
                    "UPDATE watches SET lease_task_id = NULL, "
                    "lease_until = NULL, updated_at = ? "
                    "WHERE watch_id = ? AND lease_task_id = ?",
                    (utc_now(), watch_id, expected_task_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE watches SET lease_task_id = NULL, "
                    "lease_until = NULL, updated_at = ? WHERE watch_id = ?",
                    (utc_now(), watch_id),
                )
            return cur.rowcount > 0

        return await self._run_write(_release)

    async def merge_watch_cursor(
        self,
        watch_id: str,
        patch: Mapping[str, Any],
        standing_note: str | None = None,
        *,
        allow_poller: bool = False,
    ) -> WatchRecord | None:
        """Atomically merge cursor keys and optionally append a standing note."""

        def _merge(conn: sqlite3.Connection) -> WatchRecord | None:
            row = conn.execute(
                "SELECT cursor_json, standing_notes_json FROM watches "
                "WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
            if row is None:
                return None
            cursor: dict[str, Any] = json.loads(
                str(row["cursor_json"] or "{}")
            )
            poller_state = (
                dict(cursor["_poller"])
                if isinstance(cursor.get("_poller"), Mapping)
                else {}
            )
            if allow_poller:
                clean_patch = dict(patch)
                raw_poller = clean_patch.get("_poller")
                if isinstance(raw_poller, Mapping):
                    poller_state.update(raw_poller)
                    clean_patch["_poller"] = poller_state
                cursor.update(clean_patch)
            else:
                cursor.update(
                    {
                        k: v
                        for k, v in patch.items()
                        if not str(k).startswith("_")
                    }
                )
                if poller_state or "_poller" in cursor:
                    cursor["_poller"] = poller_state
            notes: list[str] = json.loads(
                str(row["standing_notes_json"] or "[]")
            )
            if standing_note is not None and standing_note.strip():
                note = standing_note.strip()[:500]
                notes = [*notes, note][-_WATCH_NOTE_CAP:]
            conn.execute(
                "UPDATE watches SET cursor_json = ?, standing_notes_json = ?, "
                "updated_at = ? WHERE watch_id = ?",
                (
                    json.dumps(cursor, ensure_ascii=False),
                    json.dumps(notes, ensure_ascii=False),
                    utc_now(),
                    watch_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            assert updated is not None
            return _row_to_watch(updated)

        return await self._run_write(_merge)

    async def claim_watch_work(
        self,
        watch_id: str,
        key: str,
        meta: Mapping[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically claim a work key once; returns (claimed, work_keys)."""
        cleaned = key.strip()
        if not cleaned:
            raise ValueError("work key must be non-empty")

        def _claim(conn: sqlite3.Connection) -> tuple[bool, dict[str, Any]]:
            row = conn.execute(
                "SELECT work_keys_json FROM watches WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Watch not found: {watch_id}")
            work_keys: dict[str, Any] = json.loads(
                str(row["work_keys_json"] or "{}")
            )
            if cleaned in work_keys:
                return False, work_keys
            now = utc_now()
            entry = dict(meta or {})
            entry.setdefault("claimed_at", now)
            work_keys[cleaned] = entry
            conn.execute(
                "UPDATE watches SET work_keys_json = ?, updated_at = ? "
                "WHERE watch_id = ?",
                (json.dumps(work_keys, ensure_ascii=False), now, watch_id),
            )
            return True, work_keys

        return await self._run_write(_claim)

    async def insert_watch_event(
        self,
        *,
        source: str,
        kind: str,
        payload: Mapping[str, Any],
        dedup_key: str,
        watch_id: str = "",
        event_id: str | None = None,
    ) -> bool:
        """Insert an external/internal event once (dedup_key UNIQUE)."""

        def _insert(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "INSERT OR IGNORE INTO watch_events("
                "event_id, dedup_key, source, kind, watch_id, "
                "payload_json, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id or new_id("wevt"),
                    dedup_key,
                    source,
                    kind,
                    watch_id,
                    json.dumps(dict(payload), ensure_ascii=False),
                    utc_now(),
                ),
            )
            return cur.rowcount > 0

        return await self._run_write(_insert)

    async def list_watch_events(
        self,
        watch_id: str,
        *,
        after_row_id: int = 0,
        limit: int = 10,
        newest_first: bool = True,
    ) -> tuple[WatchEventRecord, ...]:
        """Return events for one watch (optionally strictly after row_id)."""

        def _fetch(conn: sqlite3.Connection) -> tuple[WatchEventRecord, ...]:
            order = "DESC" if newest_first else "ASC"
            rows = conn.execute(
                "SELECT *, rowid AS row_id FROM watch_events "
                f"WHERE watch_id = ? AND rowid > ? ORDER BY rowid {order} LIMIT ?",
                (watch_id, after_row_id, limit),
            ).fetchall()
            return tuple(_row_to_watch_event(r) for r in rows)

        return await self._read_fast(_fetch)

    async def mark_watch_dirty(self, watch_id: str, reason: str) -> bool:
        """Coalesce a wake reason without claiming the lease (debounce)."""

        def _mark(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT watch_id, state, wake_reason_json FROM watches "
                "WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
            if row is None or str(row["state"]) in _WATCH_TERMINAL_STATES:
                return False
            self._coalesce_watch_wake_locked(conn, row, reason, utc_now())
            return True

        return await self._run_write(_mark)

    async def list_recent_output_events(
        self, *, after_seq: int = 0, limit: int = 200
    ) -> tuple[OutputEvent, ...]:
        """Read output events across all threads strictly after after_seq."""

        def _read(conn: sqlite3.Connection) -> tuple[OutputEvent, ...]:
            rows = conn.execute(
                "SELECT * FROM output_events WHERE seq > ? "
                "ORDER BY seq ASC LIMIT ?",
                (after_seq, limit),
            ).fetchall()
            return tuple(_row_to_output(r) for r in rows)

        return await self._read_fast(_read)

    async def update_watch_spec(
        self,
        watch_id: str,
        *,
        wake_spec: Mapping[str, Any] | None = None,
        match_expr: str | None = None,
        until_expr: str | None = None,
        check_spec: Mapping[str, Any] | None = None,
        autonomy: str | None = None,
        step_prompt: str | None = None,
        target_source: str | None = None,
    ) -> WatchRecord | None:
        """Update validated watch spec fields (e.g. from an approved plan)."""
        if autonomy is not None and autonomy not in WATCH_AUTONOMIES:
            raise ValueError(f"invalid watch autonomy: {autonomy}")
        cleaned_target = (
            normalize_watch_target_source(target_source, default="web")
            if target_source is not None
            else None
        )
        if match_expr is not None:
            validate_expr(match_expr)
        if until_expr is not None:
            validate_expr(until_expr)

        def _update(conn: sqlite3.Connection) -> WatchRecord | None:
            sets = ["updated_at = ?"]
            params: list[Any] = [utc_now()]
            fields: tuple[tuple[str, Any], ...] = (
                (
                    "wake_spec_json",
                    json.dumps(dict(wake_spec), ensure_ascii=False)
                    if wake_spec is not None
                    else None,
                ),
                ("match_expr", match_expr),
                ("until_expr", until_expr),
                (
                    "check_spec_json",
                    json.dumps(dict(check_spec), ensure_ascii=False)
                    if check_spec is not None
                    else None,
                ),
                ("autonomy", autonomy),
                ("step_prompt", step_prompt),
                ("target_source", cleaned_target),
            )
            for col, val in fields:
                if val is not None:
                    sets.append(f"{col} = ?")
                    params.append(val)
            params.append(watch_id)
            cur = conn.execute(
                f"UPDATE watches SET {', '.join(sets)} WHERE watch_id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            assert row is not None
            return _row_to_watch(row)

        return await self._run_write(_update)

    def _coalesce_watch_wake_locked(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        reason: str,
        now: str,
    ) -> None:
        reasons: list[str] = json.loads(str(row["wake_reason_json"] or "[]"))
        cleaned = reason.strip()[:200]
        if cleaned and (not reasons or reasons[-1] != cleaned):
            reasons = [*reasons, cleaned][-_WATCH_REASON_CAP:]
        conn.execute(
            "UPDATE watches SET dirty = 1, wake_reason_json = ?, "
            "updated_at = ? WHERE watch_id = ?",
            (
                json.dumps(reasons, ensure_ascii=False),
                now,
                str(row["watch_id"]),
            ),
        )

    async def try_wake_watch(
        self,
        watch_id: str,
        reason: str,
        ingest_prompt: str,
        *,
        lease_seconds: int = _WATCH_LEASE_SECONDS,
        reply_target: ReplyTarget | None = None,
        manual: bool = False,
    ) -> TaskRecord | None:
        """Atomically claim single-flight lease and enqueue a watch turn."""

        def _wake(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
            ).fetchone()
            if row is None:
                return None
            state = str(row["state"])
            if state in _WATCH_TERMINAL_STATES:
                return None
            now = utc_now()
            spec = json.loads(str(row["wake_spec_json"] or "{}"))
            schedule_id = (
                str(row["schedule_id"]) if row["schedule_id"] else None
            )
            max_wakes = int(row["max_wakes"] or 0)
            wake_count = int(row["wake_count"] or 0)
            token_budget = int(row["token_budget"] or 0)
            tokens_used = int(row["tokens_used"] or 0)
            budget_out = (max_wakes > 0 and wake_count >= max_wakes) or (
                token_budget > 0 and tokens_used >= token_budget
            )
            fsm = WatchSnapshot(
                state=state,
                dirty=bool(row["dirty"]),
                lease="none",
                fails=int(row["consecutive_failures"] or 0),
                schedule_kind=(
                    str(spec.get("kind") or "") if schedule_id else ""
                ),
                budget_exhausted=budget_out,
                has_woken=wake_count > 0,
            )
            if state in ("active", "need_decision"):
                step_watch(fsm, "timer_tick")
                self._coalesce_watch_wake_locked(conn, row, reason, now)
                return None
            gate = step_watch(fsm, "claim_wake")
            if gate.notice == "budget":
                conn.execute(
                    "UPDATE watches SET state = ?, next_check_at = NULL, "
                    "updated_at = ? WHERE watch_id = ?",
                    (gate.snap.state, now, watch_id),
                )
                return None
            now_dt = _parse_utc_iso(now)
            lease_task_id = row["lease_task_id"]
            lease_until = row["lease_until"]
            if (
                lease_task_id
                and lease_until
                and _parse_utc_iso(str(lease_until)) > now_dt
            ):
                leased = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?",
                    (str(lease_task_id),),
                ).fetchone()
                if (
                    leased is not None
                    and str(leased["status"]) in _WATCH_OPEN_TASK_STATUSES
                ):
                    self._coalesce_watch_wake_locked(conn, row, reason, now)
                    return None
            thread_key = (
                f"cron:{schedule_id}" if schedule_id else f"watch:{watch_id}"
            )
            open_row = conn.execute(
                "SELECT task_id, status FROM tasks WHERE thread_key = ? "
                "AND kind != 'consult' AND status IN "
                f"({_WATCH_SUSPENDED_STATUS_IN}) "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
            if open_row is not None:
                open_status = str(open_row["status"])
                if open_status in ("need_decision", "blocked"):
                    conn.execute(
                        "UPDATE watches SET state = 'need_decision', "
                        "lease_task_id = ?, next_check_at = NULL "
                        "WHERE watch_id = ?",
                        (str(open_row["task_id"]), watch_id),
                    )
                else:
                    lease_exp = (
                        now_dt + timedelta(seconds=lease_seconds)
                    ).isoformat()
                    keep_check = (
                        "next_check_at" if schedule_id else "NULL"
                    )
                    conn.execute(
                        "UPDATE watches SET state = 'active', "
                        "lease_task_id = ?, lease_until = ?, "
                        f"next_check_at = {keep_check} WHERE watch_id = ?",
                        (str(open_row["task_id"]), lease_exp, watch_id),
                    )
                self._coalesce_watch_wake_locked(conn, row, reason, now)
                return None

            planning = state == "planning"
            mode = "plan" if planning else "normal"
            conn.execute(
                "INSERT OR IGNORE INTO threads("
                "thread_key, source, custom_title, execution_mode, updated_at"
                ") VALUES (?, 'cron', ?, ?, ?)",
                (
                    thread_key,
                    truncate_thread_title(str(row["name"])),
                    mode,
                    now,
                ),
            )
            sid = self._resident_session_id_locked(
                conn, thread_key=thread_key, specialist="main"
            )
            next_wake = wake_count + 1
            if schedule_id:
                if manual:
                    event_id = f"cron:{schedule_id}:manual:{uuid4().hex[:12]}"
                elif row["next_check_at"]:
                    event_id = f"cron:{schedule_id}:{row['next_check_at']}"
                else:
                    event_id = f"cron:{schedule_id}:wake:{next_wake}"
                prompt = str(row["step_prompt"])
                target = reply_target or ReplyTarget(
                    kind=ReplyKind.CRON_NOTIFY
                )
            else:
                event_id = f"watch:{watch_id}:wake:{next_wake}"
                prompt = ingest_prompt
                target = reply_target or ReplyTarget(
                    kind=ReplyKind.WEB_ONLY
                )
            existing = conn.execute(
                "SELECT 1 FROM ingress_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                return None
            task = self._insert_task_locked(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id=event_id,
                    origin_call_id=None,
                    thread_key=thread_key,
                    kind=TaskKind.INGRESS,
                    specialist=SpecialistId.MAIN,
                    depth=0,
                    prompt=prompt,
                    reply_target=target,
                ),
                now,
                session_id=sid,
            )
            conn.execute(
                "UPDATE tasks SET watch_id = ?, plan_taint = ? "
                "WHERE task_id = ?",
                (watch_id, int(planning), task.task_id),
            )
            task = replace(task, watch_id=watch_id, plan_taint=planning)
            conn.execute(
                "INSERT INTO ingress_events("
                "event_id, source, thread_key, task_id, received_at"
                ") VALUES (?, 'cron', ?, ?, ?)",
                (event_id, thread_key, task.task_id, now),
            )
            self._bind_active_thread_locked(
                thread_key,
                task.task_id,
                now,
                source="cron",
                focus_specialist="main",
            )
            lease_exp = (
                now_dt + timedelta(seconds=lease_seconds)
            ).isoformat()
            claimed_state = gate.snap.state
            next_check: str | None = None
            if schedule_id and spec.get("kind") != "once":
                next_check = row["next_check_at"]
            conn.execute(
                "UPDATE watches SET state = ?, next_check_at = ?, "
                "lease_task_id = ?, lease_until = ?, dirty = 0, "
                "wake_reason_json = '[]', wake_count = ?, last_run_at = ?, "
                "updated_at = ? WHERE watch_id = ?",
                (
                    claimed_state,
                    next_check,
                    task.task_id,
                    lease_exp,
                    next_wake,
                    now if schedule_id else row["last_run_at"],
                    now,
                    watch_id,
                ),
            )
            return task

        return await self._run_write(_wake)

    async def rollback_watch_wake(
        self,
        watch_id: str,
        task_id: str,
        *,
        state: str,
        next_check_at: str | None,
    ) -> None:
        """Undo a claimed wake when pre-launch envelope delivery fails."""

        def _rollback(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET status = 'failed', "
                "waiting_approval_json = '', updated_at = ? "
                "WHERE task_id = ? AND status = 'queued'",
                (utc_now(), task_id),
            )
            conn.execute(
                "UPDATE threads SET active_task_id = NULL "
                "WHERE active_task_id = ?",
                (task_id,),
            )
            row = conn.execute(
                "SELECT lease_task_id FROM watches WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
            lease = (
                "running"
                if row is not None and row["lease_task_id"] == task_id
                else "none"
            )
            tr = step_watch(
                WatchSnapshot(state=state, lease=lease), "rollback_wake"
            )
            conn.execute(
                "UPDATE watches SET state = ?, next_check_at = ?, "
                "lease_task_id = NULL, lease_until = NULL, "
                "wake_count = MAX(0, wake_count - 1), updated_at = ? "
                "WHERE watch_id = ? AND lease_task_id = ?",
                (
                    tr.snap.state,
                    next_check_at,
                    utc_now(),
                    watch_id,
                    task_id,
                ),
            )

        await self._run_write(_rollback)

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
                "UPDATE tasks SET reply_delivered_at = ?, "
                "reply_claimed_at = NULL "
                "WHERE task_id = ? AND reply_delivered_at IS NULL",
                (utc_now(), task_id),
            ).rowcount
            > 0
        )

    async def claim_async_reply_delivery(self, task_id: str) -> bool:
        """Atomically claim in-flight steer without marking delivered."""
        stale_before = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET reply_claimed_at = ? "
                "WHERE task_id = ? AND reply_delivered_at IS NULL "
                "AND (reply_claimed_at IS NULL OR reply_claimed_at < ?) "
                "AND stop_reason = '' AND async_wait = 1",
                (utc_now(), task_id, stale_before),
            ).rowcount
            == 1
        )

    async def release_async_reply_claim(self, task_id: str) -> bool:
        """Release an unconsumed steer claim so wake task can be queued."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET reply_claimed_at = NULL "
                "WHERE task_id = ? AND reply_delivered_at IS NULL",
                (task_id,),
            ).rowcount
            > 0
        )

    async def clear_stale_async_reply_claims(self) -> int:
        """Clear in-flight steer claims left behind by a daemon crash."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET reply_claimed_at = NULL "
                "WHERE reply_claimed_at IS NOT NULL "
                "AND reply_delivered_at IS NULL"
            ).rowcount
        )

    async def promote_dispatch_async(self, task_id: str) -> bool:
        """Atomically flip a still-queued sync dispatch to detached async."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET async_wait = 1, updated_at = ? "
                f"WHERE task_id = ? AND status IN ({_EXECUTABLE_STATUS_IN}) "
                "AND kind = 'dispatch' AND async_wait = 0",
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
            "AND c.stop_reason = '' AND p.stop_reason = '' "
            "AND p.specialist = 'main' "
            "AND p.status IN ('done', 'interrupted', 'need_decision') "
            f"AND c.status IN ({_DETACHED_WAKE_STATUS_IN}) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM tasks r WHERE r.parent_task_id = c.task_id "
            "  AND r.origin_call_id = 'peer_reply_' || c.task_id"
            "  AND (r.status IN ('queued', 'running', 'done', "
            "       'need_decision', 'blocked') OR r.stop_reason != '')"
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
            "SELECT * FROM tasks WHERE status IN "
            f"({_EXECUTABLE_STATUS_IN}) "
            "ORDER BY created_at ASC"
        )

    async def list_waiting_approval_tasks(self) -> tuple[TaskRecord, ...]:
        """List all NEED_DECISION tasks across threads (including archived)."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE status IN "
            f"({_WAITING_APPROVAL_STATUS_IN}) "
            "ORDER BY created_at ASC"
        )

    async def list_settled_tasks(self) -> tuple[TaskRecord, ...]:
        """List all terminal/paused tasks for JSONL trajectory export."""
        return await self._query_tasks(
            "SELECT * FROM tasks WHERE status IN "
            f"({_TERMINAL_STATUS_IN}) "
            "ORDER BY created_at ASC"
        )

    async def has_output_event(
        self, task_id: str, kind: OutputEventKind
    ) -> bool:
        """Check whether an output event of kind was already emitted."""
        row = await self._read_fast(
            lambda conn: conn.execute(
                "SELECT 1 FROM output_events "
                "WHERE task_id = ? AND kind = ? LIMIT 1",
                (task_id, kind),
            ).fetchone()
        )
        return row is not None

    async def find_task_by_final_message(
        self, session_id: str, final_message_id: str
    ) -> TaskRecord | None:
        """Find the task that already settled final_message_id in session."""
        if not final_message_id:
            return None
        return await self._query_one_task(
            "SELECT * FROM tasks WHERE session_id = ? "
            "AND final_message_id = ? ORDER BY created_at ASC LIMIT 1",
            (session_id, final_message_id),
        )

    async def has_accepted_input(
        self, session_id: str, input_id: str
    ) -> bool:
        """Read-only check for nextloop INPUT_ACCEPTED(input_id)."""

        def _query(conn: sqlite3.Connection) -> bool:
            try:
                row = conn.execute(
                    "SELECT 1 FROM session_events "
                    "WHERE session_id = ? "
                    "AND event_type = 'input/accepted' "
                    "AND json_extract(payload_json, '$.input_id') = ? "
                    "LIMIT 1",
                    (session_id, input_id),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table: session_events" in str(exc):
                    return False
                raise
            return row is not None

        return await self._read_fast(_query)

    async def has_pending_native_approval(self, session_id: str) -> bool:
        """Fast read-only probe for unresolved nextloop APPROVAL_REQUESTED."""

        def _query(conn: sqlite3.Connection) -> bool:
            try:
                row = conn.execute(
                    "SELECT event_type FROM session_events "
                    "WHERE session_id = ? AND event_type IN ("
                    "'approval/requested', 'approval/granted', "
                    "'approval/rejected', 'approval/cancelled') "
                    "ORDER BY seq DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table: session_events" in str(exc):
                    return False
                raise
            return (
                row is not None
                and str(row["event_type"]) == "approval/requested"
            )

        return await self._read_fast(_query)

    async def ensure_outbox_intent(
        self,
        *,
        thread_key: str,
        task_id: str | None,
        kind: str,
        idempotency_key: str,
        reply_target: ReplyTarget | None,
        chunk_index: int = 0,
        text: str,
        footer: str = "",
        approval_brief_json: str = "",
        alert_reason: str = "",
    ) -> OutboxRecord:
        """Idempotently persist a pending outbound delivery intent."""

        def _insert(conn: sqlite3.Connection) -> OutboxRecord:
            now = utc_now()
            conn.execute(
                "INSERT INTO delivery_outbox ("
                "outbox_id, thread_key, task_id, kind, idempotency_key, "
                "reply_target_json, chunk_index, text, footer, "
                "approval_brief_json, alert_reason, status, attempts, "
                "last_error, external_id, sent_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'pending', 0, '', '', '', ?, ?) "
                "ON CONFLICT(idempotency_key) DO NOTHING",
                (
                    new_id("outbox"),
                    thread_key,
                    task_id,
                    kind,
                    idempotency_key,
                    _encode_target(reply_target),
                    chunk_index,
                    text,
                    footer,
                    approval_brief_json,
                    alert_reason,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM delivery_outbox WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                raise LookupError(
                    f"Outbox intent missing: {idempotency_key}"
                )
            return _row_to_outbox(row)

        return await self._run_write(_insert)

    async def get_outbox_intent(
        self, idempotency_key: str
    ) -> OutboxRecord | None:
        """Read one outbox row by idempotency key."""
        cleaned = idempotency_key.strip()
        if not cleaned:
            return None

        def _read(conn: sqlite3.Connection) -> OutboxRecord | None:
            row = conn.execute(
                "SELECT * FROM delivery_outbox WHERE idempotency_key = ?",
                (cleaned,),
            ).fetchone()
            return _row_to_outbox(row) if row is not None else None

        return await self._read_fast(_read)

    async def claim_outbox_intent(
        self, outbox_id: str, *, stale_seconds: float = 120.0
    ) -> str:
        """Atomically claim a pending row; return fencing token or ''."""
        stale = (
            datetime.now(UTC) - timedelta(seconds=stale_seconds)
        ).isoformat()
        now = utc_now()
        claimed = await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET claimed_at = ? "
                "WHERE outbox_id = ? AND status = 'pending' "
                "AND (claimed_at = '' OR claimed_at < ?)",
                (now, outbox_id, stale),
            ).rowcount
            == 1
        )
        return now if claimed else ""

    async def release_outbox_claim(
        self, outbox_id: str, *, claim: str = ""
    ) -> bool:
        """Release an in-flight claim without recording a failure."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET claimed_at = '' "
                "WHERE outbox_id = ? AND status = 'pending' "
                "AND (? = '' OR claimed_at = ?)",
                (outbox_id, claim, claim),
            ).rowcount
            == 1
        )

    async def clear_stale_outbox_claims(self) -> int:
        """Reclaim in-flight outbox rows left behind by a daemon crash."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET claimed_at = '' "
                "WHERE status = 'pending' AND claimed_at != ''"
            ).rowcount
        )

    async def cleanup_outbox_history(
        self, *, retention_days: int = 7, limit: int = 1000
    ) -> int:
        """Bounded GC of acked/superseded outbox rows older than retention."""
        cutoff = (
            datetime.now(UTC) - timedelta(days=max(0, retention_days))
        ).isoformat()
        return await self._run_write(
            lambda conn: conn.execute(
                "DELETE FROM delivery_outbox WHERE rowid IN ("
                "  SELECT rowid FROM delivery_outbox "
                "  WHERE status IN ('acked', 'superseded') "
                "  AND updated_at < ? ORDER BY updated_at ASC LIMIT ?"
                ")",
                (cutoff, max(1, limit)),
            ).rowcount
        )

    async def mark_outbox_sent(
        self,
        outbox_id: str,
        *,
        external_id: str = "",
        sent_at: str = "",
        claim: str = "",
    ) -> bool:
        """Transition a pending outbox row to sent after transport ack."""

        def _update(conn: sqlite3.Connection) -> bool:
            now = utc_now()
            return (
                conn.execute(
                    "UPDATE delivery_outbox SET status = 'sent', "
                    "claimed_at = '', "
                    "attempts = attempts + 1, last_error = '', "
                    "external_id = CASE WHEN ? != '' THEN ? "
                    "ELSE external_id END, "
                    "sent_at = ?, updated_at = ? "
                    "WHERE outbox_id = ? AND status = 'pending' "
                    "AND (? = '' OR claimed_at = ?)",
                    (
                        external_id,
                        external_id,
                        sent_at or now,
                        now,
                        outbox_id,
                        claim,
                        claim,
                    ),
                ).rowcount
                == 1
            )

        return await self._run_write(_update)

    async def mark_outbox_attempt_failed(
        self, outbox_id: str, error: str, *, claim: str = ""
    ) -> bool:
        """Record a failed send attempt while keeping the row pending."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET attempts = attempts + 1, "
                "last_error = ?, claimed_at = '', updated_at = ? "
                "WHERE outbox_id = ? AND status = 'pending' "
                "AND (? = '' OR claimed_at = ?)",
                (error[:1000], utc_now(), outbox_id, claim, claim),
            ).rowcount
            == 1
        )

    async def ack_sent_outbox_for_task(self, task_id: str) -> int:
        """Mark sent outbox rows acked once their task is settled."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET status = 'acked', "
                "updated_at = ? WHERE task_id = ? AND status = 'sent'",
                (utc_now(), task_id),
            ).rowcount
        )

    async def supersede_outbox_for_task(
        self, task_id: str, *, kind: str | None = None
    ) -> int:
        """Cancel pending outbox rows for a stopped or decided task."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET status = 'superseded', "
                "claimed_at = '', updated_at = ? "
                "WHERE task_id = ? AND status = 'pending' "
                "AND (? IS NULL OR kind = ?)",
                (utc_now(), task_id, kind, kind),
            ).rowcount
        )

    async def supersede_outbox_row(self, outbox_id: str) -> bool:
        """Cancel a single pending outbox row (e.g. orphaned task)."""
        return await self._run_write(
            lambda conn: conn.execute(
                "UPDATE delivery_outbox SET status = 'superseded', "
                "claimed_at = '', updated_at = ? "
                "WHERE outbox_id = ? AND status = 'pending'",
                (utc_now(), outbox_id),
            ).rowcount
            == 1
        )

    async def has_outbox_intent(
        self, task_id: str, *, kind: str | None = None
    ) -> bool:
        """Check whether an active outbox intent already exists for task."""
        row = await self._read_fast(
            lambda conn: conn.execute(
                "SELECT 1 FROM delivery_outbox WHERE task_id = ? "
                "AND (? IS NULL OR kind = ?) "
                "AND status != 'superseded' LIMIT 1",
                (task_id, kind, kind),
            ).fetchone()
        )
        return row is not None

    async def list_pending_outbox(
        self, *, limit: int = 200
    ) -> tuple[OutboxRecord, ...]:
        """List pending outbound intents in creation order."""

        stale = (
            datetime.now(UTC) - timedelta(seconds=120)
        ).isoformat()

        def _read(conn: sqlite3.Connection) -> tuple[OutboxRecord, ...]:
            rows = conn.execute(
                "SELECT * FROM delivery_outbox WHERE status = 'pending' "
                "AND (claimed_at = '' OR claimed_at < ?) "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (stale, max(1, limit)),
            ).fetchall()
            return tuple(_row_to_outbox(row) for row in rows)

        return await self._read_fast(_read)
