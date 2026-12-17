"""WAL governance, synchronous=NORMAL recovery, and output_events retention."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nika.config import RuntimePathsConfig
from nika.storage import db as db_mod
from nika.storage.db import NikaLedger

_REPO_ROOT = Path(__file__).resolve().parents[1]
_OLD = (datetime.now(UTC) - timedelta(days=30)).strftime(
    "%Y-%m-%dT%H:%M:%S.%fZ"
)


def _wal_path(db: Path) -> Path:
    return Path(f"{db}-wal")


def _wal_size(db: Path) -> int:
    wal = _wal_path(db)
    return wal.stat().st_size if wal.exists() else 0


def _move_db_files(db: Path, dest: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        src = f"{db}{suffix}"
        if os.path.exists(src):
            os.replace(src, dest / f"nika.db{suffix}")


def _copy_db_files(db: Path, dest: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        src = f"{db}{suffix}"
        if os.path.exists(src):
            shutil.copy2(src, dest / f"nika.db{suffix}")


def _seed_thread(
    ledger: NikaLedger,
    key: str,
    *,
    task_status: str = "done",
    updated_at: str | None = None,
    active_task: bool = False,
) -> None:
    now = updated_at or datetime.now(UTC).isoformat()
    task_id = f"task_{key}"
    active = task_id if active_task else None

    with ledger._write_tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO threads("
            "thread_key, source, active_task_id, updated_at) "
            "VALUES (?, 'web', ?, ?)",
            (key, active, now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO tasks("
            "task_id, session_id, thread_key, kind, specialist, depth, "
            "status, prompt, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ingress', 'main', 0, ?, 'seed', ?, ?)",
            (task_id, f"sess_{key}", key, task_status, now, now),
        )


async def _append_events(
    ledger: NikaLedger, key: str, count: int, *, payload_bytes: int = 16
) -> int:
    await ledger.append_output_events_batch(
        thread_key=key,
        task_id=f"task_{key}",
        session_id=f"sess_{key}",
        specialist="main",
        items=[
            (
                "step",
                {"i": i, "pad": "x" * payload_bytes},
            )
            for i in range(count)
        ],
    )
    row = ledger._conn.execute(
        "SELECT COUNT(*) FROM output_events WHERE thread_key = ?", (key,)
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _backdate_events(ledger: NikaLedger, key: str, when: str) -> None:
    with ledger._write_tx() as conn:
        conn.execute(
            "UPDATE output_events SET created_at = ? WHERE thread_key = ?",
            (when, key),
        )
        conn.execute(
            "UPDATE threads SET updated_at = ? WHERE thread_key = ?",
            (when, key),
        )


async def test_main_connection_runs_wal_normal_durability(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    try:
        mode = ledger._conn.execute("PRAGMA journal_mode").fetchone()
        sync = ledger._conn.execute("PRAGMA synchronous").fetchone()
        assert mode is not None and str(mode[0]).lower() == "wal"
        # 1 == NORMAL: durable across process crashes, tail frames may be lost
        # on host power loss only (event capture is replayable).
        assert sync is not None and int(sync[0]) == 1
    finally:
        await ledger.close()


async def test_checkpoint_wal_truncates_frames_and_reports_counts(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    try:
        _seed_thread(ledger, "web:wal")
        await _append_events(ledger, "web:wal", 200, payload_bytes=2048)
        assert _wal_size(db) > 0
        busy, log_frames, done_frames = await ledger.checkpoint_wal(
            mode="PASSIVE"
        )
        assert busy == 0
        assert log_frames > 0 and done_frames == log_frames
        busy, _, _ = await ledger.checkpoint_wal(mode="TRUNCATE")
        assert busy == 0
        assert _wal_size(db) <= 4096
        again = await ledger.checkpoint_wal(mode="PASSIVE")
        assert again == (0, 0, 0)
        with pytest.raises(ValueError):
            await ledger.checkpoint_wal(mode="VACUUM")
    finally:
        await ledger.close()


async def test_sqlite_autocheckpoint_bounds_wal_without_readers(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    try:
        pages = ledger._conn.execute(
            "PRAGMA wal_autocheckpoint"
        ).fetchone()
        assert pages is not None and int(pages[0]) == db_mod.WAL_AUTOCHECKPOINT_PAGES
        _seed_thread(ledger, "web:periodic")
        for _ in range(12):
            await _append_events(
                ledger, "web:periodic", 8, payload_bytes=4096
            )
        # The writer must not run checkpoints inside its own lock; SQLite's
        # autocheckpoint keeps the WAL bounded on COMMIT instead.
        busy, log_frames, done_frames = await ledger.checkpoint_wal(
            mode="PASSIVE"
        )
        assert busy == 0
        assert log_frames == done_frames
        assert log_frames <= db_mod.WAL_AUTOCHECKPOINT_PAGES * 2
    finally:
        await ledger.close()


async def test_readers_do_not_pin_wal_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    try:
        _seed_thread(ledger, "web:readers")
        await _append_events(ledger, "web:readers", 40, payload_bytes=256)

        async def _reader() -> None:
            for _ in range(15):
                seq, _ = await ledger.read_snapshot(
                    lambda conn, seq: conn.execute(
                        "SELECT COUNT(*) FROM output_events"
                    ).fetchone()[0]
                )
                assert seq >= 0

        async def _writer() -> None:
            for _ in range(15):
                await _append_events(ledger, "web:readers", 4)

        await asyncio.gather(_reader(), _writer(), _reader())
        assert all(not conn.in_transaction for conn in ledger._read_conns)
        busy, log_frames, done_frames = await ledger.checkpoint_wal(
            mode="TRUNCATE"
        )
        assert busy == 0, "a read connection still holds a WAL snapshot"
        assert log_frames == done_frames
        assert _wal_size(db) <= 4096
    finally:
        await ledger.close()


async def test_wal_replay_survives_crash_without_checkpoint(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    try:
        _seed_thread(ledger, "web:crash")
        await _append_events(ledger, "web:crash", 25, payload_bytes=64)
        assert _wal_size(db) > 0, "test needs uncheckpointed WAL frames"
        crash_dir = tmp_path / "crash"
        crash_dir.mkdir()
        await asyncio.to_thread(_copy_db_files, db, crash_dir)
    finally:
        # Simulate process death: no close(), connections dropped.
        for reader in list(ledger._read_conns):
            reader.close()
        ledger._conn.close()

    recovered = NikaLedger(crash_dir / "nika.db")
    try:
        row = recovered._conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()
        assert row is not None and str(row[0]) == "ok"
        events = await recovered.list_output_events("web:crash")
        assert len(events) == 25
    finally:
        await recovered.close()


async def test_prune_output_events_keeps_active_sessions(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    try:
        _seed_thread(ledger, "web:active", task_status="running", active_task=True)
        _seed_thread(ledger, "web:old", task_status="done", updated_at=_OLD)
        _seed_thread(ledger, "web:fresh", task_status="done")
        for key in ("web:active", "web:old", "web:fresh"):
            await _append_events(ledger, key, 12)
        _backdate_events(ledger, "web:active", _OLD)
        _backdate_events(ledger, "web:old", _OLD)
        _backdate_events(ledger, "web:fresh", _OLD)
        with ledger._write_tx() as conn:
            conn.execute(
                "UPDATE threads SET updated_at = ? WHERE thread_key = ?",
                (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "web:fresh"),
            )

        dry = await ledger.prune_output_events(retention_days=7, dry_run=True)
        assert dry.deleted == 12 and dry.threads == ("web:old",)
        count = ledger._conn.execute(
            "SELECT COUNT(*) FROM output_events"
        ).fetchone()
        assert count is not None and int(count[0]) == 36

        report = await ledger.prune_output_events(retention_days=7)
        assert report.deleted == 12 and report.threads == ("web:old",)
        remaining = {
            str(r[0])
            for r in ledger._conn.execute(
                "SELECT DISTINCT thread_key FROM output_events"
            ).fetchall()
        }
        assert remaining == {"web:active", "web:fresh"}
        again = await ledger.prune_output_events(retention_days=7)
        assert again.deleted == 0
        assert (await ledger.prune_output_events(retention_days=0)).deleted == 0
        # Active session reads stay intact and seq keeps advancing.
        assert len(await ledger.list_output_events("web:active")) == 12
        assert len(await ledger.list_output_events("web:fresh")) == 12
        before = ledger._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM output_events"
        ).fetchone()
        await _append_events(ledger, "web:active", 1)
        after = ledger._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM output_events"
        ).fetchone()
        assert before is not None and after is not None
        assert int(after[0]) > int(before[0])
    finally:
        await ledger.close()


async def test_prune_output_events_archives_rows_before_delete(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nika.db"
    archive = tmp_path / "archive" / "output_events.jsonl.gz"
    ledger = NikaLedger(db)
    try:
        _seed_thread(ledger, "web:old", task_status="done", updated_at=_OLD)
        await _append_events(ledger, "web:old", 9, payload_bytes=32)
        _backdate_events(ledger, "web:old", _OLD)
        report = await ledger.prune_output_events(
            retention_days=7, archive_path=archive
        )
        assert report.deleted == 9 and report.archived == 9
        assert archive.exists()
        with gzip.open(archive, "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        assert len(rows) == 9
        assert {r["thread_key"] for r in rows} == {"web:old"}
        assert len({r["seq"] for r in rows}) == 9
        count = ledger._conn.execute(
            "SELECT COUNT(*) FROM output_events WHERE thread_key = 'web:old'"
        ).fetchone()
        assert count is not None and int(count[0]) == 0
    finally:
        await ledger.close()


async def test_prune_script_cli_dry_run_then_apply(tmp_path: Path) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    try:
        _seed_thread(ledger, "web:old", task_status="done", updated_at=_OLD)
        await _append_events(ledger, "web:old", 5)
        _backdate_events(ledger, "web:old", _OLD)
    finally:
        await ledger.close()

    def _run(
        *args: str, env_extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{_REPO_ROOT / 'src'}:{env.get('PYTHONPATH', '')}"
        env.pop("NIKA_DB_PATH", None)
        env.pop("NIKA_HOME", None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [
                sys.executable,
                str(_REPO_ROOT / "scripts" / "prune_output_events.py"),
                "--retention-days",
                "7",
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )

    # Default DB resolution: NIKA_DB_PATH, else NIKA_HOME / nika.db.
    via_env = _run("--dry-run", env_extra={"NIKA_DB_PATH": str(db)})
    assert via_env.returncode == 0, via_env.stderr
    assert "eligible=5" in via_env.stdout, via_env.stdout

    home = tmp_path / "envhome"
    home.mkdir()
    await asyncio.to_thread(_move_db_files, db, home)
    db = home / "nika.db"
    via_home = _run("--dry-run", env_extra={"NIKA_HOME": str(home)})
    assert via_home.returncode == 0, via_home.stderr
    assert "eligible=5" in via_home.stdout, via_home.stdout

    dry = _run("--db", str(db), "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "eligible=5" in dry.stdout, dry.stdout

    applied = _run("--db", str(db), "--vacuum")
    assert applied.returncode == 0, applied.stderr
    assert "deleted=5" in applied.stdout, applied.stdout
    assert "vacuum=ok" in applied.stdout, applied.stdout

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT COUNT(*) FROM output_events").fetchone()
        assert row is not None and int(row[0]) == 0
    finally:
        conn.close()


def test_runtime_config_exposes_output_events_retention() -> None:
    cfg = RuntimePathsConfig(
        home_dir=Path("/tmp/x"),
        db_path=Path("/tmp/x/db"),
        memory_dir=Path("/tmp/x/memory"),
        extensions_dir=Path("/tmp/x/ext"),
        attachments_dir=Path("/tmp/x/att"),
        logs_dir=Path("/tmp/x/logs"),
    )
    assert cfg.output_events_retention_days == 14


async def test_housekeeping_prunes_and_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "nika.db"
    ledger = NikaLedger(db)
    calls: list[str] = []
    real_checkpoint = ledger.checkpoint_wal

    async def _checkpoint(*, mode: str = "PASSIVE") -> tuple[int, int, int]:
        calls.append(mode)
        return await real_checkpoint(mode=mode)

    monkeypatch.setattr(ledger, "checkpoint_wal", _checkpoint)
    try:
        _seed_thread(ledger, "web:old", task_status="done", updated_at=_OLD)
        await _append_events(ledger, "web:old", 4)
        _backdate_events(ledger, "web:old", _OLD)

        from nika.config import NikaConfig
        from nika.daemon import maintenance as maint_mod

        class _NoAttachments:
            def prune_expired(self) -> int:
                return 0

        async def _no_purge(*args: object, **kwargs: object) -> list[str]:
            del args, kwargs
            return []

        cfg = NikaConfig(
            runtime=RuntimePathsConfig(
                home_dir=tmp_path,
                db_path=db,
                memory_dir=tmp_path / "memory",
                extensions_dir=tmp_path / "ext",
                attachments_dir=tmp_path / "att",
                logs_dir=tmp_path / "logs",
                output_events_retention_days=7,
            )
        )
        scheduler = maint_mod._ServeMaintenance(
            cfg=cfg,
            ledger=ledger,
            store=object(),  # type: ignore[arg-type]
            attachments=_NoAttachments(),  # type: ignore[arg-type]
            dreaming=None,
            purge_threads=_no_purge,
        )
        await scheduler.poll(now=datetime.now(UTC))
        assert "PASSIVE" in calls
        row = ledger._conn.execute(
            "SELECT COUNT(*) FROM output_events"
        ).fetchone()
        assert row is not None and int(row[0]) == 0
    finally:
        await ledger.close()
