"""SQLite schema DDL fragments and PRAGMA user_version migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from .search_index import SEARCH_SCHEMA_SQL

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
                            'pending', 'sent', 'acked', 'superseded', 'failed'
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
    reply_claimed_at TEXT,
    watch_id        TEXT,
    plan_taint      INTEGER NOT NULL DEFAULT 0,
    plan_json       TEXT NOT NULL DEFAULT '',
    stop_reason     TEXT NOT NULL DEFAULT '',
    granted_approval_scope TEXT NOT NULL DEFAULT '',
    waiting_approval_json TEXT NOT NULL DEFAULT '',
    wake_retries   INTEGER NOT NULL DEFAULT 0,
    workspace       TEXT NOT NULL DEFAULT '',
    device          TEXT NOT NULL DEFAULT 'local',
    rev INTEGER NOT NULL DEFAULT 0
)"""


_MIGRATE_V5_TASKS_SQL = f"""
CREATE TABLE tasks_v5 {_TASKS_TABLE_BODY};
INSERT INTO tasks_v5({_TASKS_COLUMNS})
SELECT {_TASKS_COLUMNS} FROM tasks
"""


def _run_migration_statements(
    conn: sqlite3.Connection, statements: Sequence[str]
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in statements:
            cleaned = statement.strip()
            if cleaned:
                conn.execute(cleaned)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def migrate_v3(
    conn: sqlite3.Connection,
) -> None:
    columns = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    statements: list[str] = []
    if "pending_approval_scope" not in columns:
        statements.append(
            "ALTER TABLE tasks ADD COLUMN "
            "pending_approval_scope TEXT NOT NULL DEFAULT ''"
        )
    if "live_card_id" not in columns:
        statements.append("ALTER TABLE tasks ADD COLUMN live_card_id TEXT")
    _run_migration_statements(conn, statements)


def migrate_v4(
    conn: sqlite3.Connection,
) -> None:
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
    }
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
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
    _run_migration_statements(conn, statements)


def migrate_v5(
    conn: sqlite3.Connection,
) -> None:
    task_sql_row = conn.execute(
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
        for row in conn.execute("PRAGMA table_info(trace_search_fts)")
    }
    has_fts = (
        conn.execute(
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
                "ALTER TABLE trace_search_fts_v5 RENAME TO trace_search_fts",
            ]
        )
    if statements:
        _run_migration_statements(conn, statements)


def migrate_v6(
    conn: sqlite3.Connection,
) -> None:
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
    }
    if "custom_title" not in thread_cols:
        _run_migration_statements(
            conn,
            [
                "ALTER TABLE threads ADD COLUMN "
                "custom_title TEXT NOT NULL DEFAULT ''"
            ],
        )


def migrate_v7(
    conn: sqlite3.Connection,
) -> None:
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    statements: list[str] = []
    if "async_wait" not in task_cols:
        statements.append(
            "ALTER TABLE tasks ADD COLUMN async_wait INTEGER NOT NULL DEFAULT 0"
        )
    if "reply_delivered_at" not in task_cols:
        statements.append(
            "ALTER TABLE tasks ADD COLUMN reply_delivered_at TEXT"
        )
    if statements:
        _run_migration_statements(conn, statements)


def migrate_v8(
    conn: sqlite3.Connection,
) -> None:
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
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
    _run_migration_statements(conn, statements)


def migrate_v9(
    conn: sqlite3.Connection,
) -> None:
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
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
    _run_migration_statements(conn, statements)


def migrate_v10(
    conn: sqlite3.Connection,
) -> None:
    def has_table(table: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            is not None
        )

    def cols(table: str) -> set[str]:
        if not has_table(table):
            return set()
        return {
            str(row["name"])
            for row in conn.execute(f"PRAGMA table_info({table})")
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
            statements.append("ALTER TABLE tasks ADD COLUMN watch_id TEXT")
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
    statements.insert(0, "DROP INDEX IF EXISTS output_events_kind_seq_idx")
    if statements:
        _run_migration_statements(conn, statements)


def migrate_v11(
    conn: sqlite3.Connection,
) -> None:
    has_watches = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watches'"
    ).fetchone()
    if has_watches is None:
        return
    cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(watches)")
    }
    statements: list[str] = []
    if "schedule_id" not in cols:
        statements.append("ALTER TABLE watches ADD COLUMN schedule_id TEXT")
    if "target_source" not in cols:
        statements.append(
            "ALTER TABLE watches ADD COLUMN target_source "
            "TEXT NOT NULL DEFAULT ''"
        )
    if "last_run_at" not in cols:
        statements.append("ALTER TABLE watches ADD COLUMN last_run_at TEXT")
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
    has_sched = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedules'"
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
        _run_migration_statements(conn, statements)


