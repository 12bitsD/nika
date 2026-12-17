"""Sidebar session groups (schema v10, ledger CRUD, and /api/groups)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION, ThreadRecord
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


class _NoopScheduler:
    pass


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> object:
    auth = SingleUserAuth.from_plaintext("pw")
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            event_bus=bus,
        )
    )


async def _seed_thread(
    ledger: NikaLedger, tk: str, prompt: str = "hello"
) -> None:
    await ledger.accept_ingress(
        IngressEnvelope(
            f"ev-{tk}-{prompt}",
            "web",
            tk,
            prompt,
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )



async def test_schema_v11_migrates_from_v6_preserving_threads(
    tmp_path: Path,
) -> None:
    assert SCHEMA_VERSION >= 20
    db_path = tmp_path / "v6.db"
    ledger = NikaLedger(db_path)
    await _seed_thread(ledger, "web:keep", "keep me")
    await ledger.set_thread_title("web:keep", "保留标题")
    await ledger.close()

    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(
            """
            DROP INDEX IF EXISTS threads_group_idx;
            DROP INDEX IF EXISTS threads_active_updated_idx;
            DROP INDEX IF EXISTS threads_fork_request_idx;
            DROP INDEX IF EXISTS tasks_watch_idx;
            DROP INDEX IF EXISTS usage_stats_watch_idx;
            DROP TABLE IF EXISTS thread_groups;
            CREATE TABLE threads_v6 (
                thread_key TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'feishu',
                workspace TEXT,
                active_task_id TEXT UNIQUE,
                last_session_id TEXT,
                last_specialist TEXT,
                last_task_id TEXT,
                archived_at TEXT,
                dreamed_at TEXT,
                exported_at TEXT,
                purged_at TEXT,
                last_output_seq INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                focus_specialist TEXT NOT NULL DEFAULT 'main',
                custom_title TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO threads_v6
            SELECT thread_key, source, workspace, active_task_id,
                   last_session_id, last_specialist, last_task_id,
                   archived_at, dreamed_at, exported_at, purged_at,
                   last_output_seq, updated_at, focus_specialist, custom_title
            FROM threads;
            DROP TABLE threads;
            ALTER TABLE threads_v6 RENAME TO threads;
            PRAGMA user_version = 6;
            """
        )
        raw.commit()
    finally:
        raw.close()

    migrated = NikaLedger(db_path)
    try:
        ver = migrated._conn.execute("PRAGMA user_version").fetchone()
        assert ver is not None and int(ver[0]) == SCHEMA_VERSION
        cols = {
            str(r[1])
            for r in migrated._conn.execute(
                "PRAGMA table_info(threads)"
            ).fetchall()
        }
        assert {
            "group_id",
            "sort_order",
            "forked_from_thread_key",
            "forked_from_task_id",
            "fork_request_id",
            "execution_mode",
        } <= cols
        idx = {
            str(r[1])
            for r in migrated._conn.execute(
                "PRAGMA index_list(threads)"
            ).fetchall()
        }
        assert {
            "threads_group_idx",
            "threads_active_updated_idx",
            "threads_fork_request_idx",
        } <= idx
        task_cols = {
            str(r[1])
            for r in migrated._conn.execute("PRAGMA table_info(tasks)")
        }
        assert {"watch_id", "plan_taint", "plan_json"} <= task_cols
        usage_cols = {
            str(r[1])
            for r in migrated._conn.execute("PRAGMA table_info(usage_stats)")
        }
        assert "watch_id" in usage_cols
        row = await migrated.get_thread("web:keep")
        assert row is not None
        assert row.custom_title == "保留标题"
        assert row.group_id is None
        assert row.execution_mode == "normal"
    finally:
        await migrated.close()


async def test_group_crud_assign_dissolve_and_validation(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "groups.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_thread(ledger, "web:a", "alpha")
        await _seed_thread(ledger, "web:b", "beta")
        before = await ledger.get_thread("web:a")
        assert before is not None
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            anon = await client.post("/api/groups", json={"name": "x"})
            assert anon.status_code in (401, 403)

            login = await client.post(
                "/auth/login", json={"password": "pw"}
            )
            assert login.status_code == 200
            client.cookies.set(
                "nika_session", login.cookies["nika_session"]
            )
            for bad_name in ("", "   ", "长" * 21):
                bad = await client.post(
                    "/api/groups", json={"name": bad_name}
                )
                assert bad.status_code == 400
                assert bad.json()["error"] == "invalid_group_name"

            c1 = await client.post("/api/groups", json={"name": "发布复盘"})
            assert c1.status_code == 200
            g1 = c1.json()["group"]
            assert g1["sort_order"] == 0
            assert g1["collapsed"] is False
            c2 = await client.post("/api/groups", json={"name": "巡检"})
            g2 = c2.json()["group"]
            assert g2["sort_order"] == 1

            missing = await client.put(
                "/api/threads/web:a/group", json={"group_id": "grp_nope"}
            )
            assert missing.status_code == 400
            assert missing.json()["error"] == "group_not_found"

            moved = await client.put(
                "/api/threads/web:a/group", json={"group_id": g1["group_id"]}
            )
            assert moved.status_code == 200
            after = await ledger.get_thread("web:a")
            assert after is not None
            assert after.group_id == g1["group_id"]
            assert after.updated_at == before.updated_at

            patched = await client.patch(
                f"/api/groups/{g1['group_id']}",
                json={"name": "复盘", "collapsed": True},
            )
            assert patched.status_code == 200
            assert patched.json()["group"]["name"] == "复盘"
            assert patched.json()["group"]["collapsed"] is True
            bad_patch = await client.patch(
                f"/api/groups/{g1['group_id']}", json={"name": ""}
            )
            assert bad_patch.status_code == 400
            not_found = await client.patch(
                "/api/groups/grp_missing", json={"collapsed": False}
            )
            assert not_found.status_code == 404

            listing = (await client.get("/api/threads")).json()
            assert len(listing["groups"]) == 2
            listed_g1 = next(
                g
                for g in listing["groups"]
                if g["group_id"] == g1["group_id"]
            )
            assert listed_g1["thread_count"] == 1
            assert listed_g1["active_count"] == 1
            assert "web:a" not in {
                t["thread_key"] for t in listing["threads"]
            }
            in_group = (
                await client.get(f"/api/threads?group_id={g1['group_id']}")
            ).json()["threads"]
            assert [t["thread_key"] for t in in_group] == ["web:a"]
            assert in_group[0]["group_id"] == g1["group_id"]

            await ledger.archive_thread("web:a")
            if before.active_task_id:
                await ledger.settle_delivered(
                    before.active_task_id, "", "done"
                )
            hidden = (await client.get("/api/threads")).json()
            hg1 = next(
                g
                for g in hidden["groups"]
                if g["group_id"] == g1["group_id"]
            )
            assert hg1["thread_count"] == 0
            assert hg1["total_count"] == 1
            shown = (
                await client.get("/api/threads?include_archived=1")
            ).json()
            sg1 = next(
                g
                for g in shown["groups"]
                if g["group_id"] == g1["group_id"]
            )
            assert sg1["thread_count"] == 1
            assert sg1["active_count"] == 0

            archived_before = await ledger.get_thread("web:a")
            dissolved = await client.delete(f"/api/groups/{g1['group_id']}")
            assert dissolved.status_code == 200
            archived_after = await ledger.get_thread("web:a")
            assert archived_after is not None and archived_before is not None
            assert archived_after.group_id is None
            assert archived_after.sort_order == 0
            assert archived_after.archived_at == archived_before.archived_at
            assert archived_after.updated_at == archived_before.updated_at
            remaining = (await client.get("/api/threads")).json()["groups"]
            assert [g["group_id"] for g in remaining] == [g2["group_id"]]
    finally:
        await ledger.close()


async def test_sidebar_payload_keeps_older_grouped_thread_beyond_50(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "many.db")
    try:
        await ledger.ensure_thread("web:old", "web")
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE threads SET updated_at = ? WHERE thread_key = ?",
                ("2026-01-01T00:00:00+00:00", "web:old"),
            )
        )
        for i in range(60):
            tk = f"web:t{i:02d}"
            await ledger.ensure_thread(tk, "web")
            stamp = f"2026-02-01T00:{i:02d}:00+00:00"
            def _stamp(
                conn: sqlite3.Connection, tk: str = tk, stamp: str = stamp
            ) -> None:
                conn.execute(
                    "UPDATE threads SET updated_at = ? WHERE thread_key = ?",
                    (stamp, tk),
                )

            await ledger._run_write(_stamp)
        group = await ledger.create_thread_group("重点")
        await ledger.set_thread_group("web:old", group.group_id)

        statements: list[str] = []
        ledger._conn.set_trace_callback(statements.append)
        threads, groups = await ledger.list_sidebar_payload()
        ledger._conn.set_trace_callback(None)
        assert len(statements) <= 3

        keys = {t.thread_key for t in threads}
        assert "web:old" in keys
        assert "web:t59" in keys
        assert "web:t10" in keys
        assert "web:t09" not in keys
        assert len(groups) == 1
        assert groups[0].thread_count == 1

        await ledger.update_thread_group(group.group_id, collapsed=True)
        collapsed_threads, _ = await ledger.list_sidebar_payload()
        assert "web:old" not in {t.thread_key for t in collapsed_threads}

        group_threads, _ = await ledger.list_sidebar_payload(
            group_id=group.group_id
        )
        assert [t.thread_key for t in group_threads] == ["web:old"]

        searched, search_groups = await ledger.list_sidebar_payload(
            query="web:old"
        )
        assert [t.thread_key for t in searched] == ["web:old"]
        assert len(search_groups) == 1

        feishu_threads, feishu_groups = await ledger.list_sidebar_payload(
            source="feishu"
        )
        assert feishu_threads == ()
        assert feishu_groups[0].thread_count == 0
    finally:
        await ledger.close()


async def test_put_group_missing_thread_returns_404_without_ghost_row(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "ghost.db")
    bus = OutputEventBus(ledger)
    try:
        group = await ledger.create_thread_group("新任务")
        updated = await ledger.set_thread_group("cron:job_99", group.group_id)
        assert updated is False
        assert await ledger.get_thread("cron:job_99") is None

        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            login = await client.post(
                "/auth/login", json={"password": "pw"}
            )
            client.cookies.set(
                "nika_session", login.cookies["nika_session"]
            )
            bad_grp = await client.put(
                "/api/threads/cron:job_99/group",
                json={"group_id": "grp_missing"},
            )
            assert bad_grp.status_code == 400
            assert bad_grp.json()["error"] == "group_not_found"
            missing_th = await client.put(
                "/api/threads/cron:job_99/group",
                json={"group_id": group.group_id},
            )
            assert missing_th.status_code == 404
            assert missing_th.json()["error"] == "thread_not_found"
            assert await ledger.get_thread("cron:job_99") is None

            await _seed_thread(ledger, "web:fresh", "first message")
            ok = await client.put(
                "/api/threads/web:fresh/group",
                json={"group_id": group.group_id},
            )
            assert ok.status_code == 200
            await _seed_thread(ledger, "web:fresh", "second message")
            row = await ledger.get_thread("web:fresh")
            assert row is not None
            assert row.source == "web"
            assert row.group_id == group.group_id
    finally:
        await ledger.close()


async def test_grouped_queries_use_bounded_index_scans_and_stay_fast(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "perf.db")
    try:
        for i in range(4):
            await ledger.create_thread_group(f"分组{i}")

        def _seed(conn: sqlite3.Connection) -> None:
            gids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT group_id FROM thread_groups ORDER BY sort_order"
                ).fetchall()
            ]
            for i in range(2000):
                src = "cron" if i < 1600 else "web"
                tk = f"{src}:item_{i}"
                if i >= 1940:
                    gid = gids[0]
                elif 100 <= i < 400:
                    gid = gids[1 + (i % 3)]
                else:
                    gid = None
                stamp = f"2026-03-{(i // 100) + 1:02d}T{i % 24:02d}:00:00Z"
                conn.execute(
                    "INSERT INTO threads("
                    "thread_key, source, group_id, updated_at"
                    ") VALUES (?, ?, ?, ?)",
                    (tk, src, gid, stamp),
                )

        await ledger._run_write(_seed)

        for sql, params in (
            (
                "SELECT * FROM threads WHERE purged_at IS NULL "
                "AND archived_at IS NULL AND group_id IS NULL "
                "ORDER BY updated_at DESC LIMIT 50",
                (),
            ),
            (
                "SELECT * FROM threads WHERE purged_at IS NULL "
                "AND archived_at IS NULL AND group_id = ? "
                "ORDER BY updated_at DESC LIMIT 50",
                ("grp_any",),
            ),
        ):
            def _plan(
                sql: str = sql, params: tuple[str, ...] = params
            ) -> list[sqlite3.Row]:
                return ledger._conn.execute(
                    "EXPLAIN QUERY PLAN " + sql, params
                ).fetchall()

            plan = await ledger._locked(_plan)
            details = " ".join(str(r[3]) for r in plan)
            assert "SEARCH threads USING INDEX threads_group_idx" in details
            assert "SCAN threads" not in details

        import statistics
        import time

        vm_steps = 0

        def _progress() -> int:
            nonlocal vm_steps
            vm_steps += 100
            return 0

        samples: list[float] = []
        for _ in range(15):
            t0 = time.perf_counter()
            threads, groups = await ledger.list_sidebar_payload()
            samples.append((time.perf_counter() - t0) * 1000)
        median_ms = statistics.median(samples)
        assert median_ms < 15.0, f"median={median_ms:.2f}ms >= 15ms"

        # Measure deterministic SQLite VM work for one sidebar payload read.
        real_conns = ledger._read_conns or [ledger._conn]
        for real_conn in real_conns:
            real_conn.set_progress_handler(_progress, 100)
        try:
            await ledger.list_sidebar_payload()
        finally:
            for real_conn in real_conns:
                real_conn.set_progress_handler(None, 0)
        assert 0 < vm_steps < 60_000, f"vm_steps={vm_steps} not bounded"
        g0 = next(g for g in groups if g.thread_count == 60)
        in_default = [
            t for t in threads if t.group_id == g0.group_id
        ]
        assert len(in_default) == 50
        all_g0, _ = await ledger.list_sidebar_payload(
            group_id=g0.group_id, limit=200
        )
        assert len(all_g0) == 60
    finally:
        await ledger.close()


async def test_in_group_drag_reorder_slots_rebalance_and_activity_sort(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reorder.db"
    ledger = NikaLedger(db_path)
    try:
        stamps = {
            "web:a": "2026-03-01T10:00:00Z",
            "web:b": "2026-03-01T11:00:00Z",
            "web:c": "2026-03-01T12:00:00Z",
            "web:d": "2026-03-01T13:00:00Z",
            "web:u1": "2026-03-01T09:00:00Z",
            "web:u2": "2026-03-01T14:00:00Z",
        }

        def _seed(conn: sqlite3.Connection) -> None:
            for tk, stamp in stamps.items():
                conn.execute(
                    "INSERT INTO threads(thread_key, source, updated_at) "
                    "VALUES (?, 'web', ?)",
                    (tk, stamp),
                )

        await ledger._run_write(_seed)
        group = await ledger.create_thread_group("排序")
        gid = group.group_id
        for tk in ("web:a", "web:b", "web:c"):
            assert await ledger.set_thread_group(tk, gid)

        def _group_keys(
            rows: tuple[ThreadRecord, ...],
        ) -> list[str]:
            members = sorted(
                (t for t in rows if t.group_id == gid),
                key=lambda t: t.sort_order,
                reverse=True,
            )
            return [t.thread_key for t in members]

        rows, _ = await ledger.list_sidebar_payload()
        assert _group_keys(rows) == ["web:c", "web:b", "web:a"]

        # Drop 'a' before 'c' -> [a, c, b]
        await ledger.set_thread_group(
            "web:a", gid, target_thread_key="web:c", position="before"
        )
        rows, _ = await ledger.list_sidebar_payload()
        assert _group_keys(rows) == ["web:a", "web:c", "web:b"]

        # Drop 'b' after 'a' (between a and c) -> [a, b, c]
        await ledger.set_thread_group(
            "web:b", gid, target_thread_key="web:a", position="after"
        )
        rows, _ = await ledger.list_sidebar_payload()
        assert _group_keys(rows) == ["web:a", "web:b", "web:c"]

        # Compress gaps to <2 and drop 'd' before 'b' -> triggers rebalance
        await ledger._run_write(
            lambda conn: [
                conn.execute(
                    "UPDATE threads SET sort_order = ? WHERE thread_key = ?",
                    (so, tk),
                )
                for tk, so in (("web:a", 2), ("web:b", 1), ("web:c", 0))
            ]
        )
        await ledger.set_thread_group(
            "web:d", gid, target_thread_key="web:b", position="before"
        )
        rows, _ = await ledger.list_sidebar_payload()
        assert _group_keys(rows) == ["web:a", "web:d", "web:b", "web:c"]
        orders = [
            t.sort_order for t in rows if t.group_id == gid
        ]
        assert all(so % 1024 == 0 and so > 0 for so in orders)
        assert sorted(orders, reverse=True) == [4096, 3072, 2048, 1024]

        for tk, stamp in stamps.items():
            rec = await ledger.get_thread(tk)
            assert rec is not None and rec.updated_at == stamp

        # Invalid drop targets rejected (missing thread or wrong group)
        for bad_target in ("web:missing", "web:u1"):
            try:
                await ledger.set_thread_group(
                    "web:a", gid, target_thread_key=bad_target
                )
                raise AssertionError("expected invalid_drop_target")
            except ValueError as exc:
                assert str(exc) == "invalid_drop_target"

        bus = OutputEventBus(ledger)
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            login = await client.post(
                "/auth/login", json={"password": "pw"}
            )
            client.cookies.set(
                "nika_session", login.cookies["nika_session"]
            )
            resp = await client.put(
                "/api/threads/web:a/group",
                json={
                    "group_id": gid,
                    "target_thread_key": "web:u1",
                    "position": "before",
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"] == "invalid_drop_target"
    finally:
        await ledger.close()

    # Reload from disk: manual tab order persists
    reopened = NikaLedger(db_path)
    try:
        rows, _ = await reopened.list_sidebar_payload()
        direct, _ = await reopened.list_sidebar_payload(group_id=gid)
        assert [t.thread_key for t in direct] == [
            "web:a",
            "web:d",
            "web:b",
            "web:c",
        ]
        u_rows = [t.thread_key for t in rows if t.group_id is None]
        assert u_rows == ["web:u2", "web:u1"]

        # Move 'a' out to ungrouped -> sort_order resets to 0, activity order
        assert await reopened.set_thread_group("web:a", None)
        rec_a = await reopened.get_thread("web:a")
        assert rec_a is not None
        assert rec_a.group_id is None and rec_a.sort_order == 0
        rows, _ = await reopened.list_sidebar_payload()
        assert [t.thread_key for t in rows if t.group_id is None] == [
            "web:u2",
            "web:a",
            "web:u1",
        ]

        # Sort group by activity -> updated_at DESC (d=13:00, c=12:00, b=11:00)
        assert await reopened.sort_thread_group_by_activity(gid)
        direct, _ = await reopened.list_sidebar_payload(group_id=gid)
        assert [t.thread_key for t in direct] == [
            "web:d",
            "web:c",
            "web:b",
        ]

        # Composite index serves both NULL and group branches without temp sort
        for cond, params in (
            ("group_id IS NULL", ()),
            ("group_id = ?", (gid,)),
        ):
            def _plan(
                cond: str = cond, params: tuple[str, ...] = params
            ) -> list[sqlite3.Row]:
                return reopened._conn.execute(
                    "EXPLAIN QUERY PLAN SELECT rowid AS _rid, updated_at, "
                    "sort_order FROM threads WHERE purged_at IS NULL "
                    "AND archived_at IS NULL AND "
                    + cond
                    + " ORDER BY sort_order DESC, updated_at DESC LIMIT 50",
                    params,
                ).fetchall()

            plan = await reopened._locked(_plan)
            details = " ".join(str(r[3]) for r in plan)
            assert "SEARCH threads USING INDEX threads_group_idx" in details
            assert "TEMP B-TREE" not in details
            assert "SCAN threads" not in details
    finally:
        await reopened.close()
