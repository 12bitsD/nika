"""Regression tests for PR #165 round-1 independent review (B1-B3, P1, P2)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.runtime.rewind_restore import restore_chat_snapshot
from nika.runtime.turn_projection import materialize_task_sync
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import _row_to_task
from nika.storage.turn_projection_store import read_incremental_sync
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

_HASH = SingleUserAuth.from_plaintext("pw")._password_hash
_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_turn_projections.py"


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=object(), allowlist=frozenset()),  # type: ignore[arg-type]
            event_bus=bus,
            auth=SingleUserAuth(password_hash=_HASH),
            ledger=ledger,
        )
    )


async def _client(ledger: NikaLedger, bus: OutputEventBus) -> httpx.AsyncClient:
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_app(ledger, bus)),
        base_url="http://test",
    )
    r = await c.post("/auth/login", json={"password": "pw"})
    c.cookies.set("nika_session", r.cookies["nika_session"])
    return c


async def _seed(
    ledger: NikaLedger, tk: str, text: str, idx: int, *, terminal: bool = True
) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:ev_{idx}",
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
        items.append(("final", {"text": f"ans {idx}"}))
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


async def test_b1_top_level_epoch_is_db_epoch_and_thread_epoch_is_versioned(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "b1.db")
    bus = OutputEventBus(ledger)
    c = await _client(ledger, bus)
    try:
        tk = "web:b1"
        await _seed(ledger, tk, "hello", 1)
        threads = (await c.get("/api/threads")).json()
        h = (await c.get(f"/api/threads/{tk}/history")).json()
        p = (await c.get(f"/api/threads/{tk}/panels")).json()
        s = (
            await c.get(
                f"/api/threads/{tk}/history/sync",
                params={"thread_epoch": "stale", "epoch": "stale", "since_seq": 1},
            )
        ).json()
        assert h["epoch"] == threads["epoch"] == ledger.get_db_epoch()
        assert p["epoch"] == ledger.get_db_epoch()
        assert s["epoch"] == ledger.get_db_epoch()
        te = h["thread_epoch"]
        ver_s, _, uuid_s = te.partition(":")
        assert ver_s.isdigit() and int(ver_s) >= 1 and len(uuid_s) == 32
        ep_before = (await ledger.get_thread(tk)).epoch  # type: ignore[union-attr]
        await ledger.delete_thread_data(tk)
        await _seed(ledger, tk, "after clear", 2)
        h2 = (await c.get(f"/api/threads/{tk}/history")).json()
        te2 = h2["thread_epoch"]
        assert int(te2.split(":", 1)[0]) > int(te.split(":", 1)[0])
        assert h2["epoch"] == ledger.get_db_epoch()
        th = await ledger.get_thread(tk)
        assert th is not None and th.epoch == te2 and th.epoch != ep_before
    finally:
        await c.aclose()
        await ledger.close()


async def test_b2_status_only_updates_invalidate_etag_and_sync(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "b2.db")
    bus = OutputEventBus(ledger)
    c = await _client(ledger, bus)
    try:
        tk = "web:b2"
        t1 = await _seed(ledger, tk, "queued task", 1, terminal=False)
        await ledger.drain_projection_tasks()
        r_hist = await c.get(f"/api/threads/{tk}/history")
        h = r_hist.json()
        assert await ledger.cancel_queued_task(t1.task_id, thread_key=tk)
        r304 = await c.get(
            f"/api/threads/{tk}/history",
            headers={"If-None-Match": r_hist.headers["etag"]},
        )
        assert r304.status_code == 200
        s1 = (
            await c.get(
                f"/api/threads/{tk}/history/sync",
                params={
                    "thread_epoch": h["thread_epoch"],
                    "since_seq": h["latest_seq"],
                    "since_task_rev": h["task_rev"],
                },
            )
        ).json()
        assert not s1.get("unchanged")
        assert int(s1["task_rev"]) > int(h["task_rev"])
        turn = next(t for t in s1["turns"] if t["task_id"] == t1.task_id)
        assert turn["status"] == "failed"

        # queue_delete marker without non-transient events must also sync.
        t2 = await _seed(ledger, tk, "queued second", 2, terminal=False)
        await ledger.drain_projection_tasks()
        h2 = (await c.get(f"/api/threads/{tk}/history")).json()
        retired = await ledger.supersede_queued_ingress(
            t2.task_id, thread_key=tk, specialist="main", marker="queue_deleted"
        )
        assert retired is not None
        s2 = (
            await c.get(
                f"/api/threads/{tk}/history/sync",
                params={
                    "thread_epoch": h2["thread_epoch"],
                    "since_seq": h2["latest_seq"],
                    "since_task_rev": h2["task_rev"],
                },
            )
        ).json()
        assert not s2.get("unchanged")
        turn2 = next(t for t in s2["turns"] if t["task_id"] == t2.task_id)
        assert turn2.get("queue_state") == "queue_deleted"
    finally:
        await c.aclose()
        await ledger.close()


async def test_b3_restore_rotates_epoch_and_reindexes_projections(
    tmp_path: Path,
) -> None:
    dbp = tmp_path / "b3.db"
    ledger = NikaLedger(dbp)
    try:
        for i in range(3):
            await _seed(ledger, "web:rw", f"msg{i}", i)
        await ledger.drain_projection_tasks()
    finally:
        await ledger.close()

    con = sqlite3.connect(str(dbp))
    con.row_factory = sqlite3.Row
    try:
        from datetime import datetime, timedelta

        t2 = dict(
            con.execute(
                "SELECT * FROM tasks WHERE thread_key='web:rw' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        )
        base_ts = datetime.fromisoformat(str(t2["created_at"]))
        t2["created_at"] = (base_ts + timedelta(seconds=1)).isoformat()
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "DELETE FROM tasks WHERE task_id=?", (t2["task_id"],)
        )
        con.execute(
            "DELETE FROM turn_projections WHERE task_id=?", (t2["task_id"],)
        )
        con.commit()
        ep_rewind = con.execute(
            "SELECT epoch FROM threads WHERE thread_key='web:rw'"
        ).fetchone()[0]
        t3_row = dict(t2)
        t3_row["task_id"] = "t3_new"
        t3_row["created_at"] = (base_ts + timedelta(seconds=4)).isoformat()
        t3_row["updated_at"] = (base_ts + timedelta(seconds=4)).isoformat()
        cols = [k for k in t3_row if k != "rowid"]
        con.execute(
            f"INSERT INTO tasks({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [t3_row[c] for c in cols],
        )
        materialize_task_sync(
            con,
            _row_to_task(con.execute("SELECT * FROM tasks WHERE task_id='t3_new'").fetchone()),
        )
        con.commit()
        restore_chat_snapshot(
            con, {"tasks": [t2], "thread_before": {"thread_key": "web:rw"}}
        )
        con.commit()
        ep_restore = con.execute(
            "SELECT epoch FROM threads WHERE thread_key='web:rw'"
        ).fetchone()[0]
        assert ep_restore != ep_rewind
        assert ":" in ep_restore

        for row in con.execute(
            "SELECT * FROM tasks WHERE thread_key='web:rw' ORDER BY created_at ASC, rowid ASC"
        ).fetchall():
            materialize_task_sync(con, _row_to_task(row))
        con.commit()
        rows = con.execute(
            "SELECT turn_ordinal, task_id FROM turn_projections "
            "WHERE thread_key='web:rw' ORDER BY turn_ordinal"
        ).fetchall()
        assert [r["task_id"] for r in rows][-1] == "t3_new"
        assert [r["turn_ordinal"] for r in rows] == list(range(len(rows)))
    finally:
        con.close()


async def test_p1_1_incremental_active_turn_keeps_true_first_seq(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "p1_1.db")
    try:
        tk = "web:inc"
        t1 = await _seed(ledger, tk, "active oldest", 1, terminal=False)
        await ledger.mark_task_running(t1.task_id)
        s0 = int(
            ledger._conn.execute(
                "SELECT MAX(seq) FROM output_events WHERE thread_key=?", (tk,)
            ).fetchone()[0]
        )
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=t1.task_id,
            session_id=t1.session_id,
            specialist="main",
            items=[("text_delta", {"step": 1, "delta": " world"})],
        )
        inc = read_incremental_sync(ledger._conn, tk, since_seq=s0)
        assert not inc.over_budget
        assert inc.turns[0]["first_seq"] == 1
    finally:
        await ledger.close()


async def test_p1_2_sync_over_budget_falls_back_to_bounded_reset(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "p1_2.db")
    bus = OutputEventBus(ledger)
    c = await _client(ledger, bus)
    try:
        tk = "web:budget"
        t1 = await _seed(ledger, tk, "start", 1)
        h = (await c.get(f"/api/threads/{tk}/history")).json()
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=t1.task_id,
            session_id=t1.session_id,
            specialist="main",
            items=[("text_delta", {"step": 1, "delta": "x" * 128}) for _ in range(2200)],
        )
        s = (
            await c.get(
                f"/api/threads/{tk}/history/sync",
                params={
                    "thread_epoch": h["thread_epoch"],
                    "since_seq": h["latest_seq"],
                    "since_task_rev": h["task_rev"],
                },
            )
        ).json()
        assert s.get("reset") is True
        assert len(s["turns"]) <= 40
        assert len(s["events"]) < 2200
        # since_seq=0 must never trigger a full-history raw scan.
        s0 = (
            await c.get(
                f"/api/threads/{tk}/history/sync",
                params={"thread_epoch": h["thread_epoch"], "since_seq": 0},
            )
        ).json()
        assert s0.get("reset") is True
    finally:
        await c.aclose()
        await ledger.close()


def test_p2_1_thread_visible_events_reads_bounded_tail(tmp_path: Path) -> None:
    from nika.storage.turn_projection_store import _read_thread_visible_events

    dbp = tmp_path / "p2_1.db"
    con = sqlite3.connect(str(dbp))
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE output_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_key TEXT NOT NULL,
            task_id TEXT NOT NULL, session_id TEXT NOT NULL, specialist TEXT NOT NULL,
            kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX idx ON output_events(thread_key, task_id, seq);
        """
    )
    con.execute(
        "INSERT INTO output_events(thread_key, task_id, session_id, specialist, kind, payload_json, created_at) "
        "VALUES ('web:x', '', '', 'main', 'state_sync', '{\"state\":\"notice\",\"text\":\"hi\"}', 't')"
    )
    for _ in range(1500):
        con.execute(
            "INSERT INTO output_events(thread_key, task_id, session_id, specialist, kind, payload_json, created_at) "
            "VALUES ('web:x', '', '', 'main', 'state_sync', '{\"state\":\"queue_updated\",\"op\":\"dispatch_board\"}', 't')"
        )
    con.commit()
    queries: list[str] = []
    con.set_trace_callback(queries.append)
    evs = _read_thread_visible_events(con, "web:x")
    assert any(e["payload"].get("text") == "hi" for e in evs)
    assert not any("LIMIT" not in q.upper() and "output_events" in q for q in queries)
    con.close()