def migrate_v12(
    conn: sqlite3.Connection,
) -> None:
    _run_migration_statements(
        conn,
        [
            "DROP INDEX IF EXISTS tasks_running_specialist_idx",
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "tasks_running_specialist_idx "
            "ON tasks(specialist) WHERE status = 'running' "
            "AND kind != 'consult' "
            "AND specialist NOT IN ('main', 'wish')",
        ],
    )


def migrate_v13(
    conn: sqlite3.Connection,
) -> None:
    conn.executescript(SEARCH_SCHEMA_SQL)
    conn.execute("DROP TABLE IF EXISTS trace_search_fts")
    conn.execute(
        "INSERT OR IGNORE INTO search_index_state(k, v) "
        "VALUES ('session_events_rowid', 0)"
    )


def migrate_v14(
    conn: sqlite3.Connection,
) -> None:
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
    }
    if "last_read_seq" not in thread_cols:
        conn.execute(
            "ALTER TABLE threads ADD COLUMN "
            "last_read_seq INTEGER NOT NULL DEFAULT 0"
        )


def migrate_v15(
    conn: sqlite3.Connection,
) -> None:
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    if task_cols:
        if "stop_reason" not in task_cols:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN "
                "stop_reason TEXT NOT NULL DEFAULT ''"
            )
        if "granted_approval_scope" not in task_cols:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN "
                "granted_approval_scope TEXT NOT NULL DEFAULT ''"
            )


def migrate_v16(
    conn: sqlite3.Connection,
) -> None:
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    if task_cols and "waiting_approval_json" not in task_cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN "
            "waiting_approval_json TEXT NOT NULL DEFAULT ''"
        )


def migrate_v17(
    conn: sqlite3.Connection,
) -> None:
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    if "reply_claimed_at" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN reply_claimed_at TEXT")
    outbox_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(delivery_outbox)")
    }
    if outbox_cols and "external_id" not in outbox_cols:
        conn.execute(
            "ALTER TABLE delivery_outbox ADD COLUMN "
            "external_id TEXT NOT NULL DEFAULT ''"
        )
    if outbox_cols and "footer" not in outbox_cols:
        conn.execute(
            "ALTER TABLE delivery_outbox ADD COLUMN "
            "footer TEXT NOT NULL DEFAULT ''"
        )
    if outbox_cols and "claimed_at" not in outbox_cols:
        conn.execute(
            "ALTER TABLE delivery_outbox ADD COLUMN "
            "claimed_at TEXT NOT NULL DEFAULT ''"
        )
    for stmt in _OUTBOX_TABLE_SQL.strip().split(";"):
        if stmt.strip():
            conn.execute(stmt)
    _dedupe_peer_reply_wakes(conn)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS tasks_peer_reply_call_idx "
        "ON tasks (parent_task_id, origin_call_id) "
        "WHERE origin_call_id LIKE 'peer_reply_%'"
    )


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


def migrate_v18(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("DROP INDEX IF EXISTS tasks_running_specialist_idx")


def migrate_v19(
    conn: sqlite3.Connection,
) -> None:
    usage_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(usage_stats)")
    }
    if usage_cols:
        for col_name, col_ddl in _V19_USAGE_COLUMNS:
            if col_name not in usage_cols:
                conn.execute(
                    "ALTER TABLE usage_stats ADD COLUMN "
                    f"{col_name} {col_ddl}"
                )
        conn.execute(
            "UPDATE usage_stats SET day_local = COALESCE("
            "date(substr(created_at, 1, 19) || 'Z', '+8 hours'), day_utc"
            ") WHERE day_local = ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS usage_stats_local_cover_idx "
            "ON usage_stats("
            "day_local, model_id, specialist, purpose, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS usage_stats_task_idx "
            "ON usage_stats(task_id) WHERE task_id != ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS usage_stats_thread_idx "
            "ON usage_stats(thread_key, created_at) WHERE thread_key != ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS usage_stats_created_idx "
            "ON usage_stats(created_at)"
        )
    conn.executescript(_V19_OBSERVABILITY_TABLES_SQL)


THREAD_EPOCH_ROTATE_EXPR = (
    "((CASE WHEN instr(epoch, ':') > 0 "
    "THEN CAST(substr(epoch, 1, instr(epoch, ':') - 1) AS INTEGER) "
    "ELSE 0 END) + 1) || ':' || lower(hex(randomblob(16)))"
)


