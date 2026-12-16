"""Exhaustive BFS for WatchRunner pause/run_now vs in-flight settle.

Drives the real ``WatchRunner.control_watch`` / ``reconcile_watches`` /
``_settle_watch`` and ``NikaLedger`` (SQLite v19). Each BFS node is restored
from an exact SQLite backup; ``collect_watch_facts`` is gated so user actions
interleave with an in-flight settle.

Invariants:
- W1: after the user pauses and all in-flight work settles, the watch stays
  ``paused`` with ``next_check_at is None`` (never resurrected).
- W2: pausing a user-cancelled watch never records a watch failure.
- W3: a one-off manual ``run_now`` on a paused/done watch does not silently
  unpause or reschedule it after the run settles.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nika.contracts import TaskStatus
from nika.storage.db import NikaLedger
from nika.watch import watches as watches_mod
from nika.watch.watches import WatchRunner


class _GateFacts:
    def __init__(self) -> None:
        self.suspended = False
        self.entered = asyncio.Event()
        self._release_evt = asyncio.Event()

    @property
    def release(self) -> bool:
        return self._release_evt.is_set()

    @release.setter
    def release(self, value: bool) -> None:
        if value:
            self._release_evt.set()
        else:
            self._release_evt.clear()

    async def __call__(self, watch: Any, env: Any = None) -> dict[str, Any]:
        self.suspended = True
        self.entered.set()
        await self._release_evt.wait()
        self.entered.clear()
        return {"exit_code": 0, "count": 1}


class _FakeSched:
    def __init__(self, ledger: NikaLedger) -> None:
        self.ledger = ledger
        self.launched: list[str] = []
        self._deps = SimpleNamespace(store=None, event_bus=None)

    async def stop(self, thread_key: str) -> bool:
        cancelled = await self.ledger.cancel_open_card_tasks_detailed(
            thread_key, stop_reason="user_stop"
        )
        return bool(cancelled)

    async def launch_watch_task(self, task: Any) -> None:
        self.launched.append(task.task_id)
        await self.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)

    async def finish_running(self) -> None:
        for tid in self.launched:
            cur = await self.ledger.get_task(tid)
            if cur is not None and cur.status == TaskStatus.RUNNING:
                await self.ledger.set_task_status(tid, TaskStatus.DONE)


def _db_bytes(ledger: NikaLedger, tmp_path: Path) -> bytes:
    dst_file = tmp_path / "snap.db"
    dst_file.unlink(missing_ok=True)
    dst = sqlite3.connect(dst_file)
    try:
        src = sqlite3.connect(ledger.path)
        try:
            src.backup(dst)
        finally:
            src.close()
    finally:
        dst.close()
    return dst_file.read_bytes()


def _write_db(path: Path, data: bytes) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    path.write_bytes(data)


async def _seed_db(path: Path, tmp_path: Path, outcome: str) -> bytes:
    ledger = NikaLedger(path)
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        task = await ledger.try_wake_watch(w.watch_id, "timer", "check")
        assert task is not None
        await ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        if outcome == "completed":
            await ledger.set_task_status(task.task_id, TaskStatus.DONE)
        elif outcome == "interrupted":
            await ledger.set_task_status(task.task_id, TaskStatus.INTERRUPTED)
        elif outcome == "done_watch":
            await ledger.set_task_status(task.task_id, TaskStatus.DONE)
            await ledger.update_watch_state(
                w.watch_id, "done", next_check_at=None, release_lease=True
            )
        elif outcome == "paused_manual_done":
            from nika.watch.watches import WatchRunner as _WR

            await ledger.set_task_status(task.task_id, TaskStatus.DONE)
            await ledger.update_watch_state(
                w.watch_id, "sleeping", release_lease=True
            )
            runner = _WR(ledger, _FakeSched(ledger))  # type: ignore[arg-type]
            await runner.control_watch(w.watch_id, "pause")
            await runner.control_watch(w.watch_id, "run_now")
            cur = await ledger.get_watch(w.watch_id)
            assert cur is not None and cur.lease_task_id
            await ledger.set_task_status(cur.lease_task_id, TaskStatus.DONE)
        return _db_bytes(ledger, tmp_path)
    finally:
        await ledger.close()


async def _open_from(
    data: bytes, path: Path
) -> tuple[NikaLedger, WatchRunner, str]:
    _write_db(path, data)
    ledger = NikaLedger(path)
    runner = WatchRunner(ledger, _FakeSched(ledger))  # type: ignore[arg-type]
    ws = await ledger.list_watches()
    return ledger, runner, ws[0].watch_id


async def _snap(
    ledger: NikaLedger,
    tmp_path: Path,
    wid: str,
    suspended: bool,
    last_action: str | None,
) -> dict[str, Any]:
    w = await ledger.get_watch(wid)
    assert w is not None
    t = await ledger.get_task(w.lease_task_id) if w.lease_task_id else None
    receipt = w.last_receipt if isinstance(w.last_receipt, dict) else {}
    manual_lease = str(receipt.get("_manual_lease_task_id") or "")
    return {
        "db": _db_bytes(ledger, tmp_path),
        "task_status": t.status.value if t else "none",
        "task_matches_lease": bool(
            t and w.lease_task_id and t.task_id == w.lease_task_id
        ),
        "lease_set": bool(w.lease_task_id),
        "manual_prev": str(receipt.get("_manual_prev_state") or ""),
        "manual_lease_set": bool(manual_lease),
        "manual_lease_matches": bool(
            manual_lease and manual_lease == w.lease_task_id
        ),
        "state": w.state,
        "next_check_set": w.next_check_at is not None,
        "fails": w.consecutive_failures,
        "suspended": suspended,
        "last_action": last_action,
    }


async def test_watch_pause_vs_settle_bfs_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _GateFacts()
    monkeypatch.setattr(watches_mod, "collect_watch_facts", gate)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir(exist_ok=True)
    tmp_db = tmp_path / "work.db"
    seeds = {
        oc: (
            await _seed_db(tmp_path / f"seed_{oc}.db", snap_dir, oc),
            0,
        )
        for oc in ("completed", "interrupted", "running", "done_watch", "paused_manual_done")
    }
    gate.release = False
    queue: list[tuple[dict[str, Any], list[str]]] = []
    for oc, (raw, init_fails) in seeds.items():
        ledger, _runner, wid = await _open_from(raw, tmp_db)
        snap = await _snap(ledger, snap_dir, wid, False, None)
        snap["init_fails"] = init_fails
        await ledger.close()
        queue.append((snap, [f"seed_{oc}"]))

    seen: set[str] = set()
    violations: dict[str, str] = {}
    edges = 0
    max_depth = 5
    suspend_entries = 0
    resume_during_manual_settle = 0
    while queue:
        state, trace = queue.pop(0)
        key = json.dumps(
            {
                k: v
                for k, v in state.items()
                if k not in ("db", "init_fails", "prev_fails", "last_action")
            },
            sort_keys=True,
        )
        already_seen = key in seen
        if not already_seen:
            seen.add(key)

        if not state["suspended"]:
            user_acts = [
                s
                for s in trace
                if s.startswith(("user_", "pause_during_settle", "resume_during_settle"))
            ]
            last_user = user_acts[-1] if user_acts else ""
            if last_user.startswith(("user_pause", "pause_during_settle")):
                # Pause leaves active/sleeping watches paused (and is a no-op
                # on an already-terminal done/failed watch); it must never
                # resurrect into an active or scheduled state.
                if (
                    state["state"] not in ("paused", "done", "failed")
                    or state["next_check_set"]
                ):
                    violations.setdefault(
                        "W1_PAUSED_WATCH_RESURRECTED",
                        f"{' -> '.join(trace)} => state={state['state']}",
                    )
            if (state["last_action"] or "").endswith("pause"):
                if state["fails"] > state.get("prev_fails", 0):
                    violations.setdefault(
                        "W2_PAUSE_COUNTED_AS_FAILURE",
                        f"{' -> '.join(trace)} => fails={state['fails']}",
                    )
            # General W4: an explicit resume (with no later pause/cancel) must
            # never be rolled back into paused/done/failed by an in-flight
            # settle reading a pre-await receipt snapshot.
            joined = " -> ".join(trace)
            if (
                any("resume_during_settle" in s for s in trace)
                and ("user_run_now" in trace or trace[0] == "seed_paused_manual_done")
            ):
                resume_during_manual_settle += 1
            if last_user.startswith(("user_resume", "resume_during_settle")) and (
                state["state"] in ("paused", "done", "failed")
            ):
                violations.setdefault(
                    "W4_EXPLICIT_RESUME_ROLLED_BACK",
                    f"{joined} => state={state['state']}",
                )
            if "user_pause -> user_run_now" in joined:
                tail = joined.split("user_pause -> user_run_now", 1)[1]
                explicit_resume = "user_resume" in tail
                # Judge only after settle has released the lease (not the
                # intermediate window where finish_task ran but reconcile has
                # not settled yet).
                if (
                    not explicit_resume
                    and not state["lease_set"]
                    and state["state"] != "paused"
                ):
                    violations.setdefault(
                        "W3_RUN_NOW_SILENTLY_UNPAUSES",
                        f"{joined} => state={state['state']}",
                    )
        if already_seen or len(trace) - 1 >= max_depth:
            continue

        gate.suspended = False
        gate.entered.clear()
        gate.release = False
        ledger, runner, wid = await _open_from(state["db"], tmp_db)
        settle_task: asyncio.Task[Any] | None = None
        if state["suspended"]:
            settle_task = asyncio.create_task(runner.reconcile_watches())
            if not gate.entered.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(gate.entered.wait(), timeout=0.05)
        if settle_task is not None:
            gate.release = True
            await settle_task
            edges += 1
            queue.append(
                (
                    {
                        **await _snap(
                            ledger, snap_dir, wid, False, state["last_action"]
                        ),
                        "init_fails": state.get("init_fails", 0),
                    },
                    [*trace, "finish_settle"],
                )
            )
        else:
            gate.release = False
            gate.suspended = False
            gate.entered.clear()
            settle_task = asyncio.create_task(runner.reconcile_watches())
            if not gate.entered.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(gate.entered.wait(), timeout=0.05)
            edges += 1
            did_suspend = gate.suspended
            if did_suspend:
                suspend_entries += 1
                queue.append(
                    (
                        {
                            **await _snap(
                                ledger,
                                snap_dir,
                                wid,
                                True,
                                state["last_action"],
                            ),
                            "init_fails": state.get("init_fails", 0),
                        },
                        [*trace, "begin_settle"],
                    )
                )
            gate.release = True
            await settle_task
        await ledger.close()

        for act in ("pause", "resume", "run_now", "finish_task", "rollback"):
            gate.suspended = False
            gate.entered.clear()
            gate.release = False
            ledger2, runner2, wid2 = await _open_from(state["db"], tmp_db)
            st2: asyncio.Task[Any] | None = None
            if state["suspended"]:
                st2 = asyncio.create_task(runner2.reconcile_watches())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(gate.entered.wait(), timeout=0.05)
            fails_before = 0
            w_pre = await ledger2.get_watch(wid2)
            if w_pre is not None:
                fails_before = w_pre.consecutive_failures
            if act == "finish_task":
                sched = runner2._sched
                if hasattr(sched, "finish_running"):
                    await sched.finish_running()
                cur_w = await ledger2.get_watch(wid2)
                if cur_w and cur_w.lease_task_id:
                    cur_t = await ledger2.get_task(cur_w.lease_task_id)
                    if cur_t and cur_t.status == TaskStatus.RUNNING:
                        await ledger2.set_task_status(
                            cur_t.task_id, TaskStatus.DONE
                        )
            elif act == "rollback":
                cur_w = await ledger2.get_watch(wid2)
                if cur_w and cur_w.lease_task_id:
                    await ledger2.rollback_watch_wake(
                        wid2,
                        cur_w.lease_task_id,
                        state="sleeping",
                        next_check_at=cur_w.next_check_at,
                    )
            else:
                await runner2.control_watch(wid2, act)
            la = (
                f"{state['last_action']}->{act}"
                if state["last_action"]
                else act
            )
            edges += 1
            if st2 is None or not gate.suspended:
                gate.release = True
                if st2 is not None:
                    await st2
                queue.append(
                    (
                        {
                            **await _snap(ledger2, snap_dir, wid2, False, la),
                            "init_fails": state.get("init_fails", 0),
                            "prev_fails": fails_before,
                        },
                        [*trace, f"user_{act}"],
                    )
                )
            else:
                gate.release = True
                await st2
                queue.append(
                    (
                        {
                            **await _snap(ledger2, snap_dir, wid2, False, la),
                            "init_fails": state.get("init_fails", 0),
                            "prev_fails": fails_before,
                        },
                        [*trace, f"user_{act}_during_settle", "finish_settle"],
                    )
                )
            await ledger2.close()

    assert violations == {}, violations
    assert suspend_entries > 0, "BFS never entered a suspended settle!"
    assert resume_during_manual_settle > 0, "BFS never covered resume during manual settle!"
    assert len(seen) >= 15, len(seen)
    assert edges >= 40, edges


async def test_run_now_on_paused_watch_keeps_paused_after_settle(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "once.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        runner = WatchRunner(ledger, _FakeSched(ledger))  # type: ignore[arg-type]
        await runner.control_watch(w.watch_id, "pause")
        await runner.control_watch(w.watch_id, "run_now")
        leased = await ledger.list_leased_watches()
        assert leased, (
            "manual run_now should execute one round on a paused watch"
        )
        task = await ledger.get_task(leased[0].lease_task_id or "")
        if task is not None:
            await ledger.set_task_status(task.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        after = await ledger.get_watch(w.watch_id)
        assert after is not None
        assert after.state == "paused"
        assert after.next_check_at is None
    finally:
        await ledger.close()


class _CompletingSched(_FakeSched):
    """Marks launched watch tasks RUNNING and finishes them when asked."""

    def __init__(self, ledger: NikaLedger) -> None:
        super().__init__(ledger)
        self.launched: list[str] = []

    async def launch_watch_task(self, task: Any) -> None:
        self.launched.append(task.task_id)
        await self.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)

    async def finish_all(self) -> None:
        for tid in self.launched:
            cur = await self.ledger.get_task(tid)
            if cur is not None and cur.status == TaskStatus.RUNNING:
                await self.ledger.set_task_status(tid, TaskStatus.DONE)


async def test_done_run_now_pause_resume_settle_does_not_resurrect_stale_manual_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _facts(watch: Any, env: Any = None) -> dict[str, Any]:
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _facts)
    ledger = NikaLedger(tmp_path / "stale_manual.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        sched = _CompletingSched(ledger)
        runner = WatchRunner(ledger, sched)  # type: ignore[arg-type]
        await ledger.update_watch_state(w.watch_id, "done", next_check_at=None)
        await runner.control_watch(w.watch_id, "run_now")
        # Pause while the manual run is still in flight (so it never settles
        # through _settle_watch and last_receipt_json still carries the marker).
        await runner.control_watch(w.watch_id, "pause")
        await runner.control_watch(w.watch_id, "resume")
        resumed = await ledger.get_watch(w.watch_id)
        assert resumed is not None and resumed.state == "active"
        await sched.finish_all()
        await runner.reconcile_watches()
        settled = await ledger.get_watch(w.watch_id)
        assert settled is not None
        assert settled.state == "sleeping", settled.state
        assert settled.next_check_at is not None
    finally:
        await ledger.close()


async def test_rollback_manual_run_restores_paused_state(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "rollback_manual.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        await ledger.update_watch_state(
            w.watch_id, "paused", next_check_at=None
        )
        task = await ledger.try_wake_watch(
            w.watch_id, "manual:run_now", "check", manual=True
        )
        assert task is not None
        await ledger.rollback_watch_wake(
            w.watch_id, task.task_id, state="sleeping", next_check_at=None
        )
        after = await ledger.get_watch(w.watch_id)
        assert after is not None
        assert after.state == "paused"
    finally:
        await ledger.close()


async def test_resume_on_active_watch_keeps_lease_intact(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "resume_active.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        sched = _CompletingSched(ledger)
        runner = WatchRunner(ledger, sched)  # type: ignore[arg-type]
        task = await runner.wake_now(w.watch_id, "timer")
        assert task is not None
        before = await ledger.get_watch(w.watch_id)
        assert before is not None and before.state == "active"
        assert before.lease_task_id == task.task_id
        await runner.control_watch(w.watch_id, "resume")
        after = await ledger.get_watch(w.watch_id)
        assert after is not None
        assert after.state == "active"
        assert after.lease_task_id == task.task_id, (
            "resume orphaned active watch!"
        )
    finally:
        await ledger.close()


async def test_paused_run_now_approval_continuation_settles_back_to_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counterexample: paused -> run_now -> need_decision -> approve -> T3 done."""

    async def _facts(watch: Any, env: Any = None) -> dict[str, Any]:
        del watch, env
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _facts)
    ledger = NikaLedger(tmp_path / "approve.db")
    try:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name="w",
            goal="g",
            wake_spec={"interval_sec": 300},
        )
        runner = WatchRunner(ledger, _FakeSched(ledger))  # type: ignore[arg-type]
        await runner.control_watch(w.watch_id, "pause")
        await runner.control_watch(w.watch_id, "run_now")
        cur = await ledger.get_watch(w.watch_id)
        assert cur is not None and cur.lease_task_id
        t1_id = cur.lease_task_id
        await ledger.set_task_status(t1_id, TaskStatus.NEED_DECISION)
        await runner.reconcile_watches()
        res, t3, _ = await ledger.decide_approval_task(
            thread_key=f"watch:{w.watch_id}",
            approval_task_id=t1_id,
            latch_event_id="ev:bfs-approve",
            action="decide",
            decision="approve",
            source="web",
            prompt="approved",
        )
        assert res.get("ok") and t3 is not None
        await runner.notify_human_decision(f"watch:{w.watch_id}", t3.task_id)
        await ledger.set_task_status(t3.task_id, TaskStatus.RUNNING)
        await ledger.set_task_status(t3.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        settled = await ledger.get_watch(w.watch_id)
        assert settled is not None
        assert settled.state == "paused"
        assert settled.next_check_at is None
        assert not settled.lease_task_id
    finally:
        await ledger.close()
