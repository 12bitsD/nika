"""Undo support for rewind_backups: restore files, chat rows, and FTS index."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import utc_now
from nextloop.events.summary import SessionSummary

from nika.core.file_snapshot import (
    decide_restore,
    load_blobs,
    read_file_bytes,
)
from nika.core.history_boundary import DbTarget, connect_db, row_to_event
from nika.storage.db import NikaLedger
from nika.storage.db_migrations import THREAD_EPOCH_ROTATE_EXPR

_KEEP_BACKUPS_PER_THREAD = 20


class RewindBackupError(Exception):
    """Backup lookup or restore precondition failed."""


@dataclass(frozen=True)
class RewindBackup:
    """One restorable pre-rewind backup entry."""

    backup_id: str
    thread_key: str
    anchor_task_id: str
    mode: str
    created_at: str


async def list_rewind_backups(
    ledger: NikaLedger, thread_key: str, *, limit: int = 20
) -> list[RewindBackup]:
    """Return recent undoable rewind backups for a thread, newest first."""

    def _read(conn: sqlite3.Connection) -> list[RewindBackup]:
        rows = conn.execute(
            "SELECT backup_id, thread_key, anchor_task_id, snapshot_json, "
            "created_at FROM rewind_backups WHERE thread_key = ? "
            "ORDER BY seq DESC LIMIT ?",
            (thread_key, max(1, min(limit, 100))),
        ).fetchall()
        out: list[RewindBackup] = []
        for r in rows:
            try:
                snap = json.loads(str(r["snapshot_json"]))
                mode = str(snap.get("mode", "both"))
            except ValueError:
                mode = "both"
            out.append(
                RewindBackup(
                    backup_id=str(r["backup_id"]),
                    thread_key=str(r["thread_key"]),
                    anchor_task_id=str(r["anchor_task_id"]),
                    mode=mode,
                    created_at=str(r["created_at"]),
                )
            )
        return out

    return await ledger._read_fast(_read)


def prune_rewind_backups(conn: sqlite3.Connection, thread_key: str) -> None:
    """Keep only the most recent 20 backups per thread."""
    conn.execute(
        "DELETE FROM rewind_backups WHERE thread_key = ? AND seq NOT IN ("
        "SELECT seq FROM rewind_backups WHERE thread_key = ? "
        "ORDER BY seq DESC LIMIT ?)",
        (thread_key, thread_key, _KEEP_BACKUPS_PER_THREAD),
    )
    NikaLedger._gc_checkpoint_blobs_locked(conn)


def load_backup_row(
    target: DbTarget, *, thread_key: str, backup_id: str
) -> tuple[RewindBackup, dict[str, Any], dict[str, bytes]]:
    """Fetch one backup snapshot and its file blobs; raise if missing."""
    with connect_db(target, readonly=True) as conn:
        if backup_id:
            row: sqlite3.Row | None = conn.execute(
                "SELECT backup_id, thread_key, anchor_task_id, snapshot_json, "
                "created_at FROM rewind_backups "
                "WHERE thread_key = ? AND backup_id = ?",
                (thread_key, backup_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT backup_id, thread_key, anchor_task_id, snapshot_json, "
                "created_at FROM rewind_backups WHERE thread_key = ? "
                "ORDER BY seq DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
        if row is None:
            raise RewindBackupError("backup_not_found")
        snap = json.loads(str(row["snapshot_json"]))
        files_meta = snap.get("files") or {}
        blobs = load_blobs(
            conn, (str(m.get("sha256") or "") for m in files_meta.values())
        )
    meta = RewindBackup(
        backup_id=str(row["backup_id"]),
        thread_key=str(row["thread_key"]),
        anchor_task_id=str(row["anchor_task_id"]),
        mode=str(snap.get("mode", "both")),
        created_at=str(row["created_at"]),
    )
    return meta, snap, blobs


def _restore_target(
    raw_path: str, meta: Mapping[str, Any], blobs: Mapping[str, bytes]
) -> bytes | None:
    sha = str(meta.get("sha256") or "")
    if not sha:
        return None
    if sha not in blobs:
        raise RewindBackupError(
            f"backup blob missing for '{raw_path}' (sha256={sha[:12]})"
        )
    return blobs[sha]


def plan_file_restore(
    files_meta: Mapping[str, Any], blobs: Mapping[str, bytes]
) -> tuple[dict[str, bytes | None], dict[str, bytes | None], tuple[str, ...]]:
    """Plan restoring pre-rewind file contents; skip externally edited files."""
    plan: dict[str, bytes | None] = {}
    pre: dict[str, bytes | None] = {}
    conflicts: list[str] = []
    for raw_path, meta in files_meta.items():
        current = read_file_bytes(Path(raw_path))
        target = _restore_target(raw_path, meta, blobs)
        post_hash = str(meta.get("post_hash") or "") or None
        decision = decide_restore(current, target, post_hash)
        if decision == "conflict":
            conflicts.append(raw_path)
        elif decision == "write":
            pre[raw_path] = current
            plan[raw_path] = target
    return plan, pre, tuple(conflicts)


def _insert_row(
    conn: sqlite3.Connection,
    table: str,
    row: Mapping[str, Any],
    *,
    replace: bool = True,
) -> None:
    cols = [k for k in row if k != "rowid"]
    marks = ",".join("?" for _ in cols)
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    conn.execute(
        f"{verb} INTO {table} ({', '.join(cols)}) VALUES ({marks})",
        tuple(row[c] for c in cols),
    )


def _restore_output_events(
    conn: sqlite3.Connection, thread_key: str, rows: list[dict[str, Any]]
) -> None:
    if not thread_key or not rows:
        return
    max_seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM output_events "
            "WHERE thread_key = ?",
            (thread_key,),
        ).fetchone()[0]
    )
    for row in sorted(rows, key=lambda r: int(r.get("seq") or 0)):
        item = dict(row)
        if int(item.get("seq") or 0) <= max_seq:
            item.pop("seq", None)
        _insert_row(conn, "output_events", item)
        max_seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM output_events "
                "WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()[0]
        )


def _insert_session_event(
    conn: sqlite3.Connection, sid: str, row: Mapping[str, Any], max_seq: int
) -> tuple[int, int | None]:
    eid = str(row.get("event_id") or "")
    if eid and conn.execute(
        "SELECT 1 FROM session_events WHERE event_id = ?", (eid,)
    ).fetchone():
        return max_seq, None
    item = dict(row)
    raw_seq = int(item.get("seq") or 0)
    seq = max_seq + 1 if raw_seq <= max_seq else raw_seq
    item["seq"] = seq
    _insert_row(conn, "session_events", item, replace=False)
    rid = int(
        conn.execute(
            "SELECT rowid FROM session_events "
            "WHERE session_id = ? AND seq = ?",
            (sid, seq),
        ).fetchone()[0]
    )
    return seq, rid


def _restore_session_events(
    conn: sqlite3.Connection, sid: str, rows: list[dict[str, Any]]
) -> int | None:
    max_seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM session_events "
            "WHERE session_id = ?",
            (sid,),
        ).fetchone()[0]
    )
    min_rowid: int | None = None
    for row in sorted(rows, key=lambda r: int(r.get("seq") or 0)):
        max_seq, rid = _insert_session_event(conn, sid, row, max_seq)
        if rid is not None:
            min_rowid = rid if min_rowid is None else min(min_rowid, rid)
    return min_rowid


def refresh_session_meta(conn: sqlite3.Connection, sid: str) -> None:
    """Re-fold nextloop's session_meta summary from surviving session_events."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'session_meta'"
    ).fetchone()
    if has_meta is None:
        return
    rows = conn.execute(
        "SELECT * FROM session_events WHERE session_id = ? ORDER BY seq ASC",
        (sid,),
    ).fetchall()
    summary = SessionSummary.from_events(sid, [row_to_event(r) for r in rows])
    conn.execute(
        "INSERT INTO session_meta(session_id, summary_json) VALUES (?, ?) "
        "ON CONFLICT(session_id) DO UPDATE "
        "SET summary_json = excluded.summary_json",
        (sid, json.dumps(summary.to_dict())),
    )


