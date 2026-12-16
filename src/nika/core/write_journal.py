"""Per-task copy-on-write backups for precise rollback on supersede cancel."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RollbackResult:
    """Files restored to pre-task state and files skipped due to external edits."""

    restored: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True)
class JournalEntry:
    """Settled per-file snapshot captured during one task."""

    path: str
    before: bytes | None
    after_hash: str


@dataclass(frozen=True)
class _FileBackup:
    original: bytes | None
    last_hash: str


def _digest(data: bytes | None) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else ""


class FileWriteJournal:
    """Capture first-touch file contents per task; restore only superseded work."""

    def __init__(self) -> None:
        self._backups: dict[str, dict[Path, _FileBackup]] = {}

    def capture_before(self, task_id: str, target: Path) -> None:
        if not task_id:
            return
        bucket = self._backups.setdefault(task_id, {})
        if target in bucket:
            return
        original = target.read_bytes() if target.is_file() else None
        bucket[target] = _FileBackup(original=original, last_hash="")

    def record_after(
        self, task_id: str, target: Path, *, data: bytes | None = None
    ) -> None:
        bucket = self._backups.get(task_id)
        if not bucket or target not in bucket:
            return
        current = data
        if current is None:
            if not target.is_file():
                return
            current = target.read_bytes()
        prior = bucket[target]
        bucket[target] = _FileBackup(
            original=prior.original,
            last_hash=_digest(current),
        )

    def discard(self, task_id: str) -> None:
        self._backups.pop(task_id, None)

    def pop_entries(self, task_id: str) -> tuple[JournalEntry, ...]:
        """Drain settled file snapshots for archival without rolling back."""
        bucket = self._backups.pop(task_id, {})
        return tuple(
            JournalEntry(
                path=str(target),
                before=backup.original,
                after_hash=backup.last_hash,
            )
            for target, backup in bucket.items()
            if backup.last_hash
        )

    def _restore_one(self, target: Path, backup: _FileBackup) -> str:
        current = target.read_bytes() if target.is_file() else None
        if current == backup.original:
            return ""
        if _digest(current) != backup.last_hash:
            return f"conflict:{target}"
        if backup.original is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(backup.original)
        return f"restored:{target}"

    def rollback(self, task_id: str) -> RollbackResult:
        bucket = self._backups.pop(task_id, {})
        restored: list[str] = []
        conflicts: list[str] = []
        for target, backup in bucket.items():
            outcome = self._restore_one(target, backup)
            if outcome.startswith("restored:"):
                restored.append(str(target))
            elif outcome.startswith("conflict:"):
                conflicts.append(str(target))
        return RollbackResult(
            restored=tuple(restored), conflicts=tuple(conflicts)
        )
