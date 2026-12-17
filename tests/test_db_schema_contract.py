"""Byte-for-byte fresh sqlite_master contract and user_version migration path."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION

# Originally captured on origin/main (5e5ff05) before splitting db_migrations.py
# / watch_store.py out of db.py; refreshed on 186895c3 (#127 added
# ingress_events.actor_id/is_owner and dreamed_sessions via additive ALTER in
# init_or_migrate, keeping user_version=18). Refreshed for PR #116 (v19 adds
# dreaming_runs, task_approvals, attachments_meta, and usage_stats lineage).
# Refreshed for v20 (turn_projections, threads.epoch, partial indexes).
# Refreshed for v21 (tasks.rev / watermarks / delete log migration for draft v20,
# and view-columns-only WHEN guard on tasks_rev_au).
# Intentional schema changes must regenerate this digest deliberately.
_FRESH_SCHEMA_SHA256 = (
    "94807d1c7f609d1d7f502d8391f230d88de0d06740ebc2db502740c0cddaf166"
)


def _schema_dump(ledger: NikaLedger) -> tuple[int, str]:
    def _read(conn: sqlite3.Connection) -> tuple[int, str]:
        rows = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        canon = json.dumps(
            {"user_version": ver, "objects": [tuple(r) for r in rows]},
            ensure_ascii=False,
            sort_keys=True,
        )
        return ver, canon

    return _read(ledger._conn)


async def test_fresh_db_sqlite_master_matches_pre_split_contract(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "fresh.db")
    try:
        ver, canon = _schema_dump(ledger)
        assert ver == SCHEMA_VERSION
        digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        assert digest == _FRESH_SCHEMA_SHA256, (
            "sqlite_master changed; expected "
            f"{_FRESH_SCHEMA_SHA256}, got {digest}\n{canon}"
        )
    finally:
        await ledger.close()


async def test_user_version_migration_paths_reach_current_schema(
    tmp_path: Path,
) -> None:
    # Empty legacy database at schema version zero.
    empty_file = tmp_path / "v0.db"
    raw = sqlite3.connect(empty_file)
    raw.execute("PRAGMA user_version = 0")
    raw.commit()
    raw.close()
    ledger0 = NikaLedger(empty_file)
    try:
        ver0, _ = _schema_dump(ledger0)
        assert ver0 == SCHEMA_VERSION
        fresh_schema = {
            tbl: {
                (r[1], r[2], r[4])
                for r in ledger0._conn.execute(
                    f"PRAGMA table_info({tbl})"
                ).fetchall()
            }
            for tbl in (
                "tasks",
                "control_receipts",
                "watches",
                "local_jobs",
                "ingress_events",
                "dreamed_sessions",
            )
        }
    finally:
        await ledger0.close()

    # Upgrade from schema version 14 (pre-control_receipts / stop_reason).
    v14_file = tmp_path / "v14.db"
    seed = NikaLedger(v14_file)
    await seed.close()
    raw = sqlite3.connect(v14_file)
    raw.execute("ALTER TABLE tasks DROP COLUMN stop_reason")
    raw.execute("ALTER TABLE tasks DROP COLUMN granted_approval_scope")
    raw.execute("DROP TABLE control_receipts")
    raw.execute("PRAGMA user_version = 14")
    raw.commit()
    raw.close()

    ledger14 = NikaLedger(v14_file)
    try:
        ver14, _ = _schema_dump(ledger14)
        assert ver14 == SCHEMA_VERSION
        for tbl, fresh_cols in fresh_schema.items():
            migrated_cols = {
                (r[1], r[2], r[4])
                for r in ledger14._conn.execute(
                    f"PRAGMA table_info({tbl})"
                ).fetchall()
            }
            assert migrated_cols == fresh_cols, tbl
    finally:
        await ledger14.close()


async def test_v19_to_v20_migration_backfills_epoch_and_projects_table(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "v19.db"
    seed = NikaLedger(db_file)
    await seed.close()
    raw = sqlite3.connect(db_file)
    raw.row_factory = sqlite3.Row
    raw.execute("DROP TRIGGER threads_epoch_init")
    raw.execute("DROP TRIGGER tasks_rev_ai")
    raw.execute("DROP TRIGGER tasks_rev_au")
    raw.execute("DROP TRIGGER tasks_rev_ad")
    raw.execute("DROP TABLE thread_task_watermarks")
    raw.execute("DROP TABLE task_delete_log")
    raw.execute("DROP INDEX IF EXISTS tasks_thread_rev_idx")
    raw.execute("ALTER TABLE tasks DROP COLUMN rev")
    raw.execute("ALTER TABLE threads DROP COLUMN epoch")
    raw.execute("DROP TABLE turn_projections")
    raw.execute("DROP INDEX IF EXISTS turn_projections_tail_idx")
    raw.execute("DROP INDEX IF EXISTS output_events_task_started_idx")
    raw.execute("DROP INDEX IF EXISTS tasks_thread_open_idx")
    raw.execute(
        "INSERT INTO threads(thread_key, source, updated_at) "
        "VALUES ('web:v19', 'web', '2026-01-01T00:00:00Z')"
    )
    raw.execute("PRAGMA user_version = 19")
    raw.commit()
    raw.close()

    migrated = NikaLedger(db_file)
    try:
        ver, canon = _schema_dump(migrated)
        assert ver == SCHEMA_VERSION
        fresh = NikaLedger(tmp_path / "fresh20.db")
        _, fresh_canon = _schema_dump(fresh)
        assert {
            (r[1], r[2], r[4])
            for r in migrated._conn.execute("PRAGMA table_info(threads)")
        } == {
            (r[1], r[2], r[4])
            for r in fresh._conn.execute("PRAGMA table_info(threads)")
        }
        mig_objs = {o[1]: o[3] for o in json.loads(canon)["objects"] if o[0] != "table"}
        fresh_objs = {o[1]: o[3] for o in json.loads(fresh_canon)["objects"] if o[0] != "table"}
        assert mig_objs == fresh_objs
        await fresh.close()
        await fresh.close()
        th = await migrated.get_thread("web:v19")
        assert th is not None and th.epoch.startswith("1:") and len(th.epoch) == 34
        await migrated.ensure_thread("web:new20", "web")
        th_new = await migrated.get_thread("web:new20")
        assert th_new is not None and th_new.epoch.startswith("1:") and len(th_new.epoch) == 34
        assert th_new.epoch != th.epoch
    finally:
        await migrated.close()
