#!/usr/bin/env python3
"""Clip oversized `search_docs` rows to the bounded index cap and resync FTS.

`search_docs.content` used to keep up to 16 384 chars per document, which put
~286 MB of tool output into `search_docs` and ~516 MB into the trigram
`search_fts_data` shadow table. The cap is now 2 048 chars (1 536 head + marker
+ 512 tail), but already-indexed rows keep their old length until they are
clipped here.

`search_docs` only has INSERT/DELETE triggers (no UPDATE trigger), so every
rewritten row must resync the external-content FTS index explicitly with the
FTS5 `delete` + `insert` commands; this script does that per batch inside one
short write transaction so a live writer is never blocked for long.

Usage:
  python scripts/prune_search_docs.py --db ~/.nika/nika.db --dry-run
  python scripts/prune_search_docs.py --db ~/.nika/nika.db --apply
  python scripts/prune_search_docs.py --db ~/.nika/nika.db --verify
  python scripts/prune_search_docs.py --db ~/.nika/nika.db --apply \\
      --incremental-vacuum

Flags:
  --dry-run   count over-cap docs and the bytes before/after; never writes
  --apply     rewrite over-cap docs to the cap with truncated=1 + FTS resync
  --verify    FTS5 integrity-check plus head/tail keyword spot checks
  --incremental-vacuum  reclaim free pages in PRAGMA incremental_vacuum(256)
              chunks (only effective when PRAGMA auto_vacuum == 2); may be
              combined with --apply
  --batch-size  docs rewritten per write transaction (default 200)
  --sleep       pause between batches in seconds (default 0.05)
  --sample      docs to spot-check during --verify (default 20)
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from nika.storage.search_index import (
    _DOC_HEAD_CHARS,
    _DOC_TAIL_CHARS,
    _MAX_DOC_CHARS,
    clip_doc_text,
)

_VACUUM_PAGES_PER_STEP = 256
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,64}")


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


def _connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro",
            uri=True,
            timeout=10.0,
            isolation_level=None,
        )
        conn.execute("PRAGMA query_only=ON")
    else:
        conn = sqlite3.connect(
            str(db_path), timeout=10.0, isolation_level=None
        )
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _over_cap_docs(
    conn: sqlite3.Connection, *, batch_size: int
) -> Iterator[list[tuple[int, str]]]:
    """Yield over-cap docs in doc_id order, one bounded page at a time."""
    last_id = 0
    while True:
        rows = conn.execute(
            "SELECT doc_id, content FROM search_docs "
            "WHERE doc_id > ? AND length(content) > ? "
            "ORDER BY doc_id LIMIT ?",
            (last_id, _MAX_DOC_CHARS, batch_size),
        ).fetchall()
        if not rows:
            return
        page = [(int(r[0]), str(r[1])) for r in rows]
        last_id = page[-1][0]
        yield page


def _totals(conn: sqlite3.Connection) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0) FROM search_docs"
    ).fetchone()
    return int(row[0]), int(row[1])


def _dry_run(db_path: Path, *, batch_size: int) -> dict[str, Any]:
    conn = _connect(db_path, readonly=True)
    docs = 0
    chars_before = 0
    chars_after = 0
    try:
        total_docs, total_chars = _totals(conn)
        for page in _over_cap_docs(conn, batch_size=batch_size):
            for _doc_id, content in page:
                clipped, _flag = clip_doc_text(content)
                docs += 1
                chars_before += len(content)
                chars_after += len(clipped)
    finally:
        conn.close()
    return {
        "mode": "dry-run",
        "db": str(db_path),
        "max_doc_chars": _MAX_DOC_CHARS,
        "total_docs": total_docs,
        "total_chars": total_chars,
        "over_cap_docs": docs,
        "over_cap_chars": chars_before,
        "over_cap_chars_after": chars_after,
        "chars_saved": chars_before - chars_after,
        "total_chars_after_estimate": total_chars - (chars_before - chars_after),
    }


def _resync_fts_row(
    conn: sqlite3.Connection, doc_id: int, old: str, new: str
) -> None:
    """Replace one external-content FTS row (no UPDATE trigger exists)."""
    conn.execute(
        "INSERT INTO search_fts(search_fts, rowid, content) "
        "VALUES ('delete', ?, ?)",
        (doc_id, old),
    )
    conn.execute(
        "INSERT INTO search_fts(rowid, content) VALUES (?, ?)", (doc_id, new)
    )


def _apply(
    db_path: Path,
    *,
    batch_size: int,
    sleep_s: float,
) -> dict[str, Any]:
    conn = _connect(db_path)
    t0 = time.perf_counter()
    docs = 0
    batches = 0
    chars_saved = 0
    try:
        for page in _over_cap_docs(conn, batch_size=batch_size):
            prepared: list[tuple[int, str, str]] = []
            for doc_id, content in page:
                clipped, truncated = clip_doc_text(content)
                if not truncated or clipped == content:
                    continue
                prepared.append((doc_id, content, clipped))
            if not prepared:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                for doc_id, old, new in prepared:
                    _resync_fts_row(conn, doc_id, old, new)
                    conn.execute(
                        "UPDATE search_docs SET content = ?, truncated = 1 "
                        "WHERE doc_id = ?",
                        (new, doc_id),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            batches += 1
            docs += len(prepared)
            chars_saved += sum(len(o) - len(n) for _i, o, n in prepared)
            if batches % 10 == 0:
                print(
                    f"[prune] {batches} batches, {docs} docs rewritten",
                    file=sys.stderr,
                    flush=True,
                )
            if sleep_s > 0:
                time.sleep(sleep_s)
    finally:
        conn.close()
    return {
        "mode": "apply",
        "db": str(db_path),
        "max_doc_chars": _MAX_DOC_CHARS,
        "docs_rewritten": docs,
        "batches": batches,
        "chars_saved": chars_saved,
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }


def _sample_doc_ids(
    conn: sqlite3.Connection, *, sample: int, seed: int
) -> list[int]:
    bounds = conn.execute(
        "SELECT MIN(doc_id), MAX(doc_id) FROM search_docs"
    ).fetchone()
    if bounds is None or bounds[0] is None:
        return []
    low, high = int(bounds[0]), int(bounds[1])
    if high - low + 1 <= sample:
        ids = range(low, high + 1)
        return list(ids)
    rng = random.Random(seed)
    return sorted(rng.sample(range(low, high + 1), sample))


def _probe_tokens(content: str) -> tuple[list[str], list[str]]:
    head = content[:_DOC_HEAD_CHARS]
    tail = content[-_DOC_TAIL_CHARS:]
    return _TOKEN_RE.findall(head), _TOKEN_RE.findall(tail)


def _verify(
    db_path: Path, *, sample: int, seed: int, skip_integrity: bool
) -> dict[str, Any]:
    # FTS5 `integrity-check` is spelled as an INSERT, which `query_only`
    # rejects; the connection stays otherwise read-only (SELECTs + that
    # read-only command, never inside a transaction).
    conn = _connect(db_path)
    report: dict[str, Any] = {
        "mode": "verify",
        "db": str(db_path),
        "max_doc_chars": _MAX_DOC_CHARS,
        "ok": True,
        "errors": [],
    }
    try:
        over_cap = int(
            conn.execute(
                "SELECT COUNT(*) FROM search_docs WHERE length(content) > ?",
                (_MAX_DOC_CHARS,),
            ).fetchone()[0]
        )
        report["over_cap_docs"] = over_cap
        report["truncated_docs"] = int(
            conn.execute(
                "SELECT COUNT(*) FROM search_docs WHERE truncated = 1"
            ).fetchone()[0]
        )
        if over_cap:
            report["ok"] = False
            report["errors"].append(f"{over_cap} docs still above cap")
        if not skip_integrity:
            try:
                conn.execute(
                    "INSERT INTO search_fts(search_fts) "
                    "VALUES ('integrity-check')"
                )
                report["integrity_check"] = "ok"
            except sqlite3.DatabaseError as exc:
                report["integrity_check"] = f"failed: {exc}"
                report["ok"] = False
                report["errors"].append(f"fts integrity-check: {exc}")
        checked = 0
        head_hits = 0
        tail_hits = 0
        for doc_id in _sample_doc_ids(conn, sample=sample, seed=seed):
            row = conn.execute(
                "SELECT content, truncated FROM search_docs WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            if row is None:
                continue
            content = str(row[0])
            if len(content) > _MAX_DOC_CHARS:
                continue
            head_tokens, tail_tokens = _probe_tokens(content)
            if not head_tokens or not tail_tokens:
                continue
            checked += 1
            if _fts_match(conn, doc_id, head_tokens[-1]):
                head_hits += 1
            else:
                report["ok"] = False
                report["errors"].append(
                    f"doc {doc_id}: head token not searchable"
                )
            if _fts_match(conn, doc_id, tail_tokens[0]):
                tail_hits += 1
            else:
                report["ok"] = False
                report["errors"].append(
                    f"doc {doc_id}: tail token not searchable"
                )
        report["sampled_docs"] = checked
        report["head_hits"] = head_hits
        report["tail_hits"] = tail_hits
    finally:
        conn.close()
    report["errors"] = report["errors"][:20]
    return report


def _fts_match(conn: sqlite3.Connection, doc_id: int, token: str) -> bool:
    quoted = '"' + token.replace('"', '""') + '"'
    row = conn.execute(
        "SELECT 1 FROM search_fts WHERE search_fts MATCH ? AND rowid = ?",
        (quoted, doc_id),
    ).fetchone()
    return row is not None


def _incremental_vacuum(
    db_path: Path,
    *,
    pages: int = _VACUUM_PAGES_PER_STEP,
    max_steps: int = 2000,
    sleep_s: float = 0.0,
) -> dict[str, Any]:
    conn = _connect(db_path)
    size_before = db_path.stat().st_size
    try:
        mode = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        if mode != 2:
            return {
                "mode": "incremental-vacuum",
                "db": str(db_path),
                "skipped": f"auto_vacuum={mode}",
                "note": "incremental_vacuum needs PRAGMA auto_vacuum=2",
            }
        freelist_before = int(
            conn.execute("PRAGMA freelist_count").fetchone()[0]
        )
        steps = 0
        while steps < max_steps:
            free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
            if free <= 0:
                break
            conn.execute(f"PRAGMA incremental_vacuum({pages})")
            steps += 1
            if sleep_s > 0:
                time.sleep(sleep_s)
        freelist_after = int(
            conn.execute("PRAGMA freelist_count").fetchone()[0]
        )
    finally:
        conn.close()
    return {
        "mode": "incremental-vacuum",
        "db": str(db_path),
        "pages_per_step": pages,
        "steps": steps,
        "freelist_pages_before": freelist_before,
        "freelist_pages_after": freelist_after,
        "size_bytes_before": size_before,
        "size_bytes_after": db_path.stat().st_size,
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=None, help="SQLite DB path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--incremental-vacuum", action="store_true")
    parser.add_argument("--skip-integrity-check", action="store_true")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--sleep", type=float, default=0.05)
    parser.add_argument("--sample", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args(argv)


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    db_path = (args.db or default_db_path()).expanduser()
    if not db_path.is_file():
        print(f"error: database not found: {db_path}", file=sys.stderr)
        return 2
    others = args.apply or args.verify or args.incremental_vacuum
    if (args.dry_run and others) or (
        args.verify and (args.apply or args.incremental_vacuum)
    ):
        print(
            "error: --dry-run/--verify cannot be combined with other modes",
            file=sys.stderr,
        )
        return 2
    if not (args.dry_run or args.apply or args.verify or args.incremental_vacuum):
        print(
            "error: pass one of --dry-run/--apply/--verify/--incremental-vacuum",
            file=sys.stderr,
        )
        return 2
    if args.dry_run:
        _print(_dry_run(db_path, batch_size=max(1, args.batch_size)))
        return 0
    if args.verify:
        report = _verify(
            db_path,
            sample=max(0, args.sample),
            seed=args.seed,
            skip_integrity=bool(args.skip_integrity_check),
        )
        _print(report)
        return 0 if report["ok"] else 1
    results: list[dict[str, Any]] = []
    if args.apply:
        results.append(
            _apply(
                db_path,
                batch_size=max(1, args.batch_size),
                sleep_s=max(0.0, args.sleep),
            )
        )
    if args.incremental_vacuum:
        results.append(
            _incremental_vacuum(db_path, sleep_s=max(0.0, args.sleep))
        )
    _print(results[0] if len(results) == 1 else {"results": results})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
