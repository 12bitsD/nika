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
        self._deps = SimpleNamespace(store=None, event_bus=None)

    async def stop(self, thread_key: str) -> bool:
        cancelled = await self.ledger.cancel_open_card_tasks_detailed(
            thread_key, stop_reason="user_stop"
        )
        return bool(cancelled)

    async def launch_watch_task(self, task: Any) -> None:
        return None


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
    return {
        "db": _db_bytes(ledger, tmp_path),
        "task_status": t.status.value if t else "none",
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
        for oc in ("completed", "interrupted", "running")
    }
    gate.release = True
    for oc in ("completed", "interrupted", "running"):
        ledger, runner, wid = await _open_from(seeds[oc][0], tmp_db)
        await runner.reconcile_watches()
        w = await ledger.get_watch(wid)
        seeds[oc] = (_db_bytes(ledger, snap_dir), w.consecutive_failures if w else 0)
        await ledger.close()
    gate.release = False
    queue: list[tuple[dict[str, Any], list[str]]] = []
    for oc, (raw, init_fails) in seeds.items():
        ledger, _runner, wid = await _open_from(raw, tmp_db)
        snap = await _snap(ledger, snap_dir, wid, False, None)
        snap["init_fails"] = init_fails
        await ledger.close()
        queue.append((snap, [f"settled_{oc}"]))

    seen: set[str] = set()
    violations: dict[str, str] = {}
    edges = 0
    max_depth = 4
    while queue:
        state, trace = queue.pop(0)
        key = json.dumps(
            {k: v for k, v in state.items() if k not in ("db", "init_fails")},
            sort_keys=True,
        )
        if key in seen:
            continue
        seen.add(key)

        if not state["suspended"]:
            la = state["last_action"] or ""
            if la.endswith("pause") or any(
                t.endswith("pause_during_settle") for t in trace
            ):
                if state["state"] != "paused" or state["next_check_set"]:
                    violations.setdefault(
                        "W1_PAUSED_WATCH_RESURRECTED",
                        f"{' -> '.join(trace)} => state={state['state']}",
                    )
                if state["fails"] > state.get("init_fails", 0):
                    violations.setdefault(
                        "W2_PAUSE_COUNTED_AS_FAILURE",
                        f"{' -> '.join(trace)} => fails={state['fails']}",
                    )
            if "user_pause -> user_run_now" in " -> ".join(trace):
                # Only flag once the manual run itself has settled.
                if (
                    state["task_status"] in ("done", "interrupted", "failed")
                    and state["state"] != "paused"
                ):
                    violations.setdefault(
                        "W3_RUN_NOW_SILENTLY_UNPAUSES",
                        f"{' -> '.join(trace)} => state={state['state']}",
                    )
        if len(trace) - 1 >= max_depth:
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
                    {**await _snap(ledger, snap_dir, wid, False, state["last_action"]), "init_fails": state.get("init_fails", 0)},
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
                queue.append(
                    (
                        {**await _snap(ledger, snap_dir, wid, True, state["last_action"]), "init_fails": state.get("init_fails", 0)},
                        [*trace, "begin_settle"],
                    )
                )
            gate.release = True
            await settle_task
        await ledger.close()

        for act in ("pause", "resume", "run_now"):
            gate.suspended = False
            gate.entered.clear()
            gate.release = False
            ledger2, runner2, wid2 = await _open_from(state["db"], tmp_db)
            st2: asyncio.Task[Any] | None = None
            if state["suspended"]:
                st2 = asyncio.create_task(runner2.reconcile_watches())
                if not gate.entered.is_set():
                    
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(gate.entered.wait(), timeout=0.05)
            await runner2.control_watch(wid2, act)
            la = f"{state['last_action']}->{act}" if state["last_action"] else act
            edges += 1
            if st2 is None or not gate.suspended:
                gate.release = True
                if st2 is not None:
                    await st2
                queue.append(
                    (
                        {**await _snap(ledger2, snap_dir, wid2, False, la), "init_fails": state.get("init_fails", 0)},
                        [*trace, f"user_{act}"],
                    )
                )
            else:
                gate.release = True
                await st2
                queue.append(
                    (
                        {**await _snap(ledger2, snap_dir, wid2, False, la), "init_fails": state.get("init_fails", 0)},
                        [*trace, f"user_{act}_during_settle", "finish_settle"],
                    )
                )
            await ledger2.close()

    assert violations == {}, violations
    assert len(seen) >= 50, len(seen)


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
        assert leased, "manual run_now should execute one round on a paused watch"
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
