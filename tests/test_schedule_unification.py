"""Schedule-on-Watch unification: v11 migration and single-flight gate."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from nika.contracts import TaskStatus
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION
from nika.watch.schedules import ScheduleRunner, register_schedule_tools
from nika.watch.watches import WatchRunner
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    AckModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _seed_v10_db(path: Path) -> None:
    seed = NikaLedger(path)
    asyncio.run(seed.close())
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        DROP INDEX IF EXISTS watches_schedule_idx;
        ALTER TABLE watches DROP COLUMN schedule_id;
        ALTER TABLE watches DROP COLUMN target_source;
        ALTER TABLE watches DROP COLUMN last_run_at;
        INSERT INTO schedules(
            schedule_id, kind, expr, prompt, target_source,
            enabled, last_run_at, next_run_at, created_at
        ) VALUES
            ('sch_cron1', 'cron', '0 9 * * *', 'Daily standup',
             'feishu_dm', 1, NULL, '2026-12-11T09:00:00Z',
             '2026-12-10T00:00:00Z'),
            ('sch_once1', 'once', '2026-12-11T10:00:00Z', 'One reminder',
             'feishu_dm', 1, NULL, '2026-12-11T10:00:00Z',
             '2026-12-10T00:00:00Z'),
            ('sch_off1', 'cron', '0 8 * * *', 'Disabled job',
             'web', 0, '2026-12-10T08:00:00Z', '2026-12-11T08:00:00Z',
             '2026-12-09T00:00:00Z');
        PRAGMA user_version = 10;
        """
    )
    raw.commit()
    raw.close()


async def test_v10_to_v11_migrates_legacy_schedules_into_watches(
    tmp_path: Path,
) -> None:
    assert SCHEMA_VERSION == 19
    db_path = tmp_path / "v10.db"
    await asyncio.to_thread(_seed_v10_db, db_path)
    storage = build_ledger_store(db_path)
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        ver = storage.ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION == 19
        enabled = await storage.ledger.list_schedules()
        assert {s.schedule_id for s in enabled} == {"sch_cron1", "sch_once1"}
        all_scheds = await storage.ledger.list_schedules(include_disabled=True)
        assert len(all_scheds) == 3
        off = next(s for s in all_scheds if s.schedule_id == "sch_off1")
        assert off.enabled is False
        assert off.last_run_at == "2026-12-10T08:00:00Z"

        watches = await storage.ledger.list_watches()
        assert len(watches) == 3
        w_once = await storage.ledger.get_watch("watch_sch_once1")
        assert w_once is not None
        assert w_once.schedule_id == "sch_once1"
        assert w_once.until_expr == "once"
        assert w_once.autonomy == "full"
        w_off = await storage.ledger.get_watch("watch_sch_off1")
        assert w_off is not None and w_off.state == "paused"

        fired = await runner.poll_due(
            now=datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
        )
        assert set(fired) == {"sch_cron1", "sch_once1"}
        remaining = await storage.ledger.list_schedules()
        assert [s.schedule_id for s in remaining] == ["sch_cron1"]
        cron_rec = remaining[0]
        assert cron_rec.next_run_at == "2026-12-12T09:00:00Z"
        assert cron_rec.last_run_at is not None
        t_once = await storage.ledger.get_active_task("cron:sch_once1")
        assert t_once is not None and t_once.prompt == "One reminder"
    finally:
        await sched.close()
        await storage.close()


async def test_due_schedules_uses_index_and_handles_iso_precision(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "idx.db")
    try:
        s1 = await ledger.create_schedule(
            kind="cron",
            expr="0 12 * * *",
            prompt="exact Z",
            next_run_at="2026-12-03T12:00:00Z",
        )
        s2 = await ledger.create_schedule(
            kind="once",
            expr="2026-12-03T12:00:00.500000Z",
            prompt="half",
            next_run_at="2026-12-03T12:00:00.500000Z",
        )
        s3 = await ledger.create_schedule(
            kind="once",
            expr="2026-12-03T12:00:00+00:00",
            prompt="offset",
            next_run_at="2026-12-03T12:00:00+00:00",
        )
        plan = ledger._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM watches "
            "WHERE state IN ('sleeping', 'waiting_event') "
            "AND next_check_at IS NOT NULL AND next_check_at <= ? "
            "AND julianday(next_check_at) <= julianday(?)",
            ("2026-12-03T12:00:00~", "2026-12-03T12:00:00+00:00"),
        ).fetchall()
        assert any("watches_next_check_idx" in str(r[3]) for r in plan), plan

        due0 = await ledger.list_due_schedules("2026-12-03T12:00:00Z")
        assert {s.schedule_id for s in due0} == {s1.schedule_id, s3.schedule_id}
        due1 = await ledger.list_due_schedules("2026-12-03T12:00:00.500000Z")
        assert {s.schedule_id for s in due1} == {
            s1.schedule_id,
            s2.schedule_id,
            s3.schedule_id,
        }
    finally:
        await ledger.close()


