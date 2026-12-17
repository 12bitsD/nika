#!/usr/bin/env python3
"""Backup, migrate (v20), backfill, verify, and restore turn projections.

Usage:
  python scripts/migrate_turn_projections.py --db ~/.nika/nika.db
  python scripts/migrate_turn_projections.py --db ~/.nika/nika.db --verify
  python scripts/migrate_turn_projections.py --db ~/.nika/nika.db --restore <backup.db> --yes
  python scripts/migrate_turn_projections.py --db ~/.nika/nika.db --rebuild

Backfill reads raw events on a query_only snapshot connection and commits
short batches, so a live WAL writer is never blocked by event compaction.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.contracts import TASK_TERMINAL_STATUSES
from nika.runtime.events import _event_wire_dict
from nika.runtime.history_view import compact_history_events
from nika.storage import db_migrations
from nika.storage.db import SCHEMA_SQL
from nika.storage.ledger_records import (
    SCHEMA_VERSION,
    _row_to_output,
    _row_to_task,
)
from nika.storage.turn_projection import build_task_projection
from nika.storage.turn_projection_store import (
    compute_terminal_projections_sync,
    persist_computed_projections_sync,
)

_TERMINAL_STATUS_VALUES = frozenset(s.value for s in TASK_TERMINAL_STATUSES)
_TERMINAL_IN = ", ".join(f"'{s.value}'" for s in sorted(TASK_TERMINAL_STATUSES))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=5.0, isolation_level=None
        )
        conn.execute("PRAGMA query_only=ON")
    else:
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _create_backup(db_path: Path, backup_dir: Path | None) -> dict[str, Any]:
    """Consistent online backup via SQLite backup API + sha256 manifest."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_dir = backup_dir or (db_path.parent / "backups" / "turn_projections")
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_path = target_dir / f"{db_path.stem}-{stamp}-{os.getpid()}.db"
    src = _connect(db_path, readonly=True)
    try:
        ver = int(src.execute("PRAGMA user_version").fetchone()[0])
        dst = sqlite3.connect(str(backup_path))
        try:
            dst.execute("PRAGMA journal_mode=DELETE")
            src.backup(dst, pages=4096)
        finally:
            dst.close()
    finally:
        src.close()
    sha = _sha256_file(backup_path)
    manifest = {
        "created_at": stamp,
        "source_db": str(db_path),
        "backup_db": str(backup_path),
        "source_user_version": ver,
        "size_bytes": backup_path.stat().st_size,
        "sha256": sha,
    }
    manifest_path = backup_path.with_suffix(".manifest.json")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _ensure_schema(conn: sqlite3.Connection) -> int:
    conn.execute("PRAGMA journal_mode=WAL")
    db_migrations.init_or_migrate(conn, SCHEMA_SQL, SCHEMA_VERSION)
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _list_threads(conn: sqlite3.Connection, thread_key: str | None) -> list[str]:
    if thread_key:
        return [] if _is_purged(conn, thread_key) else [thread_key]
    rows = conn.execute(
        "SELECT DISTINCT t.thread_key FROM tasks t "
        "LEFT JOIN threads th ON th.thread_key = t.thread_key "
        "WHERE th.purged_at IS NULL ORDER BY t.thread_key"
    ).fetchall()
    return [str(r["thread_key"]) for r in rows]


def _is_purged(conn: sqlite3.Connection, thread_key: str) -> bool:
    row = conn.execute(
        "SELECT purged_at FROM threads WHERE thread_key = ?", (thread_key,)
    ).fetchone()
    return bool(row is not None and row["purged_at"])


def _pending_terminal_ids(
    reader: sqlite3.Connection, thread_key: str
) -> list[str]:
    rows = reader.execute(
        "SELECT t.task_id FROM tasks t "
        "LEFT JOIN turn_projections p ON p.task_id = t.task_id "
        f"WHERE t.thread_key = ? AND t.status IN ({_TERMINAL_IN}) "
        "AND (p.task_id IS NULL OR p.is_terminal != 1 "
        "OR p.task_updated_at != t.updated_at "
        "OR p.last_seq < COALESCE((SELECT MAX(e.seq) FROM output_events e "
        "WHERE e.thread_key = t.thread_key AND e.task_id = t.task_id), 0)) "
        "ORDER BY t.created_at ASC, t.rowid ASC",
        (thread_key,),
    ).fetchall()
    return [str(r["task_id"]) for r in rows]