def test_p2_2_restore_refuses_when_daemon_or_db_handle_is_live(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nika.db"
    backup = tmp_path / "backup.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    b = sqlite3.connect(str(backup))
    b.execute("CREATE TABLE t(x)")
    b.commit()
    b.close()
    (tmp_path / "nika.pid").write_text(str(os.getpid()), encoding="utf-8")
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), "--db", str(db), "--restore", str(backup), "--yes"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "running" in (res.stderr + res.stdout).lower()


async def test_b5_stage2_purge_drops_concurrent_read_through_backfill(
    tmp_path: Path,
) -> None:
    """Stage-2 purge must not be undone by an in-flight read-through backfill."""
    from nika.storage.turn_projection_store import read_projected_window_sync

    ledger = NikaLedger(tmp_path / "b5.db")
    bus = OutputEventBus(ledger)
    tk = "web:b5_purge"
    marker = "PURGED_TEXT_MARKER_9f3a"
    c = await _client(ledger, bus)
    try:
        t = await _seed(ledger, tk, "purge me", 1, terminal=False)
        await ledger.mark_task_running(t.task_id)
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=t.task_id,
            session_id=t.session_id,
            specialist="main",
            items=[
                ("text_delta", {"delta": marker}),
                ("final", {"text": marker}),
            ],
        )
        await ledger.settle_delivered(t.task_id, "m_purge", "done")
        # Ensure a clean slate so the next /history read computes a pending projection.
        await ledger._run_write(
            lambda conn: conn.execute(
                "DELETE FROM turn_projections WHERE thread_key = ?", (tk,)
            )
        )

        _, pending = await ledger.read_snapshot_locked(
            lambda conn, _a: read_projected_window_sync(conn, tk, turn_limit=40).pending
        )
        assert pending, "expected a read-through projection to be pending"
        assert any(marker in str(p.built.events) for p in pending)

        # Stage-2 purge runs BEFORE the async read-through write lands.
        await ledger.delete_thread_search_and_events(tk, [])
        ledger.schedule_projection_persistence(pending)
        await ledger.drain_projection_tasks()

        leaked = await ledger._submit(
            lambda: ledger._conn.execute(
                "SELECT COUNT(*) FROM turn_projections WHERE thread_key = ? "
                "AND (events_json LIKE ? OR turn_json LIKE ?)",
                (tk, f"%{marker}%", f"%{marker}%"),
            ).fetchone()[0]
        )
        assert leaked == 0, "purged projection was resurrected by read-through backfill"

        r = await c.get(f"/api/threads/{tk}/history")
        assert r.status_code == 200
        assert marker not in r.text
    finally:
        await c.aclose()
        await ledger.close()


