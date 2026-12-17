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
import sys
from datetime import UTC, datetime
from pathlib import Path

from nika.config import DEFAULT_OUTPUT_EVENTS_RETENTION_DAYS
from nika.storage.db import NikaLedger

DEFAULT_DB_PATH = Path("~/.nika/nika.storage.db")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prune expired output_events of inactive Nika threads"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to nika.storage.db (default: ~/.nika/nika.storage.db)",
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
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    db_path = args.db.expanduser()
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
    if report.dry_run:
        print(
            f"dry-run: eligible={report.deleted} "
            f"threads={len(report.threads)} cutoff={report.cutoff}"
        )
    else:
        archive_note = (
            f" archive={archive_path}" if archive_path is not None else ""
        )
        print(
            f"deleted={report.deleted} archived={report.archived} "
            f"threads={len(report.threads)} truncated={report.truncated} "
            f"cutoff={report.cutoff}{archive_note}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
