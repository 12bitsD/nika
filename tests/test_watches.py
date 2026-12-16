"""Watch kernel: predicate DSL, durable ledger, single-flight wake gate."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from nextloop import utc_now

from nika.contracts import TaskKind, TaskStatus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.storage.watch_expr import evaluate, parse_expr, validate_expr


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def test_watch_expr_evaluates_paths_literals_and_operators() -> None:
    facts = {
        "count": 0,
        "exit_code": 0,
        "kind": "check_run.completed",
        "conclusion": "failure",
        "data": {"status": "finished", "items": [{"id": 7}]},
        "event": {"action": "opened"},
    }
    assert evaluate("count == 0 && exit_code == 0", facts)
    assert evaluate(parse_expr("count == 0 && exit_code == 0"), facts)
    assert evaluate(
        "kind == 'check_run.completed' && conclusion == 'failure'", facts
    )
    assert evaluate("data.status in ['finished', 'failed']", facts)
    assert evaluate("data.status not in ['queued']", facts)
    assert evaluate("event.action == 'opened'", facts)
    assert evaluate("data.items[0].id == 7", facts)
    assert evaluate("missing.path == null", facts)
    assert evaluate("!(count > 5) || conclusion == 'success'", facts)
    assert evaluate("kind startswith 'check_run.'", facts)
    assert evaluate("kind endswith 'completed'", facts)
    assert evaluate("data.items[0] contains 7", facts) is False
    assert evaluate("[1, 2, 3] contains 2", facts)
    # Type mismatches never raise; strict bool/number separation.
    assert evaluate("count < 'abc'", facts) is False
    assert evaluate("count == true", facts) is False
    assert evaluate("missing.path > 1", facts) is False


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "__import__('os')",
        "a b",
        "a == ",
        "(" * 12 + "true" + ")" * 12,
        "x" * 5000,
        "[" + ", ".join(str(i) for i in range(70)) + "] contains 1",
        " && ".join(["true"] * 40),
        "a[-1] == 1",
    ],
)
def test_watch_expr_rejects_invalid_or_unbounded_syntax(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_expr(bad)


async def test_watch_crud_cursor_work_claim_and_events(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "watch.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="Issue sweeper",
            goal="Resolve open issues",
            wake_spec={"interval_sec": 600},
            until_expr="count == 0",
            check_spec={"argv": ["true"]},
        )
        assert w.state == "sleeping"
        assert w.max_wakes == 0 and w.token_budget == 0
        fetched = await ledger.get_watch(w.watch_id)
        assert fetched is not None and fetched.goal == "Resolve open issues"

        with pytest.raises(ValueError):
            await ledger.create_watch(
                owner_thread_key="web:owner",
                name="bad",
                goal="bad",
                match_expr="import os",
            )

        updated = await ledger.merge_watch_cursor(
            w.watch_id, {"since": "2026-12-11"}, standing_note="Draft PRs only"
        )
        assert updated is not None
        assert updated.cursor == {"since": "2026-12-11"}
        assert updated.standing_notes == ["Draft PRs only"]

        claimed, keys = await ledger.claim_watch_work(
            w.watch_id, "issue:18", {"status": "in_progress"}
        )
        assert claimed is True and keys["issue:18"]["status"] == "in_progress"
        claimed2, keys2 = await ledger.claim_watch_work(
            w.watch_id, "issue:18", {"status": "done"}
        )
        assert claimed2 is False
        assert keys2["issue:18"]["status"] == "in_progress"

        inserted = await ledger.insert_watch_event(
            source="github",
            kind="issues",
            payload={"id": 18},
            dedup_key="gh:issue:18:v1",
            watch_id=w.watch_id,
        )
        dup = await ledger.insert_watch_event(
            source="github",
            kind="issues",
            payload={"id": 18},
            dedup_key="gh:issue:18:v1",
            watch_id=w.watch_id,
        )
        assert inserted is True and dup is False

        now = datetime.now(UTC)
        await ledger.update_watch_state(
            w.watch_id,
            "sleeping",
            next_check_at=_iso(now - timedelta(seconds=1)),
        )
        due = await ledger.list_due_watches(_iso(now))
        assert [x.watch_id for x in due] == [w.watch_id]
        earlier = _iso(now - timedelta(seconds=5))
        assert await ledger.list_due_watches(earlier) == ()
    finally:
        await ledger.close()


async def test_try_wake_watch_single_flight_coalesce_and_gate(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "wake.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI watch",
            goal="Watch CI",
            state="sleeping",
        )
        t1 = await ledger.try_wake_watch(w.watch_id, "timer", "wake 1")
        assert t1 is not None
        assert t1.watch_id == w.watch_id
        assert t1.thread_key == f"watch:{w.watch_id}"
        assert t1.status == TaskStatus.QUEUED
        w1 = await ledger.get_watch(w.watch_id)
        assert w1 is not None
        assert w1.state == "active" and w1.wake_count == 1
        assert w1.lease_task_id == t1.task_id

        # Burst of 50 events while active coalesces into dirty=1, capped at 20.
        results = await asyncio.gather(
            *(
                ledger.try_wake_watch(w.watch_id, f"event:{i}", "wake dup")
                for i in range(50)
            )
        )
        assert all(r is None for r in results)
        w2 = await ledger.get_watch(w.watch_id)
        assert w2 is not None
        assert w2.dirty is True
        assert len(w2.wake_reasons) == 20
        assert w2.wake_reasons[-1] == "event:49"
        assert w2.wake_count == 1

        # Settle turn 1 -> sleeping, then dirty follow-up reuses main session.
        await ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        await ledger.update_watch_state(
            w.watch_id,
            "sleeping",
            next_check_at=_iso(datetime.now(UTC) + timedelta(minutes=10)),
            release_lease=True,
        )
        t2 = await ledger.try_wake_watch(w.watch_id, "coalesced", "wake 2")
        assert t2 is not None
        assert t2.session_id == t1.session_id
        assert t2.task_id != t1.task_id
        w3 = await ledger.get_watch(w.watch_id)
        assert w3 is not None
        assert w3.wake_count == 2 and not w3.dirty and not w3.wake_reasons

        # need_decision on the turn must NEVER be auto-resumed by wake ticks.
        await ledger.mark_task_plan_pending(t2.task_id, '{"goal":"x"}')
        await ledger.set_task_status(t2.task_id, TaskStatus.NEED_DECISION)
        await ledger.update_watch_state(w.watch_id, "need_decision")
        blocked = await ledger.try_wake_watch(w.watch_id, "timer", "wake 3")
        assert blocked is None
        still = await ledger.get_task(t2.task_id)
        assert still is not None and still.status == TaskStatus.NEED_DECISION
        w4 = await ledger.get_watch(w.watch_id)
        assert w4 is not None and w4.state == "need_decision" and w4.dirty

        # Defense in depth: even if watch state was left sleeping while a
        # need_decision task sits open on the watch thread, wake is blocked.
        await ledger.update_watch_state(
            w.watch_id, "sleeping", release_lease=True
        )
        blocked = await ledger.try_wake_watch(w.watch_id, "timer", "wake 3")
        assert blocked is None
        w5 = await ledger.get_watch(w.watch_id)
        assert w5 is not None and w5.state == "need_decision"
        still2 = await ledger.get_task(t2.task_id)
        assert still2 is not None and still2.status == TaskStatus.NEED_DECISION

        # If a human-resumed turn is queued/running on the watch thread while
        # the watch row still says sleeping, try_wake_watch adopts its lease
        # so the reconciler tracks it instead of re-firing every poll.
        await ledger.set_task_status(t2.task_id, TaskStatus.DONE)
        resumed = await ledger.enqueue_resident_followup(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="decide:1",
                origin_call_id=None,
                thread_key=f"watch:{w.watch_id}",
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="[Decision: approve]",
            )
        )
        await ledger.update_watch_state(
            w.watch_id, "sleeping", next_check_at=utc_now(), release_lease=True
        )
        adopted = await ledger.try_wake_watch(w.watch_id, "timer", "wake 3")
        assert adopted is None
        w6 = await ledger.get_watch(w.watch_id)
        assert w6 is not None
        assert w6.state == "active" and w6.lease_task_id == resumed.task_id
        assert w6.next_check_at is None
    finally:
        await ledger.close()


async def test_try_wake_watch_budgets_planning_and_terminal_states(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "budget.db")
    try:
        capped = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="Capped",
            goal="One wake",
            max_wakes=1,
        )
        first = await ledger.try_wake_watch(capped.watch_id, "timer", "wake 1")
        assert first is not None
        await ledger.set_task_status(first.task_id, TaskStatus.DONE)
        await ledger.update_watch_state(
            capped.watch_id,
            "sleeping",
            next_check_at=utc_now(),
            release_lease=True,
        )
        assert (
            await ledger.try_wake_watch(capped.watch_id, "timer", "wake 2")
            is None
        )
        after = await ledger.get_watch(capped.watch_id)
        assert after is not None and after.state == "need_decision"

        tok = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="Token capped",
            goal="Budget",
            token_budget=100,
        )
        await ledger.update_watch_state(
            tok.watch_id, "sleeping", tokens_used=120
        )
        denied = await ledger.try_wake_watch(tok.watch_id, "timer", "wake")
        assert denied is None
        tok_after = await ledger.get_watch(tok.watch_id)
        assert tok_after is not None and tok_after.state == "need_decision"

        planning = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="Plan first",
            goal="Draft plan",
            state="planning",
        )
        ptask = await ledger.try_wake_watch(
            planning.watch_id, "kickoff", "draft plan"
        )
        assert ptask is not None and ptask.plan_taint is True
        mode = await ledger.get_thread_execution_mode(ptask.thread_key)
        assert mode == "plan"

        for terminal in ("paused", "done", "failed"):
            w = await ledger.create_watch(
                owner_thread_key="web:owner",
                name=terminal,
                goal="Terminal",
                state=terminal,
            )
            out = await ledger.try_wake_watch(w.watch_id, "timer", "no")
            assert out is None
    finally:
        await ledger.close()


async def test_scheduler_launch_watch_task_runs_claimed_turn(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "sched_watch.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Launch seam",
            goal="Run one turn",
        )
        task = await storage.ledger.try_wake_watch(
            w.watch_id, "timer", "watch-turn-probe"
        )
        assert task is not None
        await sched.launch_watch_task(task)
        settled = await sched._runs.wait_settled(task.task_id)
        assert settled is not None and settled.status == TaskStatus.DONE
        final = await storage.ledger.get_task(task.task_id)
        assert final is not None
        assert "watch-turn-probe" in (final.summary or "")
    finally:
        await sched.close()
        await storage.close()


# ===========================================================================
# PART 2 — Exhaustive BFS formal proof over the REAL Watch FSM
# ===========================================================================


def test_watch_fsm_exhaustive_bfs_invariants() -> None:
    from collections import deque

    from nika.storage.watch_fsm import WatchSnapshot, step_watch

    events = (
        "timer_tick",
        "event_dup",
        "event_new",
        "claim_wake",
        "settle_done",
        "settle_failed",
        "settle_need_decision",
        "human_decide",
        "pause",
        "resume",
        "evaluate_until",
        "orphan_lease",
        "boot_recover",
        "rollback_wake",
    )
    seen: set[WatchSnapshot] = set()
    queue: deque[WatchSnapshot] = deque(
        [
            WatchSnapshot(state="sleeping", has_timer=True),
            WatchSnapshot(state="waiting_event", has_timer=False),
            WatchSnapshot(state="planning", has_timer=True),
            WatchSnapshot(
                state="sleeping", has_timer=True, budget_exhausted=True
            ),
        ]
    )
    edges = 0
    while queue:
        snap = queue.popleft()
        if snap in seen:
            continue
        seen.add(snap)
        for ev in events:
            tr = step_watch(snap, ev)
            edges += 1
            nxt = tr.snap
            # I1: single-flight — never emit a wake while a lease is running.
            if snap.lease == "running" and ev not in (
                "settle_done",
                "settle_failed",
                "settle_need_decision",
                "orphan_lease",
                "boot_recover",
                "pause",
            ):
                assert not tr.wake, (snap, ev)
            if nxt.lease == "running":
                assert nxt.state == "active", (snap, ev, nxt)
            # I2: need_decision only leaves to active via human_decide/resume.
            if snap.state == "need_decision" and nxt.state == "active":
                assert ev in ("human_decide", "resume"), (snap, ev)
            # Budget gate: exhausted budget parks in need_decision, never wakes.
            if snap.budget_exhausted and snap.state in (
                "sleeping",
                "waiting_event",
                "planning",
            ):
                assert not tr.wake, (snap, ev)
            if ev == "rollback_wake" and snap.lease == "running":
                assert nxt.lease == "none" and not tr.wake
            # I3: paused/done/failed never auto-wake.
            if snap.state in ("paused", "done", "failed") and ev not in (
                "resume",
            ):
                assert not tr.wake, (snap, ev)
                assert nxt.state == snap.state, (snap, ev, nxt)
            # I4: dirty during active coalesces N arrivals into 1 follow-up.
            if snap.state == "active" and snap.dirty:
                cur = snap
                for _ in range(5):
                    cur = step_watch(cur, "event_new").snap
                    assert cur.dirty
                settled = step_watch(cur, "settle_done")
                if snap.budget_exhausted:
                    assert not settled.wake
                    assert settled.snap.state == "need_decision"
                elif not snap.until_true and snap.fails < 3:
                    assert settled.wake
                    assert not settled.snap.dirty
            # I5: fails >= 3 -> failed (absorbing until human resume).
            if nxt.fails >= 3 and ev in ("settle_failed", "settle_done"):
                assert nxt.state == "failed", (snap, ev, nxt)
            if tr.wake:
                claimed = step_watch(nxt, "claim_wake")
                assert claimed.snap.state == "active"
                assert claimed.snap.lease == "running"
                queue.append(claimed.snap)
            queue.append(nxt)
    assert len(seen) >= 40
    assert edges > 600


# ===========================================================================
# PART 3 — Fault injection, runner reconciliation, guard, and E2E kickoff
# ===========================================================================


async def test_watch_runner_burst_coalesces_and_dedups_events(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "burst.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Burst",
            goal="Process events",
            wake_spec={"interval_sec": 3600},
            match_expr="kind == 'github.issues'",
        )
        t1 = await runner.wake_now(w.watch_id, "kickoff")
        assert t1 is not None
        await asyncio.wait_for(
            sched._runs.wait_settled(t1.task_id), timeout=5
        )
        # Hold lease active (simulate a still-running turn).
        w_act = await storage.ledger.get_watch(w.watch_id)
        assert w_act is not None and w_act.state == "active"

        dedup_hits = 0
        for _ in range(5):
            ok = await storage.ledger.insert_watch_event(
                source="github",
                kind="github.issues",
                payload={"id": 1, "action": "opened"},
                dedup_key="gh:issue:1:dup",
                watch_id=w.watch_id,
            )
            if not ok:
                dedup_hits += 1
        for i in range(50):
            await storage.ledger.insert_watch_event(
                source="github",
                kind="github.issues",
                payload={"id": i + 10, "action": "opened"},
                dedup_key=f"gh:issue:{i + 10}:v1",
                watch_id=w.watch_id,
            )
        w_before_poll = await storage.ledger.get_watch(w.watch_id)
        assert w_before_poll is not None
        await runner._poll_events(w_before_poll)
        mid = await storage.ledger.get_watch(w.watch_id)
        assert mid is not None and mid.dirty is True
        tasks_mid = await storage.ledger.list_tasks_for_thread(
            f"watch:{w.watch_id}"
        )
        assert len(tasks_mid) == 1  # still only the 1 active task
        assert dedup_hits == 4

        # Settle turn 1 -> reconcile emits exactly ONE coalesced follow-up.
        await storage.ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        after = await storage.ledger.get_watch(w.watch_id)
        assert after is not None
        tasks_after = await storage.ledger.list_tasks_for_thread(
            f"watch:{w.watch_id}"
        )
        assert len(tasks_after) == 2
        assert after.wake_count == 2 and after.state == "active"
        t2 = tasks_after[-1]
        await asyncio.wait_for(
            sched._runs.wait_settled(t2.task_id), timeout=5
        )
        await runner.reconcile_watches()
        final = await storage.ledger.get_watch(w.watch_id)
        assert final is not None and final.state == "sleeping"
        assert final.last_receipt["wake"] == 2
    finally:
        await sched.close()
        await storage.close()


async def test_watch_need_decision_gate_and_crash_recovery(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "recover.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Gate",
            goal="Wait for approval",
            wake_spec={"interval_sec": 60},
        )
        t1 = await runner.wake_now(w.watch_id, "timer")
        assert t1 is not None
        await storage.ledger.mark_task_plan_pending(t1.task_id, '{"goal":"g"}')
        await storage.ledger.set_task_status(t1.task_id, TaskStatus.NEED_DECISION)
        await runner.poll_due(
            now=datetime.now(UTC) + timedelta(minutes=10)
        )
        gated = await storage.ledger.get_watch(w.watch_id)
        assert gated is not None and gated.state == "need_decision"
        t1_after = await storage.ledger.get_task(t1.task_id)
        assert t1_after is not None
        assert t1_after.status == TaskStatus.NEED_DECISION
        assert t1_after.pending_approval_scope == "plan_approval"

        # Simulate crash: task interrupted + orphaned lease still on watch.
        w2 = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Crash",
            goal="Recover cleanly",
            wake_spec={"interval_sec": 60},
        )
        t2 = await runner.wake_now(w2.watch_id, "timer")
        assert t2 is not None
        await storage.ledger.set_task_status(
            t2.task_id, TaskStatus.INTERRUPTED
        )
        claimed1, _ = await storage.ledger.claim_watch_work(
            w2.watch_id, "issue:18"
        )
        claimed2, _ = await storage.ledger.claim_watch_work(
            w2.watch_id, "issue:18"
        )
        assert claimed1 is True and claimed2 is False
        await runner.recover_watches()
        rec = await storage.ledger.get_watch(w2.watch_id)
        assert rec is not None and rec.lease_task_id is None
        assert rec.state == "sleeping"
        assert rec.consecutive_failures == 1
    finally:
        await sched.close()
        await storage.close()


async def test_watch_until_cmd_json_marks_done_on_settle(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "until.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Until empty",
            goal="Wait until issue list empty",
            wake_spec={"interval_sec": 600},
            until_expr="exit_code == 0 && count == 0",
            check_spec={
                "argv": [
                    "python3",
                    "-c",
                    "import json;print(json.dumps([]))",
                ]
            },
        )
        t1 = await runner.wake_now(w.watch_id, "timer")
        assert t1 is not None
        await asyncio.wait_for(
            sched._runs.wait_settled(t1.task_id), timeout=5
        )
        await runner.reconcile_watches()
        done = await storage.ledger.get_watch(w.watch_id)
        assert done is not None and done.state == "done"
        assert done.last_receipt["until_satisfied"] is True
        assert await runner.wake_now(w.watch_id, "timer") is None
    finally:
        await sched.close()
        await storage.close()


async def test_watch_autonomy_guards_pr_only_and_read_only(
    tmp_path: Path,
) -> None:
    from nika.contracts import ApprovalScope, SessionIdentity, TaskKind
    from nika.core.tools import NikaToolRuntime
    from nika.watch.watches import register_watch_tools
    from nika.workspace.workspace import (
        WRITE_SPEC,
        WorkspaceMount,
        register_workspace_tools,
    )
    from tests.support import build_ledger_store

    storage = build_ledger_store(tmp_path / "guard.db")
    try:
        rt = NikaToolRuntime()
        register_watch_tools(rt, storage.ledger)
        register_workspace_tools(
            rt,
            WorkspaceMount(roots=(tmp_path,), scratch_roots=(tmp_path,)),
        )
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="PR watch",
            goal="Fix and draft PR",
            autonomy="pr_only",
        )
        task = await storage.ledger.try_wake_watch(w.watch_id, "timer", "go")
        assert task is not None
        ident = SessionIdentity(
            task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
        )
        scoped = rt.scope(ident, frozenset(s.name for s in rt.catalog()))

        async def _invoke(
            rt_scope: Any, name: str, args: dict[str, Any], sid: str
        ) -> Any:
            return await rt_scope.execute(
                _tc(name, args),
                args,
                session_id=sid,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )

        for bad_branch in (
            "HEAD",
            f"+nika/{w.watch_id}/x",
            "HEAD:main",
            "main",
        ):
            out = await _invoke(
                scoped,
                "git_host_push",
                {"repo_path": str(tmp_path), "branch": bad_branch},
                task.session_id,
            )
            assert getattr(out, "is_error", False), bad_branch

        for bad_cmd in (
            "git push origin main",
            "git commit -m x && git push",
            "gh pr merge 1",
            "gh pr close 1",
            "gh issue close 1",
            "gh issue delete 1",
            "gh pr create --title x",
            "gh api -X POST /repos/o/r/issues",
            "gh api -f title=x /repos/o/r/issues",
        ):
            out = await _invoke(
                scoped,
                "bash",
                {"command": bad_cmd, "cwd": str(tmp_path)},
                task.session_id,
            )
            assert getattr(out, "is_error", False), bad_cmd

        w_out = await _invoke(
            scoped,
            "write",
            {"path": str(tmp_path / "a.txt"), "content": "hi"},
            task.session_id,
        )
        assert not getattr(w_out, "is_error", True)
        assert not rt.has_approval(
            task.session_id, ApprovalScope.GIT_HOST_PUSH.value
        )
        hook = rt._guard_hooks[-1]
        ok, msg = await hook(
            "git_host_push",
            {
                "repo_path": str(tmp_path),
                "branch": f"nika/{w.watch_id}/issue-18",
            },
            task.session_id,
            "main",
        )
        assert ok, msg
        assert rt.has_approval(
            task.session_id, ApprovalScope.GIT_HOST_PUSH.value
        )

        ro = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="RO watch",
            goal="Observe only",
            autonomy="read_only",
        )
        ro_task = await storage.ledger.try_wake_watch(
            ro.watch_id, "timer", "go"
        )
        assert ro_task is not None
        ro_ident = SessionIdentity(
            ro_task.session_id, ro_task.task_id, "main", TaskKind.INGRESS, 0
        )
        ro_scoped = rt.scope(ro_ident, frozenset(s.name for s in rt.catalog()))
        denied = await _invoke(
            ro_scoped,
            WRITE_SPEC.name,
            {"path": str(tmp_path / "b.txt"), "content": "no"},
            ro_task.session_id,
        )
        assert getattr(denied, "is_error", False)
        cp_ok = await _invoke(
            ro_scoped,
            "watch_ctl",
            {"action": "checkpoint", "cursor": {"a": 1}},
            ro_task.session_id,
        )
        assert not getattr(cp_ok, "is_error", True)
        escalated = await _invoke(
            ro_scoped,
            "watch_ctl",
            {"action": "cancel", "watch_id": ro.watch_id},
            ro_task.session_id,
        )
        assert getattr(escalated, "is_error", False)
    finally:
        await storage.close()


def _tc(name: str, args: dict[str, Any]) -> Any:
    import json as _json

    from nextloop import ToolCall

    return ToolCall(
        call_id=f"c_{name}",
        name=name,
        arguments=_json.dumps(args),
        operation_id=name,
    )


async def test_watch_plan_first_kickoff_and_http_control_e2e(
    tmp_path: Path,
) -> None:
    import httpx

    from nika.contracts import SessionIdentity, TaskKind
    from nika.core.tools import NikaToolRuntime
    from nika.im.feishu import FeishuAdapter
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner, register_watch_tools
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from nika.workspace.plan_mode import register_plan_tools
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "kickoff.db")
    rt = NikaToolRuntime()
    register_plan_tools(rt, storage.ledger)
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), rt))
    runner = WatchRunner(storage.ledger, sched)
    sched.watch_runner = runner
    rt.watch_runner = runner
    register_watch_tools(rt, storage.ledger, runner)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset({"ou_owner"})
            ),
            auth=auth,
            ledger=storage.ledger,
            scheduler=sched,
            event_bus=sched._deps.event_bus,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            unauth = await client.get("/api/watches")
            assert unauth.status_code == 401
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            # Create plan_first watch via watch_ctl from an owner task.
            owner_task = await storage.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id="ev_owner",
                    origin_call_id=None,
                    thread_key="web:owner",
                    kind=TaskKind.INGRESS,
                    specialist="main",
                    depth=0,
                    prompt="watch issues",
                )
            )
            owner_ident = SessionIdentity(
                owner_task.session_id,
                owner_task.task_id,
                "main",
                TaskKind.INGRESS,
                0,
            )
            owner_scope = rt.scope(
                owner_ident, frozenset(s.name for s in rt.catalog())
            )
            created = await owner_scope.execute(
                _tc(
                    "watch_ctl",
                    {
                        "action": "create",
                        "name": "Plan Watch",
                        "goal": "Triage issues",
                        "interval_sec": 600,
                        "until": "count == 0",
                        "autonomy": "pr_only",
                        "plan_first": True,
                    },
                ),
                {
                    "action": "create",
                    "name": "Plan Watch",
                    "goal": "Triage issues",
                    "interval_sec": 600,
                    "until": "count == 0",
                    "autonomy": "pr_only",
                    "plan_first": True,
                },
                session_id=owner_task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            assert not getattr(created, "is_error", True), created
            watches = await storage.ledger.list_watches()
            assert len(watches) == 1
            wid = watches[0].watch_id
            tk = f"watch:{wid}"
            assert watches[0].state == "active"
            wake0 = await storage.ledger.get_active_task(tk)
            assert wake0 is not None and wake0.plan_taint is True
            assert await storage.ledger.get_thread_execution_mode(tk) == "plan"

            # Agent drafts plan in wake #0 and calls submit_plan.
            w_ident = SessionIdentity(
                wake0.session_id, wake0.task_id, "main", TaskKind.INGRESS, 0
            )
            w_scope = rt.scope(w_ident, frozenset(s.name for s in rt.catalog()))
            plan_args = {
                "goal": "Triage issues",
                "steps": ["List issues", "Open draft PR"],
                "watch": {
                    "wake_interval_sec": 900,
                    "match": "kind == 'github.issues'",
                    "until": "count == 0",
                    "autonomy": "pr_only",
                },
            }
            sub = await w_scope.execute(
                _tc("submit_plan", plan_args),
                plan_args,
                session_id=wake0.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            assert not getattr(sub, "is_error", True)
            await runner.reconcile_watches()
            pending_w = await storage.ledger.get_watch(wid)
            assert pending_w is not None and pending_w.state == "need_decision"

            # Human approves via HTTP control -> plan kickoff activates watch.
            ap = await client.post(
                f"/api/threads/{tk}/control",
                json={"action": "decide", "decision": "approve"},
            )
            assert ap.status_code == 200 and ap.json()["ok"] is True
            assert await storage.ledger.get_thread_execution_mode(tk) == "normal"
            approved = await storage.ledger.get_watch(wid)
            assert approved is not None
            assert approved.wake_spec.get("interval_sec") == 900
            assert approved.match_expr == "kind == 'github.issues'"
            assert approved.autonomy == "pr_only"

            listed = await client.get("/api/watches")
            assert listed.status_code == 200
            assert listed.json()["watches"][0]["watch_id"] == wid

            paused = await client.post(
                f"/api/watches/{wid}/control", json={"action": "pause"}
            )
            assert paused.status_code == 200
            assert paused.json()["watch"]["state"] == "paused"
            resumed = await client.post(
                f"/api/watches/{wid}/control", json={"action": "resume"}
            )
            assert resumed.status_code == 200
            after_resume = await storage.ledger.get_watch(wid)
            assert after_resume is not None
            assert after_resume.state in ("active", "sleeping", "waiting_event")
            # Drain any queued watch turns spawned by decision/resume.
            for task in await storage.ledger.list_tasks_for_thread(tk):
                if task.status == TaskStatus.QUEUED:
                    await asyncio.wait_for(
                        sched._runs.wait_settled(task.task_id), timeout=5
                    )
            cancelled = await client.post(
                f"/api/watches/{wid}/control", json={"action": "cancel"}
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["watch"]["state"] == "done"
    finally:
        await sched.close()
        await storage.close()


async def test_watch_github_and_internal_sources_and_self_trigger_suppression(
    tmp_path: Path,
) -> None:
    import hashlib

    import httpx

    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner, _event_matches
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "sources.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    calls: list[dict[str, Any]] = []

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "if_none_match": request.headers.get("if-none-match", ""),
                "auth": request.headers.get("authorization", ""),
            }
        )
        if request.headers.get("if-none-match") == 'W/"etag1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            headers={"etag": 'W/"etag1"'},
            json=[
                {
                    "id": 42,
                    "updated_at": "2026-12-11T08:00:00Z",
                    "action": "opened",
                    "title": "bug",
                }
            ],
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(_gh_handler))
    runner = WatchRunner(storage.ledger, sched, http_client=http, env={})
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="GH",
            goal="Watch repo",
            wake_spec={
                "github": {"repo": "acme/demo", "kinds": ["issues"]},
                "internal": {"threads": ["web:owner"], "kinds": ["final"]},
            },
            match_expr="action == 'opened'",
        )
        bus = sched._deps.event_bus
        assert bus is not None
        await bus.emit(
            thread_key="web:owner",
            task_id="t_ext",
            session_id="s_ext",
            specialist="main",
            kind="final",
            payload={"content": "done"},
        )
        await runner._poll_internal(w)
        await runner._poll_github(w)
        w1 = await storage.ledger.get_watch(w.watch_id)
        assert w1 is not None
        poller = w1.cursor["_poller"]
        assert poller.get("internal_seq", 0) >= 1
        assert poller["gh_etag"]["acme/demo:issues"] == 'W/"etag1"'
        events = await storage.ledger.list_watch_events(w.watch_id, limit=10)
        kinds = {e.source for e in events}
        assert kinds == {"github", "internal"}
        gh_ev = next(e for e in events if e.source == "github")
        expected = hashlib.sha256(
            b"gh:acme/demo:issues:42:2026-12-11T08:00:00Z"
        ).hexdigest()
        assert gh_ev.dedup_key == expected
        assert _event_matches(w1, gh_ev)
        assert "authorization" not in calls[0]["auth"]

        # Second poll sends If-None-Match and dedups on 304.
        await runner._poll_github(w1)
        assert calls[-1]["if_none_match"] == 'W/"etag1"'
        events2 = await storage.ledger.list_watch_events(w.watch_id, limit=10)
        assert len(events2) == len(events)

        # Self-trigger suppression: our own recently pushed head_sha is ignored.
        ci_payload = {
            "repo": "acme/demo",
            "data": {"head_sha": "abc1234", "conclusion": "failure"},
        }
        await storage.ledger.insert_watch_event(
            source="github",
            kind="check_run.completed",
            payload=ci_payload,
            dedup_key="gh:ci:abc1234",
            watch_id=w.watch_id,
        )
        await storage.ledger.claim_watch_work(
            w.watch_id, "issue:42", {"head_sha": "abc1234"}
        )
        w2 = await storage.ledger.get_watch(w.watch_id)
        assert w2 is not None
        evs = await storage.ledger.list_watch_events(w.watch_id, limit=10)
        ci_ev = next(e for e in evs if e.kind == "check_run.completed")
        assert _event_matches(w2, ci_ev) is False
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


async def test_watch_three_consecutive_failures_parks_failed(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.watches import WatchRunner
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "fails.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="Flaky",
            goal="Fail 3 times",
            wake_spec={"interval_sec": 600},
        )
        for round_no in range(1, 4):
            t = await runner.wake_now(w.watch_id, f"round:{round_no}")
            assert t is not None
            await storage.ledger.set_task_status(t.task_id, TaskStatus.FAILED)
            await runner.reconcile_watches()
            cur = await storage.ledger.get_watch(w.watch_id)
            assert cur is not None
            assert cur.consecutive_failures == round_no
            if round_no < 3:
                assert cur.state == "sleeping"
            else:
                assert cur.state == "failed"
        assert await runner.wake_now(w.watch_id, "timer") is None
        final = await storage.ledger.get_watch(w.watch_id)
        assert final is not None and final.state == "failed"
    finally:
        await sched.close()
        await storage.close()


async def test_watch_http_target_source_patch_and_feishu_wake(
    tmp_path: Path,
) -> None:
    import httpx

    from nika.contracts import ReplyKind
    from nika.core.tools import NikaToolRuntime
    from nika.im.feishu import FeishuAdapter
    from nika.im_settings import ImSettings, ImSettingsStore
    from nika.runtime.scheduler import NikaScheduler
    from nika.watch.schedules import ScheduleRunner
    from nika.watch.watches import WatchRunner, register_watch_tools
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "target.db")
    im_store = ImSettingsStore(tmp_path / "im_settings.toml")
    im_store.save(ImSettings(home_channel_id="oc_home_1"))
    rt = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), rt))
    try:
        runner = WatchRunner(storage.ledger, sched)
        sched.watch_runner = runner
        rt.watch_runner = runner
        register_watch_tools(rt, storage.ledger, runner)
        schedule_runner = ScheduleRunner(
            storage.ledger,
            sched.ingest,
            owner_dm_channel="",
            home_channel_resolver=lambda: im_store.load().home_channel_id,
        )
        runner.reply_target_resolver = schedule_runner.reply_target_for_watch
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
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            unauth = await client.patch(
                "/api/watches/watch_missing", json={"target_source": "web"}
            )
            assert unauth.status_code == 401
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            created = await client.post(
                "/api/watches",
                json={"name": "web default", "goal": "stay in web"},
            )
            assert created.status_code == 201
            w_web = created.json()["watch"]
            assert w_web["target_source"] == "web"

            bad_create = await client.post(
                "/api/watches",
                json={"name": "bad", "goal": "bad", "target_source": "slack"},
            )
            assert bad_create.status_code == 400

            missing = await client.patch(
                "/api/watches/watch_missing", json={"target_source": "feishu_dm"}
            )
            assert missing.status_code == 404
            for invalid_target in ("slack", "cron_notify", ""):
                bad_patch = await client.patch(
                    f"/api/watches/{w_web['watch_id']}",
                    json={"target_source": invalid_target},
                )
                assert bad_patch.status_code == 400

            patched = await client.patch(
                f"/api/watches/{w_web['watch_id']}",
                json={"target_source": "feishu_dm"},
            )
            assert patched.status_code == 200
            assert patched.json()["watch"]["target_source"] == "feishu_dm"

            sched_row = await storage.ledger.create_schedule(
                kind="cron",
                expr="0 * * * *",
                prompt="hourly check",
                next_run_at=utc_now(),
            )
            sched_watch = await storage.ledger.get_watch_by_schedule(
                sched_row.schedule_id
            )
            assert sched_watch is not None
            sp = await client.patch(
                f"/api/watches/{sched_watch.watch_id}",
                json={"target_source": "web"},
            )
            assert sp.status_code == 200
            assert sp.json()["watch"]["target_source"] == "web"
            fresh_sw = await storage.ledger.get_watch(sched_watch.watch_id)
            assert fresh_sw is not None
            assert fresh_sw.target_source == "web"

        async def _wake_and_drain(watch, reason: str):
            task = await runner.wake_now(watch.watch_id, reason)
            assert task is not None
            await asyncio.wait_for(
                sched._runs.wait_settled(task.task_id), timeout=5
            )
            return task

        w_feishu = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="feishu watch",
            goal="notify feishu",
            target_source="feishu_dm",
        )
        t_feishu = await _wake_and_drain(w_feishu, "manual:test")
        assert t_feishu.reply_target.kind == ReplyKind.FEISHU_CARD
        assert t_feishu.reply_target.channel_id == "oc_home_1"

        im_store.save(ImSettings(home_channel_id=""))
        w_unbound = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="unbound feishu watch",
            goal="degrade safely",
            target_source="feishu_dm",
        )
        t_unbound = await _wake_and_drain(w_unbound, "manual:test")
        assert t_unbound.reply_target.kind == ReplyKind.WEB_ONLY

        w_plain = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="plain watch",
            goal="web only",
        )
        t_plain = await _wake_and_drain(w_plain, "manual:test")
        assert t_plain.reply_target.kind == ReplyKind.WEB_ONLY
    finally:
        await sched.close()
        await storage.close()


async def test_late_settle_after_plan_approve_never_revives_need_decision(
    tmp_path: Path,
) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        ReportStatus,
        TaskKind,
        TaskStatus,
    )
    from tests.support import build_ledger_store

    storage = build_ledger_store(tmp_path / "plan_race.db")
    ledger = storage.ledger
    try:
        tk = "watch:w_race75"
        task_a = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="watch:w_race75:wake:0",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="draft plan",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET watch_id = ? WHERE task_id = ?",
                ("w_race75", task_a.task_id),
            )
        )
        assert await ledger.mark_task_running(task_a.task_id)
        await ledger.record_report(
            task_a.task_id,
            ReportStatus.NEED_DECISION,
            "请批准计划",
        )
        await ledger.set_task_status(
            task_a.task_id,
            TaskStatus.NEED_DECISION,
        )

        # Approve spawns continuation task_B and completes task_A.
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=(
                    f"decide:web:{task_a.task_id}:{task_a.task_id}"
                ),
                source="web",
                thread_key=tk,
                prompt="[Decision from web: ]",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task_b = dec.task
        assert task_b.task_id != task_a.task_id
        after_approve = await ledger.get_task(task_a.task_id)
        assert after_approve is not None
        assert after_approve.status == TaskStatus.DONE
        assert after_approve.report_status is None

        # Background deliver() for task_A finishes late; must be a no-op.
        settled_a = await ledger.settle_delivered(
            task_a.task_id, "fm_late", "plan submitted"
        )
        assert settled_a.status == TaskStatus.DONE
        # Continuation task_B must be schedulable on the same session.
        nxt = await ledger.get_next_queued_session_task(task_b.session_id)
        assert nxt is not None and nxt.task_id == task_b.task_id
    finally:
        await storage.close()
