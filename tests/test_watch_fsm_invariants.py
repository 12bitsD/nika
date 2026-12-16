"""Exhaustive BFS model-checking invariants for the Watch lifecycle FSM."""

from __future__ import annotations

from collections import deque
from pathlib import Path

from nika.storage.watch_fsm import (
    TERMINAL_WATCH_STATES,
    WatchSnapshot,
    step_watch,
)

WATCH_EVENTS = (
    "event_dup",
    "timer_tick",
    "event_new",
    "claim_wake",
    "settle_need_decision",
    "settle_done",
    "settle_failed",
    "evaluate_until",
    "human_decide",
    "pause",
    "resume",
    "rollback_wake",
    "orphan_lease",
    "boot_recover",
)


def _key(s: WatchSnapshot) -> tuple[object, ...]:
    return (
        s.state,
        s.dirty,
        s.lease,
        s.until_true,
        s.fails,
        s.has_timer,
        s.schedule_kind,
        s.budget_exhausted,
        s.has_woken,
    )


def _initial_states() -> list[WatchSnapshot]:
    return [
        WatchSnapshot(
            state="sleeping",
            dirty=False,
            lease="none",
            until_true=u,
            has_timer=ht,
            schedule_kind=sk,
        )
        for u in (False, True)
        for ht in (False, True)
        for sk in ("", "once", "cron")
    ]


def _bfs_with_parents() -> tuple[dict[tuple[object, ...], WatchSnapshot], dict]:
    init = _initial_states()
    snaps: dict[tuple[object, ...], WatchSnapshot] = {}
    parent: dict[tuple[object, ...], tuple[tuple[object, ...], str] | None] = {}
    q: deque[WatchSnapshot] = deque(init)
    for s in init:
        k = _key(s)
        snaps[k] = s
        parent[k] = None
    while q:
        snap = q.popleft()
        sk = _key(snap)
        for ev in WATCH_EVENTS:
            ns = step_watch(snap, ev).snap
            nk = _key(ns)
            if nk not in parent:
                parent[nk] = (sk, ev)
                snaps[nk] = ns
                q.append(ns)
    return snaps, parent


def _trace(parent: dict, end: tuple[object, ...], last_ev: str) -> list[str]:
    path = [last_ev]
    cur = end
    while parent[cur] is not None:
        prev, ev = parent[cur]
        path.append(ev)
        cur = prev
    return list(reversed(path))


def test_watch_terminal_states_are_absorbing_except_explicit_resume() -> None:
    """INV-4: done/paused/failed never wake or change state without resume."""
    snaps, parent = _bfs_with_parents()
    assert len(snaps) >= 100

    violations: list[dict[str, object]] = []
    running_terminal: list[tuple[object, ...]] = []
    for key, snap in snaps.items():
        if snap.state not in TERMINAL_WATCH_STATES:
            continue
        if snap.lease == "running":
            running_terminal.append(key)
        for ev in WATCH_EVENTS:
            if ev == "resume":
                continue
            tr = step_watch(snap, ev)
            if tr.wake or tr.snap.state != snap.state:
                violations.append(
                    {
                        "trace": _trace(parent, key, ev),
                        "from": (snap.state, snap.lease),
                        "to": (tr.snap.state, tr.snap.lease),
                        "wake": tr.wake,
                    }
                )
    assert not running_terminal, (
        f"terminal state with running lease: {running_terminal[:3]}"
    )
    assert not violations, f"terminal absorption violated: {violations[:3]}"


def test_once_watch_need_decision_is_not_prematurely_done() -> None:
    """Shortest counterexample from audit: claim_wake -> settle_need_decision."""
    s0 = WatchSnapshot(state="sleeping", schedule_kind="once")
    claimed = step_watch(s0, "claim_wake").snap
    assert claimed.lease == "running"
    assert claimed.state == "active"

    nd = step_watch(claimed, "settle_need_decision").snap
    assert nd.state == "need_decision"

    resumed = step_watch(nd, "human_decide").snap
    assert resumed.state == "active" and resumed.lease == "running"

    settled = step_watch(resumed, "settle_done").snap
    assert settled.state == "done" and settled.lease == "none"
    for ev in WATCH_EVENTS:
        if ev == "resume":
            continue
        after = step_watch(settled, ev)
        assert after.snap.state == "done" and not after.wake


def test_cancelled_watch_is_not_resurrected_by_late_rollback_or_settle() -> (
    None
):
    s0 = WatchSnapshot(state="sleeping", schedule_kind="cron")
    running = step_watch(s0, "claim_wake").snap
    cancelled = step_watch(running, "pause").snap
    assert cancelled.state == "paused"
    for ev in (
        "rollback_wake",
        "settle_done",
        "settle_failed",
        "settle_need_decision",
    ):
        stale = WatchSnapshot(
            state=cancelled.state, lease="running", schedule_kind="cron"
        )
        tr = step_watch(stale, ev)
        assert tr.snap.state == "paused", f"{ev} resurrected paused watch"
        assert not tr.wake and not tr.release_lease


async def test_once_schedule_need_decision_then_done_without_revival(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    from nika.contracts import TaskStatus
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "once_nd.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        rec = await storage.ledger.create_schedule(
            kind="once",
            expr="2026-12-11T10:00:00Z",
            prompt="once decision check",
            next_run_at="2026-12-11T10:00:00Z",
        )
        now = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
        await runner.poll_due(now=now)
        w0 = await storage.ledger.get_watch_by_schedule(rec.schedule_id)
        assert w0 is not None and w0.state == "active" and w0.lease_task_id

        await storage.ledger.set_task_status(
            w0.lease_task_id, TaskStatus.NEED_DECISION
        )
        await runner.reconcile_watches(now=now + timedelta(seconds=10))
        w1 = await storage.ledger.get_watch_by_schedule(rec.schedule_id)
        assert w1 is not None and w1.state == "need_decision"

        await storage.ledger.set_task_status(w0.lease_task_id, TaskStatus.DONE)
        await runner.reconcile_watches(now=now + timedelta(seconds=20))
        w2 = await storage.ledger.get_watch_by_schedule(rec.schedule_id)
        assert w2 is not None and w2.state == "done"
        assert w2.lease_task_id is None

        await runner.reconcile_watches(now=now + timedelta(minutes=5))
        await runner.poll_due(now=now + timedelta(minutes=5))
        w3 = await storage.ledger.get_watch_by_schedule(rec.schedule_id)
        assert w3 is not None and w3.state == "done"
    finally:
        await sched.close()
        await storage.close()