async def test_cron_schedule_single_flight_coalesces_overlapping_ticks(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "sf.db")
    rt = NikaToolRuntime()
    register_schedule_tools(rt, storage.ledger)
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), rt))
    runner = WatchRunner(storage.ledger, sched)
    try:
        t0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
        created = await rt.invoke_direct(
            "schedule_ctl",
            {
                "action": "create",
                "kind": "cron",
                "expr": "*/5 * * * *",
                "prompt": "ping",
            },
        )
        assert not created.is_error
        rec = (await storage.ledger.list_schedules())[0]
        sid = rec.schedule_id
        tk = f"cron:{sid}"
        await storage.ledger.advance_schedule(
            sid,
            last_run_at="",
            next_run_at="2026-12-11T09:00:00Z",
            enabled=True,
        )

        # Tick 1 at 09:00 claims the lease and launches turn 1.
        fired1 = await runner.poll_due(now=t0)
        assert fired1 == [sid]
        t1 = await storage.ledger.get_active_task(tk)
        assert t1 is not None
        await storage.ledger.mark_task_running(t1.task_id)

        # Ticks at 09:05 and 09:10 while turn 1 is still running -> no dup,
        # no steer; missed tick sets dirty=1.
        assert await runner.poll_due(now=t0 + timedelta(minutes=5)) == []
        assert await runner.poll_due(now=t0 + timedelta(minutes=10)) == []
        w_mid = await storage.ledger.get_watch_by_schedule(sid)
        assert w_mid is not None and w_mid.dirty is True
        tasks_mid = await storage.ledger.list_tasks_for_thread(tk)
        assert len(tasks_mid) == 1

        # Settle turn 1 at 09:11 -> exactly ONE coalesced follow-up turn.
        await storage.ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        await runner.reconcile_watches(now=t0 + timedelta(minutes=11))
        tasks_after = await storage.ledger.list_tasks_for_thread(tk)
        assert len(tasks_after) == 2
        t2 = tasks_after[-1]
        await asyncio.wait_for(sched._runs.wait_settled(t2.task_id), timeout=5)
        await runner.reconcile_watches(now=t0 + timedelta(minutes=11))
        w_end = await storage.ledger.get_watch_by_schedule(sid)
        assert w_end is not None and w_end.state == "sleeping"
        assert w_end.next_check_at is not None
        assert w_end.next_check_at > "2026-12-11T09:11"
    finally:
        await sched.close()
        await storage.close()


async def test_schedule_need_decision_is_never_wiped_by_poll(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nd.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    compat = ScheduleRunner(storage.ledger, sched.ingest)
    try:
        rec = await storage.ledger.create_schedule(
            kind="cron",
            expr="* * * * *",
            prompt="needs approval",
            next_run_at="2026-12-11T09:00:00Z",
        )
        sid = rec.schedule_id
        tk = f"cron:{sid}"
        await runner.poll_due(now=datetime(2026, 12, 11, 9, 0, tzinfo=UTC))
        t1 = await storage.ledger.get_active_task(tk)
        assert t1 is not None
        await storage.ledger.mark_task_plan_pending(t1.task_id, '{"goal":"g"}')
        await storage.ledger.set_task_status(
            t1.task_id, TaskStatus.NEED_DECISION
        )

        for minute in (1, 2, 3):
            now = datetime(2026, 12, 11, 9, minute, tzinfo=UTC)
            assert await runner.poll_due(now=now) == []
            assert await compat.poll_due(now=now) == []
        still = await storage.ledger.get_task(t1.task_id)
        assert still is not None
        assert still.status == TaskStatus.NEED_DECISION
        assert still.pending_approval_scope == "plan_approval"
        tasks = await storage.ledger.list_tasks_for_thread(tk)
        assert len(tasks) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_once_schedule_fires_once_and_appears_in_watches_api(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "once.db")
    rt = NikaToolRuntime()
    register_schedule_tools(rt, storage.ledger)
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), rt))
    runner = WatchRunner(storage.ledger, sched)
    rt.watch_runner = runner
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset({"ou_owner"})
            ),
            auth=auth,
            ledger=storage.ledger,
            scheduler=sched,
        )
    )
    try:
        rec = await storage.ledger.create_schedule(
            kind="once",
            expr="2026-12-11T10:00:00Z",
            prompt="remind me once",
            next_run_at="2026-12-11T10:00:00Z",
        )
        sid = rec.schedule_id
        now = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
        assert await runner.poll_due(now=now) == [sid]
        # Hidden immediately from enabled schedules (legacy enabled=0).
        assert await storage.ledger.list_schedules() == ()
        assert await runner.poll_due(now=now + timedelta(minutes=1)) == []
        t1 = await storage.ledger.get_active_task(f"cron:{sid}")
        assert t1 is not None
        await asyncio.wait_for(sched._runs.wait_settled(t1.task_id), timeout=5)
        await runner.reconcile_watches(now=now + timedelta(minutes=1))
        w = await storage.ledger.get_watch_by_schedule(sid)
        assert w is not None and w.state == "done" and w.lease_task_id is None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            res = await client.get("/api/watches")
            assert res.status_code == 200
            items = res.json()["watches"]
            assert any(
                i["kind"] == "schedule" and i["schedule_id"] == sid
                for i in items
            )

        # schedule_ctl pause / resume / delete still work through the facade.
        c2 = await rt.invoke_direct(
            "schedule_ctl",
            {
                "action": "create",
                "kind": "cron",
                "expr": "0 9 * * *",
                "prompt": "daily",
            },
        )
        assert not c2.is_error
        sid2 = (await storage.ledger.list_schedules())[0].schedule_id
        p = await rt.invoke_direct(
            "schedule_ctl", {"action": "pause", "schedule_id": sid2}
        )
        assert not p.is_error
        assert await storage.ledger.list_schedules() == ()
        r = await rt.invoke_direct(
            "schedule_ctl", {"action": "resume", "schedule_id": sid2}
        )
        assert not r.is_error
        assert len(await storage.ledger.list_schedules()) == 1
        d = await rt.invoke_direct(
            "schedule_ctl", {"action": "delete", "schedule_id": sid2}
        )
        assert not d.is_error
        assert await storage.ledger.get_watch_by_schedule(sid2) is None
    finally:
        await sched.close()
        await storage.close()


