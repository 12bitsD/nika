"""Regression tests for single-transaction Watch wake across all four tables."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from nika.storage.db import NikaLedger


def _table_write(sql: str) -> str | None:
    import re

    m = re.match(
        r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO"
        r"|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)"
        r"\s+([A-Za-z_][A-Za-z0-9_]*)",
        sql,
        re.IGNORECASE,
    )
    return m.group(1).lower() if m else None


async def test_try_wake_watch_mutates_four_tables_in_single_transaction(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "watch_tx.db")
    statements: list[str] = []
    try:
        watch = await ledger.create_watch(
            owner_thread_key="web:watch_atomic",
            name="atomic-check",
            goal="verify single transaction",
            wake_spec={"interval_sec": 600},
            check_spec={"argv": ["true"]},
        )
        ledger._conn.set_trace_callback(statements.append)
        try:
            task = await ledger.try_wake_watch(
                watch.watch_id, "timer_tick", "run watch check"
            )
        finally:
            ledger._conn.set_trace_callback(None)

        assert task is not None
        begins = [i for i, s in enumerate(statements) if s == "BEGIN IMMEDIATE"]
        commits = [i for i, s in enumerate(statements) if s == "COMMIT"]
        assert len(begins) == 1 and len(commits) == 1
        tx_body = statements[begins[0] + 1 : commits[0]]
        touched = {_table_write(s) for s in tx_body} - {None}
        assert {"watches", "tasks", "ingress_events", "threads"} <= touched

        fresh = await ledger.get_watch(watch.watch_id)
        assert fresh is not None
        assert fresh.lease_task_id == task.task_id
        thread = await ledger.get_thread(f"watch:{watch.watch_id}")
        assert thread is not None and thread.active_task_id == task.task_id
    finally:
        await ledger.close()


async def test_try_wake_watch_rolls_back_all_tables_on_mid_tx_failure(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "watch_rollback.db")
    try:
        watch = await ledger.create_watch(
            owner_thread_key="web:watch_rollback",
            name="rollback-check",
            goal="verify atomic rollback",
            wake_spec={"interval_sec": 600},
            check_spec={"argv": ["true"]},
        )
        ledger._conn.execute(
            "CREATE TRIGGER fail_ingress_insert BEFORE INSERT ON ingress_events "
            "BEGIN SELECT RAISE(ABORT, 'simulated mid-tx failure'); END"
        )
        try:
            with pytest.raises(sqlite3.IntegrityError, match="simulated mid-tx"):
                await ledger.try_wake_watch(
                    watch.watch_id, "timer_tick", "run watch check"
                )
        finally:
            ledger._conn.execute("DROP TRIGGER fail_ingress_insert")

        fresh = await ledger.get_watch(watch.watch_id)
        assert fresh is not None
        assert fresh.lease_task_id is None
        assert fresh.wake_count == 0
        tasks = await ledger.list_tasks_for_thread(f"watch:{watch.watch_id}")
        assert tasks == ()
        thread = await ledger.get_thread(f"watch:{watch.watch_id}")
        assert thread is None or thread.active_task_id is None
    finally:
        await ledger.close()