def migrate_v22(conn: sqlite3.Connection) -> None:
    """Persist versioned thread epochs, task revisions, and turn projections.

    Idempotent across v19, draft v20/v21, and main v21 layouts.
    """
    migrate_v21(conn)
    thread_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(threads)")
    }
    if thread_cols and "epoch" not in thread_cols:
        conn.execute(
            "ALTER TABLE threads ADD COLUMN epoch TEXT NOT NULL DEFAULT ''"
        )
    if thread_cols:
        conn.execute(
            "UPDATE threads SET epoch = '1:' || lower(hex(randomblob(16))) "
            "WHERE epoch = ''"
        )
        conn.execute(
            "UPDATE threads SET epoch = '1:' || epoch "
            "WHERE instr(epoch, ':') = 0"
        )
    task_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")
    }
    if task_cols and "rev" not in task_cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN rev INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS thread_task_watermarks (\n"
        "    thread_key TEXT PRIMARY KEY,\n"
        "    rev INTEGER NOT NULL DEFAULT 0\n"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _projection_dirty_tasks (\n"
        "    thread_key TEXT NOT NULL,\n"
        "    task_id TEXT NOT NULL,\n"
        "    PRIMARY KEY (thread_key, task_id)\n"
        ")"
    )
    conn.execute(
        "INSERT INTO thread_task_watermarks(thread_key, rev) "
        "SELECT thread_key, COUNT(*) FROM tasks GROUP BY thread_key "
        "ON CONFLICT(thread_key) DO UPDATE SET rev = MAX(rev, excluded.rev)"
    )
    conn.execute(
        "UPDATE tasks SET rev = COALESCE((SELECT w.rev FROM thread_task_watermarks w "
        "WHERE w.thread_key = tasks.thread_key), 1) WHERE rev = 0"
    )

def _copy_orphan_outbox_v20(conn: sqlite3.Connection) -> None:
    """Recover rows from delivery_outbox_v19 left by an interrupted copy."""
    cols = [
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(delivery_outbox)")
    ]
    col_list = ", ".join(cols)
    conn.execute(
        f"INSERT OR IGNORE INTO delivery_outbox ({col_list}) "
        f"SELECT {col_list} FROM delivery_outbox_v19"
    )
    conn.execute("DROP TABLE delivery_outbox_v19")


def migrate_v20(conn: sqlite3.Connection) -> None:
    """Add tasks.wake_retries and widen delivery_outbox.status CHECK."""
    cols = {
        str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")
    }
    if cols and "wake_retries" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN wake_retries "
            "INTEGER NOT NULL DEFAULT 0"
        )
    row = conn.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE type = 'table' AND name = 'delivery_outbox'"
    ).fetchone()
    orphan = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'delivery_outbox_v19'"
    ).fetchone()
    if row is None or "'failed'" in str(row[0]):
        if orphan is not None and row is not None:
            _copy_orphan_outbox_v20(conn)
        return
    for idx in (
        "idx_delivery_outbox_status",
        "idx_delivery_outbox_task",
        "idx_delivery_outbox_gc",
    ):
        conn.execute(f"DROP INDEX IF EXISTS {idx}")
    conn.execute(
        "ALTER TABLE delivery_outbox RENAME TO delivery_outbox_v19"
    )
    for stmt in _OUTBOX_TABLE_SQL.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    _copy_orphan_outbox_v20(conn)


def migrate_v21(conn: sqlite3.Connection) -> None:
    """Persist per-task routes and ensure threads.device exists."""
    th_cols = {
        str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)")
    }
    if th_cols:
        if "workspace" not in th_cols:
            conn.execute("ALTER TABLE threads ADD COLUMN workspace TEXT")
        if "device" not in th_cols:
            conn.execute(
                "ALTER TABLE threads ADD COLUMN device "
                "TEXT NOT NULL DEFAULT 'local'"
            )
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")}
    if not cols:
        return
    if "workspace" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN workspace TEXT NOT NULL DEFAULT ''"
        )
    if "device" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN device TEXT NOT NULL DEFAULT 'local'"
        )
    conn.execute(
        "UPDATE tasks SET "
        "workspace = COALESCE((SELECT t.workspace FROM threads t "
        "WHERE t.thread_key = tasks.thread_key), ''), "
        "device = COALESCE((SELECT t.device FROM threads t "
        "WHERE t.thread_key = tasks.thread_key), 'local')"

    )