def _backfill(
    db_path: Path, *, thread_key: str | None, batch_size: int
) -> dict[str, Any]:
    writer = _connect(db_path)
    ver = _ensure_schema(writer)
    reader = _connect(db_path, readonly=True)
    t0 = time.perf_counter()
    total_written = 0
    threads = _list_threads(reader, thread_key)
    try:
        for idx, tk in enumerate(threads, start=1):
            if _is_purged(reader, tk):
                continue
            pending = _pending_terminal_ids(reader, tk)
            tk_written = 0
            for start in range(0, len(pending), max(1, batch_size)):
                chunk = pending[start : start + max(1, batch_size)]
                pairs = [(tk, tid) for tid in chunk]
                # Read + compact without holding any write lock.
                reader.execute("BEGIN")
                try:
                    computed = compute_terminal_projections_sync(reader, pairs)
                finally:
                    reader.execute("COMMIT")
                if not computed:
                    continue
                writer.execute("BEGIN IMMEDIATE")
                try:
                    persist_computed_projections_sync(writer, computed)
                    writer.execute("COMMIT")
                except BaseException:
                    if writer.in_transaction:
                        writer.execute("ROLLBACK")
                    raise
                tk_written += len(computed)
                total_written += len(computed)
            if pending:
                print(
                    f"[backfill {idx}/{len(threads)}] {tk}: "
                    f"{tk_written}/{len(pending)} terminal turns materialized",
                    flush=True,
                )
    finally:
        reader.close()
        writer.close()
    return {
        "user_version": ver,
        "threads": len(threads),
        "materialized": total_written,
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }


def _verify(
    db_path: Path, *, thread_key: str | None, sample: int
) -> dict[str, Any]:
    reader = _connect(db_path, readonly=True)
    mismatches: list[str] = []
    checked = 0
    try:
        has_proj = reader.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='turn_projections'"
        ).fetchone()
        if has_proj is None:
            return {"ok": False, "checked": 0, "errors": ["missing turn_projections"]}
        threads = _list_threads(reader, thread_key)
        if sample > 0 and len(threads) > sample:
            threads = random.Random(42).sample(threads, sample)
        for tk in threads:
            task_rows = reader.execute(
                "SELECT t.*, p.turn_ordinal, p.task_updated_at, p.is_terminal, "
                "p.turn_json, p.events_json FROM tasks t "
                "LEFT JOIN turn_projections p ON p.task_id = t.task_id "
                "WHERE t.thread_key = ? "
                "ORDER BY t.created_at ASC, t.rowid ASC",
                (tk,),
            ).fetchall()
            for ordinal, row in enumerate(task_rows):
                if str(row["status"]) not in _TERMINAL_STATUS_VALUES:
                    continue
                checked += 1
                tid = str(row["task_id"])
                if row["events_json"] is None or not row["is_terminal"]:
                    mismatches.append(f"{tk}/{tid}: missing terminal projection")
                    continue
                if (
                    int(row["turn_ordinal"]) != ordinal
                    or str(row["task_updated_at"]) != str(row["updated_at"])
                ):
                    mismatches.append(f"{tk}/{tid}: stale ordinal or task_updated_at")
                    continue
                task = _row_to_task(row)
                raw_rows = reader.execute(
                    "SELECT * FROM output_events WHERE thread_key = ? "
                    "AND task_id = ? ORDER BY seq ASC",
                    (tk, tid),
                ).fetchall()
                raw_evs = [_row_to_output(r) for r in raw_rows]
                parent_spec = ""
                if task.parent_task_id:
                    prow = reader.execute(
                        "SELECT specialist FROM tasks WHERE task_id = ?",
                        (task.parent_task_id,),
                    ).fetchone()
                    if prow is not None:
                        parent_spec = str(prow["specialist"] or "")
                expected_turn = json.dumps(
                    build_task_projection(task, raw_evs, parent_specialist=parent_spec).turn,
                    ensure_ascii=False,
                )
                compacted = compact_history_events(
                    raw_evs, kept_task_ids=frozenset({tid})
                )
                expected_events = json.dumps(
                    [_event_wire_dict(e) for e in compacted], ensure_ascii=False
                )
                if (
                    str(row["events_json"]) != expected_events
                    or str(row["turn_json"]) != expected_turn
                ):
                    mismatches.append(f"{tk}/{tid}: byte mismatch vs raw replay")
    finally:
        reader.close()
    return {
        "ok": not mismatches,
        "checked": checked,
        "mismatch_count": len(mismatches),
        "errors": mismatches[:20],
    }


