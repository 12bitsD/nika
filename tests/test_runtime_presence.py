"""Runtime presence regressions: sidebar activity, cross-card AgentBar & roster (#71)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import httpx
from nextloop import EventType, NewEvent, SurfaceOp

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.dispatch_view import build_dispatch_board
from nika.runtime.events import OutputEventBus
from nika.runtime.message_context import queue_rows_to_messages
from nika.runtime.team_ops import _format_roster_entry
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_client_api import _card_agents_payload
from tests.support import build_ledger_store


class _NoopScheduler:
    pass


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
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


async def _seed_thread(ledger: NikaLedger, tk: str) -> Any:
    res = await ledger.accept_ingress(
        IngressEnvelope(
            f"ev-{tk}",
            "web",
            tk,
            f"hello {tk}",
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert res.task is not None
    return res.task


async def _add_dispatch(
    ledger: NikaLedger,
    tk: str,
    parent_id: str,
    spec: SpecialistId,
    prompt: str,
) -> Any:
    return await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=parent_id,
            origin_event_id=None,
            origin_call_id=f"call-{spec.value}-{prompt}",
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist=spec,
            depth=1,
            prompt=prompt,
            async_wait=True,
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )


async def test_sidebar_activity_covers_queued_only_and_parallel_settle(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "presence.db"
    storage = build_ledger_store(db_path)
    ledger = storage.ledger
    bus = OutputEventBus(ledger)
    app = _make_app(ledger, bus)

    # Card A: two parallel dispatches running; only one holds active_task_id.
    pa = await _seed_thread(ledger, "web:a")
    await ledger.mark_task_running(pa.task_id)
    await ledger.set_task_status(pa.task_id, TaskStatus.DONE)
    da = await _add_dispatch(ledger, "web:a", pa.task_id, SpecialistId.CODER, "run A")
    db = await _add_dispatch(ledger, "web:a", pa.task_id, SpecialistId.EVAL, "eval A")
    assert await ledger.mark_task_running(da.task_id)
    assert await ledger.mark_task_running(db.task_id)

    # Card B: specialist busy on A, only queued dispatches here.
    pb = await _seed_thread(ledger, "web:b")
    await ledger.mark_task_running(pb.task_id)
    await ledger.set_task_status(pb.task_id, TaskStatus.DONE)
    await _add_dispatch(ledger, "web:b", pb.task_id, SpecialistId.CODER, "queued B1")
    await _add_dispatch(ledger, "web:b", pb.task_id, SpecialistId.EVAL, "queued B2")
    grp = await ledger.create_thread_group("进行中")
    await ledger.set_thread_group("web:b", grp.group_id)

    # Settle the task holding the single-slot lock on A while coder keeps running.
    await ledger.set_task_status(da.task_id, TaskStatus.DONE)
    th_a = await ledger.get_thread("web:a")
    th_b = await ledger.get_thread("web:b")
    assert th_a is not None and th_a.active_task_id is None
    assert th_b is not None and th_b.active_task_id is None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        r = await client.get("/api/threads")
        assert r.status_code == 200
        rows = {t["thread_key"]: t for t in r.json()["threads"]}
        assert rows["web:a"]["activity_state"] == "running"
        assert rows["web:a"]["running_specs"] == ["eval"]
        assert rows["web:b"]["activity_state"] == "queued"
        assert rows["web:b"]["queued_count"] == 2
        groups = {g["group_id"]: g for g in r.json()["groups"]}
        assert groups[grp.group_id]["active_count"] == 1


async def test_activity_endpoint_skips_prompt_scan_and_uses_status_index(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    db_path = tmp_path / "activity_idx.db"
    storage = build_ledger_store(db_path)
    ledger = storage.ledger
    bus = OutputEventBus(ledger)
    p = await _seed_thread(ledger, "web:act")
    await ledger.mark_task_running(p.task_id)

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("fields=activity must not scan prompts")

    monkeypatch.setattr(ledger, "first_prompts_for_threads", _boom)
    app = _make_app(ledger, bus)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        r = await client.get("/api/threads?fields=activity")
        assert r.status_code == 200
        data = r.json()
        assert data["activity"]["web:act"]["activity_state"] == "running"
        assert data["activity"]["web:act"]["running_specs"] == ["main"]

    raw = sqlite3.connect(db_path)
    try:
        plan = raw.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT t.thread_key, t.specialist, t.status, "
            "th.group_id, th.archived_at "
            "FROM tasks t JOIN threads th ON th.thread_key = t.thread_key "
            "WHERE t.status IN "
            "('running', 'need_decision', 'blocked', 'queued') "
            "AND t.kind != 'consult' AND th.purged_at IS NULL"
        ).fetchall()
        plan_text = " ".join(str(row[-1]) for row in plan)
        assert "tasks_status_created_idx" in plan_text
        assert "SCAN t\n" not in plan_text and "SCAN tasks" not in plan_text
    finally:
        raw.close()


async def test_card_agents_cross_card_busy_and_etag_changes(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "agents.db")
    ledger = storage.ledger
    bus = OutputEventBus(ledger)
    app = _make_app(ledger, bus)

    pa = await _seed_thread(ledger, "web:cardA")
    pb = await _seed_thread(ledger, "web:cardB")
    await ledger.mark_task_running(pa.task_id)
    await ledger.set_task_status(pa.task_id, TaskStatus.DONE)
    await ledger.mark_task_running(pb.task_id)
    await ledger.set_task_status(pb.task_id, TaskStatus.DONE)

    remote = await _add_dispatch(
        ledger, "web:cardA", pa.task_id, SpecialistId.CODER, "remote job"
    )
    await _add_dispatch(
        ledger, "web:cardB", pb.task_id, SpecialistId.CODER, "local queued"
    )
    assert await ledger.mark_task_running(remote.task_id)

    agents_b = await _card_agents_payload(ledger, tk="web:cardB", focus="main")
    coder_b = next(a for a in agents_b if a["specialist"] == "coder")
    assert coder_b["status"] == "queued"
    assert coder_b["busy_elsewhere"] is True
    assert coder_b["global_status"] == "running"
    assert coder_b["running_thread_key"] == "web:cardA"
    assert coder_b["queue_position"] == 1
    assert coder_b["ahead_count"] == 0

    # Same-card running + newer queued must surface running, not busy_elsewhere.
    local2 = await _add_dispatch(
        ledger, "web:cardB", pb.task_id, SpecialistId.EVAL, "eval local"
    )
    assert await ledger.mark_task_running(local2.task_id)
    local3 = await _add_dispatch(
        ledger, "web:cardB", pb.task_id, SpecialistId.EVAL, "eval queued behind"
    )
    assert local3.status == TaskStatus.QUEUED
    agents_b2 = await _card_agents_payload(ledger, tk="web:cardB", focus="main")
    eval_b = next(a for a in agents_b2 if a["specialist"] == "eval")
    assert eval_b["status"] == "running"
    assert not eval_b.get("busy_elsewhere")

    # /history ETag must change when cross-card busy flips, even if card A untouched.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        r1 = await client.get("/api/threads/web:cardB/history")
        etag1 = r1.headers["etag"]
        await ledger.set_task_status(remote.task_id, TaskStatus.DONE)
        r2 = await client.get(
            "/api/threads/web:cardB/history",
            headers={"If-None-Match": etag1},
        )
        assert r2.status_code == 304
        fresh = await client.get("/api/threads/web:cardB/history?agents_only=1")
        coder_after = next(
            a for a in fresh.json()["agents"] if a["specialist"] == "coder"
        )
        assert coder_after["status"] == "queued"
        assert not coder_after.get("busy_elsewhere")


async def test_roster_shows_global_busy_receipt_over_local_queued(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "roster.db")
    ledger = storage.ledger
    pa = await _seed_thread(ledger, "web:rA")
    pb = await _seed_thread(ledger, "web:rB")
    await ledger.mark_task_running(pa.task_id)
    await ledger.set_task_status(pa.task_id, TaskStatus.DONE)
    await ledger.mark_task_running(pb.task_id)
    await ledger.set_task_status(pb.task_id, TaskStatus.DONE)
    remote = await _add_dispatch(
        ledger, "web:rA", pa.task_id, SpecialistId.CODER, "heavy audit on A"
    )
    local = await _add_dispatch(
        ledger, "web:rB", pb.task_id, SpecialistId.CODER, "queued on B"
    )
    assert await ledger.mark_task_running(remote.task_id)

    store = storage.store
    await store.attach_writer_checked(
        remote.session_id,
        None,  # type: ignore[arg-type]
        initial_events=[
            NewEvent(
                event_type=EventType.STEP_START,
                turn=1,
                step=3,
                surface_op=SurfaceOp.NONE,
                payload={},
            )
        ],
    )
    snaps = await ledger.list_team_queue_snapshots(["coder"], limit=10)
    queue = queue_rows_to_messages(snaps["coder"])
    lines = await _format_roster_entry(
        store, "coder", local, queue, thread_key="web:rB"
    )
    text = "\n".join(lines)
    assert "status=queued （本卡第 1 位" in text
    assert "local_queued:" in text
    assert "other_cards_running:" in text
    assert "不阻塞本卡" in text
    assert "[execution_receipt:" in text


async def test_history_etag_stable_across_remote_queue_and_agents_only_fresh(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "etag_full.db")
    ledger = storage.ledger
    bus = OutputEventBus(ledger)
    app = _make_app(ledger, bus)
    pa = await _seed_thread(ledger, "web:eA")
    pb = await _seed_thread(ledger, "web:eB")
    await ledger.mark_task_running(pa.task_id)
    await ledger.set_task_status(pa.task_id, TaskStatus.DONE)
    await ledger.mark_task_running(pb.task_id)
    await ledger.set_task_status(pb.task_id, TaskStatus.DONE)
    r1 = await _add_dispatch(
        ledger, "web:eA", pa.task_id, SpecialistId.CODER, "job alpha"
    )
    r2 = await _add_dispatch(
        ledger, "web:eA", pa.task_id, SpecialistId.EVAL, "job beta"
    )
    assert await ledger.mark_task_running(r1.task_id)
    assert await ledger.mark_task_running(r2.task_id)
    await _add_dispatch(
        ledger, "web:eB", pb.task_id, SpecialistId.CODER, "local wait 1"
    )
    await _add_dispatch(
        ledger, "web:eB", pb.task_id, SpecialistId.EVAL, "local eval wait 1"
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        first = await client.get("/api/threads/web:eB/history")
        etag = first.headers["etag"]
        # Remote-card queue changes must NOT bust card B's /history 304
        # (per-thread task_rev avoids cross-card transcript re-downloads).
        await ledger.set_task_status(r1.task_id, TaskStatus.DONE)
        r3 = await _add_dispatch(
            ledger, "web:eA", pa.task_id, SpecialistId.CODER, "job gamma"
        )
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET status = 'running', "
                "created_at = '2000-01-01T00:00:00+00:00' WHERE task_id = ?",
                (r3.task_id,),
            )
        )
        still = await client.get(
            "/api/threads/web:eB/history", headers={"If-None-Match": etag}
        )
        assert still.status_code == 304
        # Local task-table changes on card B bump its task_rev so status-only
        # mutations (queue delete/cancel) never leave ghost turns on clients.
        await _add_dispatch(
            ledger, "web:eB", pb.task_id, SpecialistId.EVAL, "local eval wait 2"
        )
        local_changed = await client.get(
            "/api/threads/web:eB/history", headers={"If-None-Match": etag}
        )
        assert local_changed.status_code == 200
        # Lightweight agents_only endpoint bypasses cache and returns fresh presence.
        fresh = await client.get("/api/threads/web:eB/history?agents_only=1")
        assert fresh.status_code == 200
        assert "no-cache" in fresh.headers["cache-control"]
        agents = {a["specialist"]: a for a in fresh.json()["agents"]}
        assert agents["coder"]["running_preview"].startswith("job gamma")
        assert agents["eval"]["local_queued_count"] == 2


async def test_dispatch_board_unified_agents_share_queue_snapshots(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "unified_agents.db")
    ledger = storage.ledger
    try:
        pa = await _seed_thread(ledger, "web:cardA")
        pb = await _seed_thread(ledger, "web:cardB")
        await ledger.mark_task_running(pa.task_id)
        await ledger.set_task_status(pa.task_id, TaskStatus.DONE)
        await ledger.mark_task_running(pb.task_id)
        await ledger.set_task_status(pb.task_id, TaskStatus.DONE)

        old_coder = await _add_dispatch(
            ledger, "web:cardB", pb.task_id, SpecialistId.CODER, "old local"
        )
        await ledger.mark_task_running(old_coder.task_id)
        await ledger.set_task_status(old_coder.task_id, TaskStatus.DONE)

        remote_coder = await _add_dispatch(
            ledger, "web:cardA", pa.task_id, SpecialistId.CODER, "remote audit"
        )
        assert await ledger.mark_task_running(remote_coder.task_id)
        local_eval = await _add_dispatch(
            ledger, "web:cardB", pb.task_id, SpecialistId.EVAL, "local eval"
        )
        assert await ledger.mark_task_running(local_eval.task_id)

        snap_specs: list[list[str]] = []
        orig_snaps = ledger.list_team_queue_snapshots

        async def _spy(specs: list[str], **kw: Any) -> Any:
            snap_specs.append(sorted(specs))
            return await orig_snaps(specs, **kw)

        spied: Any = ledger
        spied.list_team_queue_snapshots = _spy
        board = await build_dispatch_board(
            ledger, "web:cardB", focus="main", include_agents=True
        )
        assert {t["specialist"] for t in board["dispatch_tasks"]} == {"eval"}
        agents = {a["specialist"]: a for a in board["agents"]}
        assert agents["coder"]["busy_elsewhere"] is True
        assert agents["coder"]["running_thread_key"] == "web:cardA"
        assert agents["eval"]["status"] == "running"
        # coder + eval resolved in a single batch, zero duplicate SQL.
        assert snap_specs == [["coder", "eval"]]
    finally:
        await storage.close()


async def test_open_activity_and_sidebar_ignore_settled_blocked(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "blocked_activity.db")
    ledger = storage.ledger
    app = _make_app(ledger, OutputEventBus(ledger))
    try:
        parent = await _seed_thread(ledger, "web:blocked_card")
        def _assign_group(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO thread_groups (group_id, name, created_at) "
                "VALUES (?, ?, ?)",
                ("grp_blocked", "受阻组", "2026-12-11T00:00:00+00:00"),
            )
            conn.execute(
                "UPDATE threads SET group_id = ? WHERE thread_key = ?",
                ("grp_blocked", "web:blocked_card"),
            )

        await ledger._run_write(_assign_group)
        await ledger.mark_task_running(parent.task_id)
        await ledger.set_task_status(parent.task_id, TaskStatus.DONE)
        blocked = await _add_dispatch(
            ledger,
            "web:blocked_card",
            parent.task_id,
            SpecialistId.CODER,
            "blocked job",
        )
        await ledger.mark_task_running(blocked.task_id)
        await ledger.record_report(
            blocked.task_id, ReportStatus.BLOCKED, "等待外部接口恢复"
        )
        await ledger.set_task_status(blocked.task_id, TaskStatus.BLOCKED)

        by_thread, group_active = await ledger.get_open_activity()
        act = by_thread.get("web:blocked_card")
        assert act is None or (
            act.running == 0 and act.queued == 0 and act.waiting == 0
        )
        assert group_active.get("grp_blocked", 0) == 0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r = await client.get("/api/threads")
            row = next(
                t
                for t in r.json()["threads"]
                if t["thread_key"] == "web:blocked_card"
            )
            assert row["activity_state"] == "idle"
            assert row["has_waiting"] is False
            assert row["waiting_count"] == 0
    finally:
        await storage.close()


async def test_history_304_short_circuits_before_cross_card_queue_sql(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "etag_304.db")
    ledger = storage.ledger
    app = _make_app(ledger, OutputEventBus(ledger))
    try:
        parent = await _seed_thread(ledger, "web:etag_card")
        await ledger.mark_task_running(parent.task_id)
        await ledger.set_task_status(parent.task_id, TaskStatus.DONE)
        coder = await _add_dispatch(
            ledger,
            "web:etag_card",
            parent.task_id,
            SpecialistId.CODER,
            "queued job",
        )
        await ledger.set_task_status(coder.task_id, TaskStatus.DONE)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            first = await client.get("/api/threads/web:etag_card/history")
            assert first.status_code == 200
            etag = first.headers["etag"]

            calls = {"snaps": 0, "agents": 0, "sync_snaps": 0, "sync_agents": 0}
            orig_snaps = ledger.list_team_queue_snapshots
            orig_agents = ledger.get_card_agents
            orig_sync_snaps = ledger._read_team_queue_sync
            orig_sync_agents = ledger._read_card_agents_sync

            async def _spy_snaps(*a: Any, **k: Any) -> Any:
                calls["snaps"] += 1
                return await orig_snaps(*a, **k)

            async def _spy_agents(*a: Any, **k: Any) -> Any:
                calls["agents"] += 1
                return await orig_agents(*a, **k)

            def _spy_sync_snaps(*a: Any, **k: Any) -> Any:
                calls["sync_snaps"] += 1
                return orig_sync_snaps(*a, **k)

            def _spy_sync_agents(*a: Any, **k: Any) -> Any:
                calls["sync_agents"] += 1
                return orig_sync_agents(*a, **k)

            spied: Any = ledger
            spied.list_team_queue_snapshots = _spy_snaps
            spied.get_card_agents = _spy_agents
            spied._read_team_queue_sync = _spy_sync_snaps
            spied._read_card_agents_sync = _spy_sync_agents
            r304 = await client.get(
                "/api/threads/web:etag_card/history",
                headers={"If-None-Match": etag},
            )
            assert r304.status_code == 304
            assert calls == {
                "snaps": 0, "agents": 0, "sync_snaps": 0, "sync_agents": 0,
            }

            r_agents = await client.get(
                "/api/threads/web:etag_card/history?agents_only=1"
            )
            assert r_agents.status_code == 200
            assert calls["snaps"] + calls["sync_snaps"] == 1
            assert calls["agents"] + calls["sync_agents"] == 1
    finally:
        await storage.close()