def _dedupe_peer_reply_wakes(
    conn: sqlite3.Connection,
) -> None:
    dupes = conn.execute(
        "SELECT parent_task_id, origin_call_id FROM tasks "
        "WHERE origin_call_id LIKE 'peer_reply_%' "
        "GROUP BY parent_task_id, origin_call_id HAVING COUNT(*) > 1"
    ).fetchall()
    for row in dupes:
        pid = row["parent_task_id"]
        cid = row["origin_call_id"]
        conn.execute(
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


def _has_legacy_tasks(
    conn: sqlite3.Connection,
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
    ).fetchone()
    return row is not None


def _run_legacy_migrations(conn: sqlite3.Connection, version: int) -> None:
    if version < 2:
        _run_migration_statements(conn, _MIGRATE_V2_SQL.strip().split(";"))
    if version < 3:
        migrate_v3(conn)
    if version < 4:
        migrate_v4(conn)
    if version < 5:
        migrate_v5(conn)
    if version < 6:
        migrate_v6(conn)
    if version < 7:
        migrate_v7(conn)
    if version < 8:
        migrate_v8(conn)
    if version < 9:
        migrate_v9(conn)
    if version < 10:
        migrate_v10(conn)
    if version < 11:
        migrate_v11(conn)
    if version < 12:
        migrate_v12(conn)
    if version < 13:
        migrate_v13(conn)
    if version < 14:
        migrate_v14(conn)
    if version < 15:
        migrate_v15(conn)
    if version < 16:
        migrate_v16(conn)
    if version < 17:
        migrate_v17(conn)
    if version < 18:
        migrate_v18(conn)
    if version < 19:
        migrate_v19(conn)
    if version < 20:
        migrate_v20(conn)
    if version < 21:
        migrate_v21(conn)
    if version < 22:
        migrate_v22(conn)


def init_or_migrate(
    conn: sqlite3.Connection, schema_sql: str, schema_version: int
) -> None:
    ver_row = conn.execute("PRAGMA user_version").fetchone()
    version = int(ver_row[0]) if ver_row is not None else 0
    if _has_legacy_tasks(conn):
        _run_legacy_migrations(conn, version)
    conn.executescript(schema_sql)
    job_cols = {
        str(r["name"]) for r in conn.execute("PRAGMA table_info(local_jobs)")
    }
    if "started_token" not in job_cols:
        conn.execute(
            "ALTER TABLE local_jobs ADD COLUMN "
            "started_token TEXT NOT NULL DEFAULT ''"
        )
    if "timeout_seconds" not in job_cols:
        conn.execute("ALTER TABLE local_jobs ADD COLUMN timeout_seconds REAL")
    if "thread_key" not in job_cols:
        conn.execute(
            "ALTER TABLE local_jobs ADD COLUMN "
            "thread_key TEXT NOT NULL DEFAULT ''"
        )
    if "kind" not in job_cols:
        conn.execute(
            "ALTER TABLE local_jobs ADD COLUMN "
            "kind TEXT NOT NULL DEFAULT 'detached'"
        )
    if "tracked_pgids" not in job_cols:
        conn.execute(
            "ALTER TABLE local_jobs ADD COLUMN "
            "tracked_pgids TEXT NOT NULL DEFAULT '[]'"
        )
    ingress_cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(ingress_events)")
    }
    if "actor_id" not in ingress_cols:
        conn.execute(
            "ALTER TABLE ingress_events ADD COLUMN "
            "actor_id TEXT NOT NULL DEFAULT ''"
        )
    if "is_owner" not in ingress_cols:
        conn.execute(
            "ALTER TABLE ingress_events ADD COLUMN "
            "is_owner INTEGER NOT NULL DEFAULT 0"
        )
    if version < 9:
        migrate_v9(conn)
    if version < 10:
        migrate_v10(conn)
    if version < 11:
        migrate_v11(conn)
    if version < 12:
        migrate_v12(conn)
    if version < 13:
        migrate_v13(conn)
    if version < 14:
        migrate_v14(conn)
    if version < 15:
        migrate_v15(conn)
    if version < 16:
        migrate_v16(conn)
    if version < 17:
        migrate_v17(conn)
    if version < 18:
        migrate_v18(conn)
    if version < 19:
        migrate_v19(conn)
    owns_tx = not conn.in_transaction
    if owns_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if version < 20:
            migrate_v20(conn)
        if version < 21:
            migrate_v21(conn)
        if version < 22:
            migrate_v22(conn)
        if version < schema_version:
            conn.execute(f"PRAGMA user_version = {schema_version}")
        if owns_tx:
            conn.execute("COMMIT")
    except BaseException:
        if owns_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