def _rebuild_empty(db_path: Path, *, thread_key: str | None) -> dict[str, Any]:
    """Drop derived projections (optionally for one thread) to force lazy rebuild."""
    conn = _connect(db_path)
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if thread_key:
                conn.execute(
                    "DELETE FROM turn_projections WHERE thread_key = ?",
                    (thread_key,),
                )
            else:
                conn.execute("DELETE FROM turn_projections")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {"ok": True, "thread_key": thread_key or "*"}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_db_not_in_use(db_path: Path) -> None:
    """Refuse online restore while a daemon or another process holds the DB."""
    pid_file = db_path.parent / "nika.pid"
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = 0
        if pid != os.getpid() and _pid_alive(pid):
            raise PermissionError(
                f"Nika daemon is running (pid {pid}, from {pid_file}); "
                "stop `nika serve` before restoring the database"
            )
    lsof = shutil.which("lsof")
    if lsof and db_path.exists():
        proc = subprocess.run(
            [lsof, "-F", "p", "--", str(db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                pid = int(line[1:])
                if pid != os.getpid() and _pid_alive(pid):
                    raise PermissionError(
                        f"database {db_path} is open by running pid {pid}; "
                        "stop the process before restoring"
                    )


def _restore(db_path: Path, backup: Path, *, assume_yes: bool) -> dict[str, Any]:
    if not backup.is_file():
        raise FileNotFoundError(f"backup not found: {backup}")
    manifest_path = backup.with_suffix(".manifest.json")
    expected_sha = ""
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected_sha = str(manifest.get("sha256") or "")
    actual_sha = _sha256_file(backup)
    if expected_sha and expected_sha != actual_sha:
        raise ValueError(
            f"backup sha256 mismatch: expected {expected_sha}, got {actual_sha}"
        )
    if db_path.exists() and db_path.stat().st_size > 0 and not assume_yes:
        raise PermissionError(
            f"refusing to overwrite existing {db_path} without --yes"
        )
    # Validate backup integrity before touching the target file.
    check = _connect(backup, readonly=True)
    try:
        integrity = str(check.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        check.close()
    if integrity != "ok":
        raise ValueError(f"backup failed integrity_check: {integrity}")
    if db_path.exists() and db_path.stat().st_size > 0:
        _assert_db_not_in_use(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        stale = Path(f"{db_path}{suffix}")
        if stale.exists():
            stale.unlink()
    fd, tmp_name = tempfile.mkstemp(
        prefix=".restore-turn-proj-", suffix=".db", dir=db_path.parent
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(backup, tmp_path)
        os.replace(tmp_path, db_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    for suffix in ("-wal", "-shm"):
        stale = Path(f"{db_path}{suffix}")
        if stale.exists():
            stale.unlink()
    return {
        "ok": True,
        "restored_to": str(db_path),
        "backup": str(backup),
        "sha256": actual_sha,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="SQLite DB path")
    parser.add_argument("--thread-key", default=None, help="Restrict to one thread")
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--sample", type=int, default=0, help="Sample N threads on verify")
    parser.add_argument("--restore", type=Path, default=None, help="Backup file to restore")
    parser.add_argument("--yes", action="store_true", help="Confirm overwrite on --restore")
    parser.add_argument("--rebuild", action="store_true", help="Clear derived projections")
    args = parser.parse_args(argv)

    if args.restore is not None:
        try:
            result = _restore(args.db, args.restore, assume_yes=bool(args.yes))
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.verify:
        result = _verify(
            args.db, thread_key=args.thread_key, sample=int(args.sample)
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.rebuild:
        result = _rebuild_empty(args.db, thread_key=args.thread_key)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if not args.db.is_file():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 2
    manifest: dict[str, Any] | None = None
    if not args.no_backup:
        manifest = _create_backup(args.db, args.backup_dir)
        print(
            f"[backup] {manifest['backup_db']} "
            f"({manifest['size_bytes']} bytes, sha256={manifest['sha256'][:16]}…)",
            flush=True,
        )
    summary = _backfill(
        args.db, thread_key=args.thread_key, batch_size=int(args.batch_size)
    )
    summary["backup"] = manifest
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
