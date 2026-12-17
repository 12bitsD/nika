#!/usr/bin/env python3
"""Prune expired Nika ``output_events`` rows for inactive threads.

Active sessions are never touched: rows are only removed for threads with no
active/non-terminal task whose ``updated_at`` predates the retention cutoff.
Use ``--dry-run`` to inspect the eligible row count, and ``--archive-dir`` to
stream removed rows to a gzip JSONL file before deletion.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from nika.config import DEFAULT_OUTPUT_EVENTS_RETENTION_DAYS
from nika.storage.db import NikaLedger


def default_db_path() -> Path:
    """Resolve the ledger DB: NIKA_DB_PATH, then NIKA_HOME or ~/.nika."""
    explicit = os.environ.get("NIKA_DB_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = Path(os.environ.get("NIKA_HOME", "~/.nika")).expanduser()
    for name in ("nika.db", "nika.storage.db"):
        candidate = home / name
        if candidate.is_file():
            return candidate
    return home / "nika.db"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prune expired output_events of inactive Nika threads"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help=(
            "Path to the Nika ledger DB (default: $NIKA_DB_PATH, else "
            "$NIKA_HOME or ~/.nika with nika.db / nika.storage.db)"
        ),
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=DEFAULT_OUTPUT_EVENTS_RETENTION_DAYS,
        help="Keep output_events newer than this many days (0 disables)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report eligible rows without deleting or archiving",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=None,
        help="Write removed rows to <dir>/output_events-<UTC>.jsonl.gz",
    )
    parser.add_argument("--batch-size", type=int, default=5_000)
    parser.add_argument("--max-batches", type=int, default=200)
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help=(
            "Run VACUUM after pruning to shrink the main DB file (needs "
            "roughly 2x free disk space and blocks writers; not part of "
            "hourly maintenance)"
        ),
    )
    return parser.parse_args(argv)


def _vacuum(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("VACUUM")
    finally:
        conn.close()


async def _run(args: argparse.Namespace) -> int:
    db_path = (args.db or default_db_path()).expanduser()
    if not db_path.is_file():
        print(f"error: database not found: {db_path}", file=sys.stderr)
        return 1
    archive_path: Path | None = None
    if args.archive_dir is not None and not args.dry_run:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        archive_path = (
            args.archive_dir.expanduser()
            / f"output_events-{stamp}.jsonl.gz"
        )
    ledger = NikaLedger(db_path)
    try:
        report = await ledger.prune_output_events(
            retention_days=args.retention_days,
            batch_size=max(1, args.batch_size),
            max_batches=max(1, args.max_batches),
            dry_run=args.dry_run,
            archive_path=archive_path,
        )
    finally:
        await ledger.close()
    vacuum_note = ""
    if args.vacuum and not report.dry_run:
        print(
            "vacuum: rewriting the database file (needs 2x disk space)",
            file=sys.stderr,
        )
        await asyncio.to_thread(_vacuum, db_path)
        vacuum_note = " vacuum=ok"
    if report.dry_run:
        print(
            f"dry-run: eligible={report.deleted} "
            f"threads={len(report.threads)} cutoff={report.cutoff} "
            f"db={db_path}"
        )
    else:
        archive_note = (
            f" archive={archive_path}" if archive_path is not None else ""
        )
        print(
            f"deleted={report.deleted} archived={report.archived} "
            f"threads={len(report.threads)} truncated={report.truncated} "
            f"cutoff={report.cutoff} db={db_path}"
            f"{archive_note}{vacuum_note}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