def test_watch_fsm_bfs_covers_once_and_cron_schedules() -> None:
    from nika.storage.watch_fsm import WatchSnapshot, step_watch

    for kind in ("once", "cron"):
        start = WatchSnapshot(state="sleeping", schedule_kind=kind)
        seen: set[WatchSnapshot] = set()
        queue: deque[WatchSnapshot] = deque([start])
        events = (
            "timer_tick",
            "event_new",
            "claim_wake",
            "settle_done",
            "settle_failed",
            "settle_need_decision",
            "human_decision",
            "pause",
            "resume",
        )
        while queue:
            snap = queue.popleft()
            if snap in seen:
                continue
            seen.add(snap)
            for ev in events:
                ev_name = "human_decide" if ev == "human_decision" else ev
                tr = step_watch(snap, ev_name)
                nxt = tr.snap
                if (
                    kind == "once"
                    and snap.state == "done"
                    and snap.lease == "none"
                    and ev_name != "resume"
                ):
                    assert not tr.wake
                    assert nxt.state == "done"
                if kind == "once" and snap.state == "need_decision":
                    if ev_name == "human_decide":
                        assert nxt.state == "done" and nxt.lease == "running"
                        settled = step_watch(nxt, "settle_done").snap
                        assert settled.state == "done"
                        assert settled.lease == "none"
                    elif ev_name in (
                        "settle_done",
                        "settle_failed",
                        "timer_tick",
                    ):
                        assert nxt.state == "need_decision"
                if kind == "cron" and snap.state == "active":
                    if ev_name in ("timer_tick", "event_new", "event_dup"):
                        assert not tr.wake
                    if ev_name in ("timer_tick", "event_new"):
                        assert nxt.dirty is True
                if nxt.lease == "running":
                    assert nxt.state in ("active", "done")
                if tr.wake:
                    queue.append(step_watch(nxt, "claim_wake").snap)
                queue.append(nxt)
        # Once reaches done+lease=none; cron reaches active+dirty+lease=running.
        if kind == "once":
            assert any(
                s.state == "done" and s.lease == "none" for s in seen
            )
        else:
            assert any(
                s.state == "active" and s.dirty and s.lease == "running"
                for s in seen
            )


async def test_standalone_schedule_runner_with_scheduler_ingest_no_double_fire(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "compat_sched.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    compat = ScheduleRunner(storage.ledger, sched.ingest)
    try:
        rec = await storage.ledger.create_schedule(
            kind="once",
            expr="2026-12-11T12:00:00Z",
            prompt="hello compat",
            next_run_at="2026-12-11T12:00:00Z",
        )
        fired = await compat.poll_due(
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
        )
        assert fired == [rec.schedule_id]
        task = await storage.ledger.get_active_task(f"cron:{rec.schedule_id}")
        assert task is not None
        settled = await asyncio.wait_for(
            sched._runs.wait_settled(task.task_id), timeout=5
        )
        assert settled is not None and settled.status == TaskStatus.DONE
        tasks = await storage.ledger.list_tasks_for_thread(
            f"cron:{rec.schedule_id}"
        )
        assert len(tasks) == 1
    finally:
        await sched.close()
        await storage.close()
