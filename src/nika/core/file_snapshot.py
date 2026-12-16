"""Content-addressed file blobs and conflict-aware restore planning."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal

RestoreDecision = Literal["noop", "conflict", "write"]


def sha256_bytes(data: bytes | None) -> str:
    """Return hex sha256 of data, or '' when the file did not exist."""
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def read_file_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def put_blob(conn: sqlite3.Connection, data: bytes | None) -> str:
    """Insert file bytes into checkpoint_blobs if present; return its sha256."""
    digest = sha256_bytes(data)
    if data is not None:
        conn.execute(
            "INSERT OR IGNORE INTO checkpoint_blobs(sha256, data) VALUES (?, ?)",
            (digest, data),
        )
    return digest


def load_blobs(
    conn: sqlite3.Connection, shas: Iterable[str]
) -> dict[str, bytes]:
    """Fetch existing checkpoint_blobs for the given non-empty sha256 set."""
    blobs: dict[str, bytes] = {}
    for sha in sorted({s for s in shas if s}):
        row = conn.execute(
            "SELECT data FROM checkpoint_blobs WHERE sha256 = ?", (sha,)
        ).fetchone()
        if row is not None:
            blobs[sha] = bytes(row["data"])
    return blobs


def decide_restore(
    current: bytes | None,
    target: bytes | None,
    expected_after_hash: str | None = None,
) -> RestoreDecision:
    """Decide whether restoring target is a no-op, conflict, or safe write.

    expected_after_hash=None skips the post-edit check; '' requires the file
    to be absent on disk.
    """
    if sha256_bytes(current) == sha256_bytes(target):
        return "noop"
    if (
        expected_after_hash is not None
        and sha256_bytes(current) != expected_after_hash
    ):
        return "conflict"
    return "write"


def apply_file_plan(plan: Mapping[str, bytes | None]) -> None:
    """Write or unlink planned files, creating parent directories as needed."""
    for raw_path, data in plan.items():
        p = Path(raw_path)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)


@contextmanager
def _atomic_output(target: Path, prefix: str) -> Iterator[Path]:
    """Yield a 0o600 temp path in target.parent, then atomically replace target."""
    if target.is_symlink():
        raise PermissionError(f"Refusing symlink output target: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=prefix, suffix=".tmp", dir=target.parent
    )
    os.close(fd)
    os.chmod(tmp_str, 0o600)
    tmp_path = Path(tmp_str)
    try:
        yield tmp_path
        if target.is_symlink():
            raise PermissionError(f"Refusing symlink output target: {target}")
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
