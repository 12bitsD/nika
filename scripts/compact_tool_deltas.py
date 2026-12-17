#!/usr/bin/env python3
"""Compact per-token tool-argument deltas out of `output_events`.

Every streamed tool call used to persist one `kind='step'` row per token
(`payload.channel == 'tool_call'` with `args_delta`), which accounted for
~97% of all `output_events` rows. History replay (`compact_history_events`,
`TaskReplayCompactor`) and fork/rewind only ever keep the highest-`seq` row
per `(task_id, step, index)` plus the step-final `tools` snapshot, so the
remaining fragments can be dropped for terminal tasks without changing any
replayed output byte.

Usage:
  python scripts/compact_tool_deltas.py --db ~/.nika/nika.db --dry-run
  python scripts/compact_tool_deltas.py --db ~/.nika/nika.db --apply
  python scripts/compact_tool_deltas.py --db ~/.nika/nika.db --apply \
      --thread-key web:abc
  python scripts/compact_tool_deltas.py --db ~/.nika/nika.db --verify \
      --reference ~/.nika/backups/tool_deltas/nika-<stamp>.db

Flags:
  --dry-run   report candidate rows/bytes only; never writes
  --apply     delete redundant fragments (per-task transaction, self-verified)
  --verify    read-only byte comparison of history replay against --reference
  --no-backup skip the consistent SQLite online backup taken before --apply
  --backup-dir  directory for the pre-apply backup (default
                <db dir>/backups/tool_deltas)

`--apply` runs an online backup first (unless `--no-backup`) and verifies
every compacted task inside its own transaction: the compacted replay is
compared byte-for-byte with the pre-delete replay, and any mismatch rolls
that task back. Non-terminal tasks are never touched, so live turns keep
their streaming frames.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.contracts import TASK_TERMINAL_STATUSES
from nika.core.event_wire import _event_wire_dict
from nika.runtime.history_view import compact_history_events
from nika.storage.ledger_records import _row_to_output

_TERMINAL_IN = ", ".join(
    f"'{s.value}'" for s in sorted(TASK_TERMINAL_STATUSES)
)
_DELETE_BATCH = 500


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro",
            uri=True,
            timeout=5.0,
            isolation_level=None,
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
    target_dir = backup_dir or (db_path.parent / "backups" / "tool_deltas")
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_path = target_dir / f"{db_path.stem}-{stamp}-{os.getpid()}.db"
    src = _connect(db_path, readonly=True)
    try:
        dst = sqlite3.connect(str(backup_path))
        try:
            dst.execute("PRAGMA journal_mode=DELETE")
            src.backup(dst, pages=4096)
        finally:
            dst.close()
    finally:
        src.close()
    manifest = {
        "created_at": stamp,
        "source_db": str(db_path),
        "backup_db": str(backup_path),
        "size_bytes": backup_path.stat().st_size,
        "sha256": _sha256_file(backup_path),
    }
    backup_path.with_suffix(".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _terminal_tasks(
    reader: sqlite3.Connection, thread_key: str | None
) -> list[tuple[str, str]]:
    if thread_key:
        rows = reader.execute(
            "SELECT thread_key, task_id FROM tasks "
            f"WHERE thread_key = ? AND status IN ({_TERMINAL_IN}) "
            "ORDER BY created_at ASC, rowid ASC",
            (thread_key,),
        ).fetchall()
    else:
        rows = reader.execute(
            "SELECT thread_key, task_id FROM tasks "
            f"WHERE status IN ({_TERMINAL_IN}) "
            "ORDER BY thread_key ASC, created_at ASC, rowid ASC"
        ).fetchall()
    return [(str(r["thread_key"]), str(r["task_id"])) for r in rows]


def _iter_task_events(
    reader: sqlite3.Connection, thread_key: str, task_id: str
) -> Iterator[sqlite3.Row]:
    # thread_key prefix keeps the (thread_key, task_id, seq) index in play.
    cur = reader.execute(
        "SELECT seq, thread_key, task_id, session_id, specialist, kind, "
        "payload_json, created_at FROM output_events "
        "WHERE thread_key = ? AND task_id = ? ORDER BY seq ASC",
        (thread_key, task_id),
    )
    yield from cur


def _is_tool_fragment(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("channel") == "tool_call"
        and not payload.get("tools")
    )


def _replay_bytes(
    rows: Sequence[sqlite3.Row], task_id: str
) -> str:
    events = [_row_to_output(r) for r in rows]
    compacted = compact_history_events(
        events, kept_task_ids=frozenset({task_id})
    )
    return json.dumps(
        [_event_wire_dict(e) for e in compacted], ensure_ascii=False
    )


def _task_fragment_plan(
    rows: Sequence[sqlite3.Row],
) -> tuple[list[int], int, int, int]:
    """Return (seqs to delete, kept bytes, dropped bytes, fragment rows)."""
    latest: dict[tuple[int, int], int] = {}
    parts: list[tuple[int, int]] = []
    for row in rows:
        if str(row["kind"]) != "step":
            continue
        payload_json = str(row["payload_json"])
        payload = json.loads(payload_json)
        if not _is_tool_fragment(payload):
            continue
        seq = int(row["seq"])
        key = (int(payload.get("step") or 0), int(payload.get("index") or 0))
        if seq > latest.get(key, 0):
            latest[key] = seq
        parts.append((seq, len(payload_json.encode("utf-8"))))
    keep = set(latest.values())
    doomed: list[int] = []
    kept_bytes = 0
    dropped_bytes = 0
    for seq, size in parts:
        if seq in keep:
            kept_bytes += size
        else:
            doomed.append(seq)
            dropped_bytes += size
    return doomed, kept_bytes, dropped_bytes, len(parts)


def _delete_seqs(conn: sqlite3.Connection, seqs: Sequence[int]) -> int:
    removed = 0
    for start in range(0, len(seqs), _DELETE_BATCH):
        chunk = seqs[start : start + _DELETE_BATCH]
        conn.executemany(
            "DELETE FROM output_events WHERE seq = ?",
            [(seq,) for seq in chunk],
        )
        removed += len(chunk)
    return removed


def _dry_run(db_path: Path, *, thread_key: str | None) -> dict[str, Any]:
    reader = _connect(db_path, readonly=True)
    tasks = 0
    fragments = 0
    candidates = 0
    dropped_bytes = 0
    kept_bytes = 0
    try:
        for tk, tid in _terminal_tasks(reader, thread_key):
            rows = list(_iter_task_events(reader, tk, tid))
            doomed, kept, dropped, total = _task_fragment_plan(rows)
            tasks += 1
            fragments += total
            candidates += len(doomed)
            dropped_bytes += dropped
            kept_bytes += kept
    finally:
        reader.close()
    return {
        "mode": "dry-run",
        "db": str(db_path),
        "terminal_tasks": tasks,
        "tool_call_fragment_rows": fragments,
        "rows_to_delete": candidates,
        "rows_to_keep": fragments - candidates,
        "payload_bytes_to_delete": dropped_bytes,
        "payload_bytes_kept": kept_bytes,
    }


def _apply(
    db_path: Path,
    *,
    thread_key: str | None,
    backup: bool,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    manifest: dict[str, Any] | None = None
    if backup:
        manifest = _create_backup(db_path, backup_dir)
    writer = _connect(db_path)
    reader = _connect(db_path, readonly=True)
    t0 = time.perf_counter()
    deleted = 0
    deleted_bytes = 0
    tasks = 0
    mismatches: list[str] = []
    try:
        for tk, tid in _terminal_tasks(reader, thread_key):
            rows = list(_iter_task_events(reader, tk, tid))
            doomed, _kept, dropped, _total = _task_fragment_plan(rows)
            if not doomed:
                continue
            before = _replay_bytes(rows, tid)
            writer.execute("BEGIN IMMEDIATE")
            try:
                _delete_seqs(writer, doomed)
                after_rows = list(_iter_task_events(writer, tk, tid))
                after = _replay_bytes(after_rows, tid)
                if after != before:
                    writer.execute("ROLLBACK")
                    mismatches.append(f"{tk}/{tid}: replay bytes changed")
                    continue
                writer.execute("COMMIT")
            except BaseException:
                if writer.in_transaction:
                    writer.execute("ROLLBACK")
                raise
            tasks += 1
            deleted += len(doomed)
            deleted_bytes += dropped
            if tasks % 25 == 0:
                print(
                    f"[compact] {tasks} tasks, {deleted} rows removed",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        reader.close()
        writer.close()
    return {
        "mode": "apply",
        "db": str(db_path),
        "compacted_tasks": tasks,
        "rows_deleted": deleted,
        "payload_bytes_deleted": deleted_bytes,
        "verify_ok": not mismatches,
        "mismatches": mismatches[:20],
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "backup": manifest,
    }


def _verify(
    db_path: Path, *, reference: Path, thread_key: str | None
) -> dict[str, Any]:
    live = _connect(db_path, readonly=True)
    ref = _connect(reference, readonly=True)
    checked = 0
    mismatches: list[str] = []
    try:
        for tk, tid in _terminal_tasks(live, thread_key):
            checked += 1
            live_rows = list(_iter_task_events(live, tk, tid))
            ref_rows = list(_iter_task_events(ref, tk, tid))
            if _replay_bytes(live_rows, tid) != _replay_bytes(ref_rows, tid):
                mismatches.append(f"{tk}/{tid}: replay bytes changed")
    finally:
        live.close()
        ref.close()
    return {
        "mode": "verify",
        "db": str(db_path),
        "reference": str(reference),
        "checked_tasks": checked,
        "ok": not mismatches,
        "mismatch_count": len(mismatches),
        "errors": mismatches[:20],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="SQLite DB path")
    parser.add_argument(
        "--thread-key", default=None, help="Restrict to one thread"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--reference", type=Path, default=None)
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--backup-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.db.is_file():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 2
    modes = [bool(args.dry_run), bool(args.apply), bool(args.verify)]
    if sum(modes) != 1:
        print(
            "error: pass exactly one of --dry-run / --apply / --verify",
            file=sys.stderr,
        )
        return 2
    if args.verify:
        if args.reference is None:
            print(
                "error: --verify requires --reference <backup.db>",
                file=sys.stderr,
            )
            return 2
        if not args.reference.is_file():
            print(
                f"error: reference not found: {args.reference}",
                file=sys.stderr,
            )
            return 2
        result = _verify(
            args.db, reference=args.reference, thread_key=args.thread_key
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.dry_run:
        result = _dry_run(args.db, thread_key=args.thread_key)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    summary = _apply(
        args.db,
        thread_key=args.thread_key,
        backup=not args.no_backup,
        backup_dir=args.backup_dir,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["verify_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