def _restore_sessions_and_watermark(
    conn: sqlite3.Connection, sessions: Mapping[str, Any]
) -> None:
    min_restored: int | None = None
    for sid, rows in sessions.items():
        rid = _restore_session_events(conn, str(sid), rows)
        if rid is not None:
            refresh_session_meta(conn, str(sid))
            candidates = [v for v in (min_restored, rid) if v is not None]
            min_restored = min(candidates)
    if min_restored is not None:
        conn.execute(
            "INSERT INTO search_index_state(k, v) "
            "VALUES ('session_events_rowid', ?) "
            "ON CONFLICT(k) DO UPDATE SET v = MIN(v, excluded.v)",
            (max(0, min_restored - 1),),
        )


def _restore_thread_cursor(
    conn: sqlite3.Connection, th: Mapping[str, Any]
) -> None:
    if not th:
        return
    tk = str(th.get("thread_key") or "")
    conn.execute(
        "UPDATE threads SET last_task_id = ?, last_session_id = ?, "
        "last_specialist = COALESCE(?, last_specialist), "
        "last_output_seq = COALESCE((SELECT MAX(seq) FROM output_events "
        f"WHERE thread_key = ?), 0), epoch = {THREAD_EPOCH_ROTATE_EXPR}, "
        "updated_at = ? WHERE thread_key = ?",
        (
            th.get("last_task_id"),
            th.get("last_session_id"),
            th.get("last_specialist"),
            tk,
            utc_now(),
            tk,
        ),
    )


def restore_chat_snapshot(
    conn: sqlite3.Connection, snap: Mapping[str, Any]
) -> int:
    """Re-insert backed-up tasks, output_events, and session_events."""
    tasks = sorted(
        snap.get("tasks") or [], key=lambda r: int(r.get("rowid") or 0)
    )
    for row in tasks:
        _insert_row(conn, "tasks", row)
    for row in snap.get("ingress_events") or []:
        _insert_row(conn, "ingress_events", row, replace=False)
    th = snap.get("thread_before") or {}
    thread_key = str(th.get("thread_key") or "")
    _restore_output_events(
        conn, thread_key, snap.get("output_events") or []
    )
    _restore_sessions_and_watermark(conn, snap.get("session_events") or {})
    _restore_thread_cursor(conn, th)
    if thread_key:
        conn.execute(
            "DELETE FROM turn_projections WHERE thread_key = ?", (thread_key,)
        )
        conn.execute(
            "DELETE FROM task_delete_log WHERE thread_key = ?", (thread_key,)
        )
        conn.execute(
            "DELETE FROM _projection_dirty_tasks WHERE thread_key = ?",
            (thread_key,),
        )
    return len(tasks)