async def test_fp3_thread_events_rejects_stale_thread_epoch(tmp_path: Path) -> None:
    """Single-card SSE must reject a stale thread_epoch instead of silently missing new events."""
    import json

    from starlette.requests import Request
    from starlette.routing import Route

    auth = SingleUserAuth(password_hash=_HASH)
    ledger = NikaLedger(tmp_path / "sse_ep.db")
    bus = OutputEventBus(ledger)
    tk = "web:sse_ep"
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=object(), allowlist=frozenset()),  # type: ignore[arg-type]
            event_bus=bus,
            auth=auth,
            ledger=ledger,
        )
    )
    try:
        await _seed(ledger, tk, "before clear", 1)
        th = await ledger.get_thread(tk)
        assert th is not None and th.epoch
        old_epoch = th.epoch
        await ledger.delete_thread_data(tk)
        route = next(
            r
            for r in app.routes
            if isinstance(r, Route)
            and r.path.endswith("/events")
            and "{thread_key" in r.path
        )
        assert isinstance(route, Route)
        token = auth.login("127.0.0.1", "pw").token
        scope = {
            "type": "http",
            "method": "GET",
            "path": f"/api/threads/{tk}/events",
            "path_params": {"thread_key": tk},
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 80),
            "scheme": "http",
            "query_string": f"after_seq=500&thread_epoch={old_epoch}".encode(),
            "headers": [(b"cookie", f"nika_session={token}".encode())],
            "app": app,
        }
        resp = await route.endpoint(Request(scope))
        assert resp.status_code == 409
        body = json.loads(bytes(resp.body))
        assert body["epoch_mismatch"] is True
        assert body["thread_epoch"] != old_epoch
    finally:
        await ledger.close()
