"""Regression tests for PR #165 round-2 independent review (R2-1 .. R2-7)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION
from nika.storage.turn_projection_store import (
    backfill_thread_projections_sync,
    read_incremental_sync,
    read_projected_window_sync,
    read_task_rev_sync,
)
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

_HASH = SingleUserAuth.from_plaintext("pw")._password_hash


async def _client(ledger: NikaLedger, bus: OutputEventBus) -> httpx.AsyncClient:
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=object(), allowlist=frozenset()),  # type: ignore[arg-type]
            event_bus=bus,
            auth=SingleUserAuth(password_hash=_HASH),
            ledger=ledger,
        )
    )
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    r = await c.post("/auth/login", json={"password": "pw"})
    c.cookies.set("nika_session", r.cookies["nika_session"])
    return c


async def _seed(
    ledger: NikaLedger, tk: str, text: str, idx: int, *, terminal: bool = True
) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:r2_{idx}",
            source="web",
            thread_key=tk,
            prompt=text,
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    t = dec.task
    if terminal:
        await ledger.mark_task_running(t.task_id)
    items: list[tuple[Any, dict[str, Any]]] = [
        ("task_started", {"kind": "ingress", "prompt": text})
    ]
    if terminal:
        items.append(("final", {"text": f"body-{text}"}))
    await ledger.append_output_events_batch(
        thread_key=tk,
        task_id=t.task_id,
        session_id=t.session_id,
        specialist="main",
        items=items,
    )
    if terminal:
        await ledger.settle_delivered(t.task_id, f"m_{idx}", f"summary {idx}")
    return t


async def test_r2_1_purged_thread_blocks_projection_reads_and_backfills(
    tmp_path: Path,
) -> None:
    marker = "SENSITIVE_PURGED_BODY_R2"
    ledger = NikaLedger(tmp_path / "r2_1.db")
    bus = OutputEventBus(ledger)
    tk = "web:r2_purge"
    c = await _client(ledger, bus)
    try:
        await _seed(ledger, tk, marker, 1)
        await ledger.drain_projection_tasks()
        # Stage-1 marks purged_at before Stage-2 physically deletes output_events.
        await ledger.mark_thread_purged(tk)
        r = await c.get(f"/api/threads/{tk}/history")
        assert r.status_code == 200
        data = r.json()
        assert marker not in str(data["events"])
        await ledger.drain_projection_tasks()
        rebuilt = await ledger._run_write(
            lambda conn: backfill_thread_projections_sync(
                conn, tk, only_missing=False
            )
        )
        assert rebuilt == (0, 0) or rebuilt[1] == 0
        _, win = await ledger.read_snapshot(
            lambda conn, _a: read_projected_window_sync(conn, tk, turn_limit=40)
        )
        assert win.pending == []
        assert marker not in str(win.events)

        await ledger.delete_thread_search_and_events(tk, [])
        th = await ledger.get_thread(tk)
        assert th is not None and th.purged_at is not None
    finally:
        await c.aclose()
        await ledger.close()


async def test_r2_2_draft_v20_db_upgrades_to_v21_cleanly(tmp_path: Path) -> None:
    dbp = tmp_path / "draft_v20.db"
    ledger = NikaLedger(dbp)
    tk = "web:draft20"
    try:
        await _seed(ledger, tk, "legacy", 1)
    finally:
        await ledger.close()

    # Reconstruct the earlier draft v20 layout (no tasks.rev / watermarks / triggers).
    con = sqlite3.connect(str(dbp))
    try:
        con.executescript(
            """
            DROP TRIGGER IF EXISTS tasks_rev_ai;
            DROP TRIGGER IF EXISTS tasks_rev_au;
            DROP TRIGGER IF EXISTS tasks_rev_ad;
            DROP INDEX IF EXISTS tasks_thread_rev_idx;
            DROP TABLE IF EXISTS thread_task_watermarks;
            DROP TABLE IF EXISTS task_delete_log;
            ALTER TABLE tasks DROP COLUMN rev;
            UPDATE threads SET epoch = 'unversioned-uuid';
            PRAGMA user_version = 20;
            """
        )
        con.commit()
    finally:
        con.close()

    assert SCHEMA_VERSION >= 21
    reopened = NikaLedger(dbp)
    try:
        ver = int(reopened._conn.execute("PRAGMA user_version").fetchone()[0])
        assert ver == SCHEMA_VERSION
        cols = {
            str(r[1]) for r in reopened._conn.execute("PRAGMA table_info(tasks)")
        }
        assert "rev" in cols
        th = await reopened.get_thread(tk)
        assert th is not None and ":" in th.epoch
        rev0 = reopened._conn.execute(
            "SELECT rev FROM thread_task_watermarks WHERE thread_key = ?", (tk,)
        ).fetchone()
        assert rev0 is not None
    finally:
        await reopened.close()


async def test_r2_3_metadata_only_updates_do_not_bump_rev_or_duplicate_replace_events(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "r2_3.db")
    tk = "web:r2_rev"
    try:
        tasks = [await _seed(ledger, tk, f"q{i}", i) for i in range(3)]
        await ledger.drain_projection_tasks()
        _, snap = await ledger.read_snapshot(
            lambda conn, _a: (
                read_task_rev_sync(conn, tk),
                int(
                    conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM output_events WHERE thread_key = ?",
                        (tk,),
                    ).fetchone()[0]
                ),
            )
        )
        rev0, seq0 = snap

        def _noise(conn: sqlite3.Connection) -> None:
            conn.execute("UPDATE tasks SET plan_taint = 0 WHERE thread_key = ?", (tk,))
            conn.execute(
                "UPDATE tasks SET granted_approval_scope = '' WHERE thread_key = ?",
                (tk,),
            )
            conn.execute(
                "UPDATE tasks SET reply_delivered_at = '2026-01-01T00:00:00Z' WHERE thread_key = ?",
                (tk,),
            )

        await ledger._run_write(_noise)
        rev_after_noise = await ledger._read_fast(lambda conn: read_task_rev_sync(conn, tk))
        assert rev_after_noise == rev0, "metadata-only batch UPDATE must not bump task_rev"

        # A status change on an already-terminal task with NO new events should
        # refresh turn metadata without shipping full replace_events.
        def _status_flip(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET status = 'failed', summary = 'queue_deleted', "
                "updated_at = '2099-01-01T00:00:00Z' WHERE task_id = ?",
                (tasks[0].task_id,),
            )

        await ledger._run_write(_status_flip)
        inc = await ledger._read_fast(
            lambda conn: read_incremental_sync(
                conn, tk, since_seq=seq0, since_task_rev=rev0
            )
        )
        assert [t["task_id"] for t in inc.turns] == [tasks[0].task_id]
        assert inc.replace_events == {}, "terminal metadata-only change must skip replace_events"
        assert all(int(e["seq"]) > seq0 for e in inc.events)

        # Large task-revision backlog falls back to bounded reset.
        inc_big = await ledger._read_fast(
            lambda conn: read_incremental_sync(
                conn, tk, since_seq=seq0, since_task_rev=max(0, rev0 - 1)
            )
        )
        assert not inc_big.over_budget
    finally:
        await ledger.close()


async def test_r2_4_sync_reset_includes_older_open_tasks(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "r2_4.db")
    bus = OutputEventBus(ledger)
    tk = "web:r2_reset"
    c = await _client(ledger, bus)
    try:
        for i in range(1, 46):
            await _seed(ledger, tk, f"done-{i}", i)
        old_open = await _seed(ledger, tk, "old-running", 0, terminal=False)
        await ledger.mark_task_running(old_open.task_id)
        # Place the open task at ordinal 0, older than the tail-40 window.
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET created_at = '2020-01-01T00:00:00Z' WHERE task_id = ?",
                (old_open.task_id,),
            )
        )
        r = await c.get(
            f"/api/threads/{tk}/history/sync",
            params={"thread_epoch": "stale", "since_seq": "1"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["reset"] is True
        ids = {t["task_id"] for t in data["turns"]}
        assert old_open.task_id in ids, "reset window must include older open turns"
    finally:
        await c.aclose()
        await ledger.close()


async def test_r2_5_etag_covers_execution_mode_db_epoch_and_panels(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "r2_5.db")
    bus = OutputEventBus(ledger)
    tk = "web:r2_etag"
    c = await _client(ledger, bus)
    try:
        await _seed(ledger, tk, "etag", 1)
        r1 = await c.get(f"/api/threads/{tk}/history")
        etag1 = r1.headers["etag"]
        r304 = await c.get(
            f"/api/threads/{tk}/history", headers={"If-None-Match": etag1}
        )
        assert r304.status_code == 304

        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET execution_mode = 'plan' WHERE thread_key = ?",
                (tk,),
            )
        )
        r2 = await c.get(
            f"/api/threads/{tk}/history", headers={"If-None-Match": etag1}
        )
        assert r2.status_code == 200, "execution_mode change must invalidate ETag"
        etag2 = r2.headers["etag"]
        assert etag2 != etag1

        rp1 = await c.get(f"/api/threads/{tk}/history?include_panels=1")
        ep_panels = rp1.headers["etag"]
        rp2 = await c.get(
            f"/api/threads/{tk}/history?include_panels=1",
            headers={"If-None-Match": ep_panels},
        )
        assert rp2.status_code == 200, "include_panels=1 must not serve blind 304"
    finally:
        await c.aclose()
        await ledger.close()


async def test_r2_6_delete_thread_data_leaves_no_task_delete_tombstones(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "r2_6.db")
    tk = "web:r2_del"
    try:
        await _seed(ledger, tk, "del", 1)
        await ledger.delete_thread_data(tk)
        count = int(
            ledger._conn.execute(
                "SELECT COUNT(*) FROM task_delete_log WHERE thread_key = ?", (tk,)
            ).fetchone()[0]
        )
        assert count == 0
    finally:
        await ledger.close()


async def test_ci_trigger_sql_avoids_schema_qualified_names_and_materializes(
    tmp_path: Path,
) -> None:
    """Older SQLite (Ubuntu CI Python 3.11) rejects `temp.` qualifiers in triggers."""
    ledger = NikaLedger(tmp_path / "trg_portable.db")
    tk = "web:trg_portable"
    try:
        rows = ledger._conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            "UNION ALL "
            "SELECT name, sql FROM sqlite_temp_master WHERE type = 'trigger'"
        ).fetchall()
        for name, sql in rows:
            assert "temp." not in str(sql).lower(), (
                f"trigger {name} uses schema-qualified name unsupported on older SQLite: {sql}"
            )
        t = await _seed(ledger, tk, "portable", 1, terminal=True)
        await ledger.drain_projection_tasks()
        proj = ledger._conn.execute(
            "SELECT events_json FROM turn_projections WHERE task_id = ?",
            (t.task_id,),
        ).fetchone()
        assert proj is not None and "body-portable" in str(proj["events_json"])
        # Late tail frame on an already-terminal task re-marks it dirty.
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=t.task_id,
            session_id=t.session_id,
            specialist="main",
            items=[("error", {"message": "late-tail-frame"})],
        )
        await ledger.drain_projection_tasks()
        proj2 = ledger._conn.execute(
            "SELECT events_json FROM turn_projections WHERE task_id = ?",
            (t.task_id,),
        ).fetchone()
        assert proj2 is not None and "late-tail-frame" in str(proj2["events_json"])
    finally:
        await ledger.close()


async def test_ci_compact_history_preserves_thread_running_activity(
    tmp_path: Path,
) -> None:
    """Compact /history must not zero out sidebar running_specs/thread_activity."""
    from nika.contracts import TaskKind
    from nika.storage.ledger_records import ChildTaskSpec

    ledger = NikaLedger(tmp_path / "hist_act.db")
    bus = OutputEventBus(ledger)
    tk = "web:hist_act"
    c = await _client(ledger, bus)
    try:
        root = await _seed(ledger, tk, "耗时优化", 1, terminal=True)
        for spec in ("coder", "eval", "top_talent"):
            child = await ledger.create_child_task(
                ChildTaskSpec(
                    parent_task_id=root.task_id,
                    origin_event_id=f"{tk}:{spec}",
                    origin_call_id=f"call_{spec}",
                    thread_key=tk,
                    kind=TaskKind.DISPATCH,
                    specialist=spec,
                    depth=0,
                    prompt=f"{spec} 子任务",
                )
            )
            await ledger.mark_task_running(child.task_id)
        data = (await c.get(f"/api/threads/{tk}/history")).json()
        th = data["thread"]
        assert th["activity_state"] == "running", th
        assert th["running_count"] == 3, th
        assert th["running_specs"] == ["coder", "eval", "top_talent"], th
        assert data["thread_activity"]["running"] == 3, data["thread_activity"]
        assert data["thread_activity"]["specs"] == ["coder", "eval", "top_talent"]
    finally:
        await c.aclose()
        await ledger.close()
