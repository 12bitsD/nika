"""Regression and contract tests for materialized turn projections (v20)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from nika.contracts import (
    IngressEnvelope,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.runtime.history_view import compact_history_events
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


class _NoopScheduler:
    pass


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=SingleUserAuth(password_hash=_HASH),
            ledger=ledger,
            event_bus=bus,
        )
    )


_HASH = SingleUserAuth.from_plaintext("pw")._password_hash


async def _client(ledger: NikaLedger, bus: OutputEventBus) -> httpx.AsyncClient:
    app = _make_app(ledger, bus)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    res = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", res.cookies["nika_session"])
    return client


async def _seed_turn(
    ledger: NikaLedger,
    bus: OutputEventBus,
    tk: str,
    idx: int,
    *,
    terminal: bool = True,
    deltas: int = 20,
) -> str:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:ev_{idx}",
            source="web",
            thread_key=tk,
            prompt=f"question {idx}",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    if terminal:
        await ledger.mark_task_running(task.task_id)
    items: list[tuple[OutputEventKind, dict[str, Any]]] = [
        ("task_started", {"kind": "ingress", "prompt": f"question {idx}"}),
        ("step", {"step": 1, "status": "running"}),
    ]
    for _ in range(deltas):
        items.append(("text_delta", {"step": 1, "delta": f"answer-{idx} "}))
    if terminal:
        items.append(("final", {"text": f"answer-{idx} " * deltas}))
    await ledger.append_output_events_batch(
        thread_key=tk,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="main",
        items=items,
    )
    if terminal:
        await ledger.settle_delivered(task.task_id, f"m_{idx}", f"summary {idx}")
    return task.task_id


async def test_turn_limit_zero_before_turn_is_bounded(tmp_path: Path) -> None:
    """turn_limit=0 with compact history must not degrade to unbounded replay."""
    ledger = NikaLedger(tmp_path / "limit0.db")
    bus = OutputEventBus(ledger)
    client = await _client(ledger, bus)
    try:
        ids = [
            await _seed_turn(ledger, bus, "web:lim", i, deltas=1)
            for i in range(90)
        ]
        body = (
            await client.get(
                f"/api/threads/web:lim/history?turn_limit=0&before_turn={ids[80]}"
            )
        ).json()
        assert 0 < len(body["turns"]) <= 40
        assert [t["task_id"] for t in body["turns"]] == ids[40:80]
        assert body["has_more_turns"] is True
    finally:
        await client.aclose()
        await ledger.close()


async def test_history_drops_transient_board_state_syncs(tmp_path: Path) -> None:
    """Transient queue_updated/dispatch_board state_syncs are panel-only noise."""
    ledger = NikaLedger(tmp_path / "sync_noise.db")
    bus = OutputEventBus(ledger)
    client = await _client(ledger, bus)
    try:
        tk = "web:noise"
        await _seed_turn(ledger, bus, tk, 0)
        for i in range(30):
            await bus.emit(
                thread_key=tk,
                task_id="",
                session_id="",
                specialist="main",
                kind="state_sync",
                payload={
                    "state": "queue_updated",
                    "op": "dispatch_board",
                    "dispatch_tasks": [{"task_id": f"d{i}"}],
                },
            )
        await bus.emit(
            thread_key=tk,
            task_id="",
            session_id="",
            specialist="main",
            kind="state_sync",
            payload={"state": "notice", "text": "model switched"},
        )
        await bus.emit(
            thread_key=tk,
            task_id="",
            session_id="",
            specialist="main",
            kind="error",
            payload={"text": "boom"},
        )
        body = (await client.get(f"/api/threads/{tk}/history")).json()
        states = [
            e["payload"].get("state")
            for e in body["events"]
            if e["kind"] == "state_sync"
        ]
        assert "queue_updated" not in states
        assert "notice" in states
        assert any(e["kind"] == "error" and not e["task_id"] for e in body["events"])
    finally:
        await client.aclose()
        await ledger.close()


async def test_thread_epoch_persists_and_rotates_on_purge(tmp_path: Path) -> None:
    db_path = tmp_path / "epoch.db"
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    try:
        tk = "web:epoch"
        await _seed_turn(ledger, bus, tk, 0)
        th = await ledger.get_thread(tk)
        assert th is not None
        assert len(th.epoch) >= 16
        first_epoch = th.epoch
    finally:
        await ledger.close()

    reopened = NikaLedger(db_path)
    bus2 = OutputEventBus(reopened)
    try:
        th2 = await reopened.get_thread("web:epoch")
        assert th2 is not None
        assert th2.epoch == first_epoch
        await reopened.delete_thread_data("web:epoch")
        await _seed_turn(reopened, bus2, "web:epoch", 1)
        th3 = await reopened.get_thread("web:epoch")
        assert th3 is not None
        assert th3.epoch != first_epoch
    finally:
        await reopened.close()


async def test_terminal_materialization_and_read_through(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "proj.db"
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    try:
        tk = "web:proj"
        tid0 = await _seed_turn(ledger, bus, tk, 0, deltas=50)
        tid1 = await _seed_turn(ledger, bus, tk, 1, deltas=50)
        await ledger.drain_projection_tasks()
        raw = sqlite3.connect(db_path)
        try:
            rows = raw.execute(
                "SELECT turn_ordinal, task_id, is_terminal, turn_json, events_json "
                "FROM turn_projections WHERE thread_key = ? ORDER BY turn_ordinal",
                (tk,),
            ).fetchall()
        finally:
            raw.close()
        assert [r[0] for r in rows] == [0, 1]
        assert [r[1] for r in rows] == [tid0, tid1]
        assert all(r[2] == 1 for r in rows)
        turn0 = json.loads(rows[0][3])
        evs0 = json.loads(rows[0][4])
        assert turn0["prompt"].startswith("question 0")
        raw_evs0 = await ledger.list_output_events_for_tasks(tk, [tid0], include_thread_events=False)
        expected0 = compact_history_events(raw_evs0, kept_task_ids=frozenset({tid0}))
        assert [e["kind"] for e in evs0] == [
            "step" if e.kind == "step" else e.kind for e in expected0
        ]

        # Delete projection for tid0 and clear in-memory cache: read-through must rebuild.
        await ledger._run_write(
            lambda conn: conn.execute(
                "DELETE FROM turn_projections WHERE task_id = ?", (tid0,)
            )
        )
        from nika.runtime.history_view import HISTORY_CACHE

        HISTORY_CACHE.clear()
    finally:
        await ledger.close()

    # Reopen (cold process): first read backfills tid0, second read uses zero raw event reads.
    ledger2 = NikaLedger(db_path)
    bus2 = OutputEventBus(ledger2)
    client = await _client(ledger2, bus2)
    try:
        r1 = await client.get("/api/threads/web:proj/history")
        assert r1.status_code == 200
        assert len(r1.json()["turns"]) == 2
        await ledger2.drain_projection_tasks()
        raw = sqlite3.connect(db_path)
        try:
            cnt = raw.execute(
                "SELECT COUNT(*) FROM turn_projections WHERE thread_key='web:proj'"
            ).fetchone()[0]
        finally:
            raw.close()
        assert cnt == 2


        def _forbid(*a: Any, **k: Any) -> Any:
            raise AssertionError("hot projected read must not scan raw output_events")

        ledger2._read_events_for_tasks_sync = _forbid  # type: ignore[method-assign]
        r2 = await client.get("/api/threads/web:proj/history")
        assert r2.status_code == 200
        assert r2.json()["turns"] == r1.json()["turns"]
        assert r2.json()["events"] == r1.json()["events"]
    finally:
        await client.aclose()
        await ledger2.close()


async def test_history_panels_and_sync_endpoints(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "sync.db")
    bus = OutputEventBus(ledger)
    client = await _client(ledger, bus)
    try:
        tk = "web:sync"
        await _seed_turn(ledger, bus, tk, 0, terminal=True)
        await ledger.drain_projection_tasks()

        sync_calls = {"n": 0}
        orig_team_q = ledger._read_team_queue_sync

        def _spy(*a: Any, **k: Any) -> Any:
            sync_calls["n"] += 1
            return orig_team_q(*a, **k)

        ledger._read_team_queue_sync = _spy  # type: ignore[method-assign]

        h = (await client.get(f"/api/threads/{tk}/history")).json()
        assert sync_calls["n"] == 0, "first-screen history must skip panel queues"
        assert h["epoch"] == ledger.get_db_epoch()
        assert h["thread_epoch"]
        assert h["latest_seq"] > 0

        p = (await client.get(f"/api/threads/{tk}/panels")).json()
        assert p["thread_epoch"] == h["thread_epoch"]
        assert "agents" in p and "dispatch_tasks" in p
        assert sync_calls["n"] <= 1, "panels must share one team_queue query"

        s0 = (
            await client.get(
                f"/api/threads/{tk}/history/sync",
                params={"thread_epoch": h["thread_epoch"], "since_seq": h["latest_seq"], "since_task_rev": h["task_rev"]},
            )
        ).json()
        assert s0.get("unchanged") is True

        bad = (
            await client.get(
                f"/api/threads/{tk}/history/sync",
                params={"thread_epoch": "stale-epoch", "since_seq": 1},
            )
        ).json()
        assert bad.get("epoch_mismatch") is True
        assert bad["thread_epoch"] == h["thread_epoch"]

        tid1 = await _seed_turn(ledger, bus, tk, 1, terminal=True)
        await ledger.drain_projection_tasks()
        s1 = (
            await client.get(
                f"/api/threads/{tk}/history/sync",
                params={"thread_epoch": h["thread_epoch"], "since_seq": h["latest_seq"], "since_task_rev": h["task_rev"]},
            )
        ).json()
        assert not s1.get("unchanged")
        assert s1["latest_seq"] > h["latest_seq"]
        assert any(t["task_id"] == tid1 for t in s1["turns"])
        # events stays strictly seq > since_seq; settled turn bodies ship once
        # via replace_events (R2-3: no duplicate serialization in events).
        assert all(e["seq"] > h["latest_seq"] for e in s1["events"])
        assert all(e["task_id"] != tid1 for e in s1["events"])
        assert any(
            e["task_id"] == tid1 and e["kind"] == "final"
            for e in s1["replace_events"][tid1]
        )
    finally:
        await client.aclose()
        await ledger.close()


async def test_active_turn_checkpoint_serves_unchanged_reads_incrementally(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "active_ckpt.db")
    bus = OutputEventBus(ledger)
    client = await _client(ledger, bus)
    try:
        tk = "web:active"
        tid = await _seed_turn(ledger, bus, tk, 0, terminal=False, deltas=600)
        r1 = (await client.get(f"/api/threads/{tk}/history")).json()
        await ledger.drain_projection_tasks()

        from nika.runtime import turn_projection as tp

        orig_read = tp.read_task_projection_sync
        calls = {"n": 0}

        def _spy(conn: Any, task: Any, *, after_seq: int = 0) -> Any:
            calls["n"] += 1
            assert after_seq > 0, "checkpointed active turn must only read suffix"
            return orig_read(conn, task, after_seq=after_seq)

        import nika.storage.turn_projection_store as tps

        spied: Any = tps
        spied.read_task_projection_sync = _spy
        try:
            (await client.get(f"/api/threads/{tk}/history")).json()
            assert calls["n"] == 0, "unchanged active checkpoint needs zero raw reads"
            await bus.emit(
                thread_key=tk,
                task_id=tid,
                session_id=r1["turns"][0]["session_id"],
                specialist="main",
                kind="text_delta",
                payload={"step": 1, "delta": "tail"},
            )
            r3 = (await client.get(f"/api/threads/{tk}/history")).json()
            assert calls["n"] == 1
            merged = "".join(
                e["payload"]["delta"]
                for e in r3["events"]
                if e["task_id"] == tid and e["kind"] == "text_delta"
            )
            assert merged.endswith("tail")
        finally:
            spied.read_task_projection_sync = orig_read
    finally:
        await client.aclose()
        await ledger.close()
