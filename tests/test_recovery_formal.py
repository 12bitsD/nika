"""Exhaustive bounded model checking of async-wake and outbox recovery."""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TypeVar

from nika.contracts import (
    MAX_ASYNC_WAKE_RETRIES,
    TaskKind,
)
from nika.db import NikaLedger
from nika.ledger_records import ChildTaskSpec

S = TypeVar("S")
MAX_FAILURES = MAX_ASYNC_WAKE_RETRIES + 1
MAX_CRASHES = 2
MAX_OUTBOX_TICKS = 4


@dataclass(frozen=True)
class _WakeState:
    wake: str  # none|queued|running|interrupted|failed|done
    reply_marked: bool
    retries: int = 0
    daemon_up: bool = True
    stopped: bool = False
    exhausted_logged: bool = False
    crashes: int = 0
    requeues: int = 0


@dataclass(frozen=True)
class _OutboxState:
    row: str  # pending|sent
    pump: bool = False
    network_ok: bool = False
    sends: int = 0
    dry_ticks: int = 0
    recovered: bool = False


def _unwoken(st: _WakeState) -> bool:
    if st.reply_marked or st.stopped:
        return False
    return st.wake in ("none", "interrupted", "failed")


def _restart_wake(st: _WakeState) -> _WakeState:
    nxt = replace(st, daemon_up=True)
    if not _unwoken(nxt):
        return nxt
    if nxt.wake == "failed" and nxt.retries > MAX_ASYNC_WAKE_RETRIES:
        return nxt
    return replace(
        nxt,
        wake="queued",
        reply_marked=True,
        requeues=min(
            MAX_ASYNC_WAKE_RETRIES + 1,
            nxt.requeues + int(nxt.wake == "failed"),
        ),
    )


def _wake_transitions(
    st: _WakeState,
) -> list[tuple[str, _WakeState]]:
    out: list[tuple[str, _WakeState]] = []
    out.append(("restart_recover", _restart_wake(st)))
    if not st.daemon_up:
        return out
    if st.wake == "none" and not st.reply_marked:
        out.append(
            ("watch_deliver", replace(st, wake="queued", reply_marked=True))
        )
    if st.wake == "queued":
        out.append(("wake_start", replace(st, wake="running")))
    if st.wake in ("queued", "running") and not st.stopped:
        out.append(
            ("user_stop", replace(st, wake="interrupted", stopped=True))
        )
    if st.wake == "running":
        out.append(("wake_succeed", replace(st, wake="done")))
        retries = st.retries + 1
        within_cap = retries <= MAX_ASYNC_WAKE_RETRIES
        out.append(
            (
                "wake_fail",
                replace(
                    st,
                    wake="failed",
                    retries=retries,
                    reply_marked=not within_cap,
                    exhausted_logged=not within_cap,
                ),
            )
        )
    if st.crashes < MAX_CRASHES:
        crashed = replace(st, daemon_up=False, crashes=st.crashes + 1)
        if st.wake == "running":
            crashed = replace(
                crashed, wake="interrupted", reply_marked=False
            )
        out.append(("crash", crashed))
    return out


def _outbox_transitions(
    st: _OutboxState,
) -> list[tuple[str, _OutboxState]]:
    if not st.recovered:
        # Startup drain hits 429; seeing pending rows kicks the retry pump.
        return [("startup_recover", replace(st, pump=True, recovered=True))]
    out: list[tuple[str, _OutboxState]] = [
        (
            "network_ok" if not st.network_ok else "network_429",
            replace(st, network_ok=not st.network_ok, dry_ticks=0),
        )
    ]
    if st.pump and (st.network_ok or st.dry_ticks < MAX_OUTBOX_TICKS):
        dry = 0 if st.network_ok else st.dry_ticks + 1
        nxt = replace(st, dry_ticks=dry)
        if st.row == "pending" and st.network_ok:
            nxt = replace(nxt, row="sent", sends=st.sends + 1, pump=False)
        out.append(("pump_tick", nxt))
    return out


def _explore(
    initial: S, step: Callable[[S], list[tuple[str, S]]]
) -> dict[S, tuple[S | None, str]]:
    parents: dict[S, tuple[S | None, str]] = {initial: (None, "init")}
    queue: deque[S] = deque([initial])
    while queue:
        cur = queue.popleft()
        for label, nxt in step(cur):
            if nxt not in parents:
                parents[nxt] = (cur, label)
                queue.append(nxt)
    return parents


def _trace(parents: dict[S, tuple[S | None, str]], target: S) -> str:
    steps: list[str] = []
    cur: S | None = target
    while cur is not None:
        prev, label = parents[cur]
        steps.append(f"{label} -> {cur}")
        cur = prev
    return "\n".join(reversed(steps))


def _reachable(
    start: S,
    edges: dict[S, list[S]],
    goal: Callable[[S], bool],
) -> S | None:
    seen = {start}
    queue: deque[S] = deque([start])
    while queue:
        cur = queue.popleft()
        if goal(cur):
            return cur
        for nxt in edges.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return None


def _check_wake_invariants(
    parents: dict[_WakeState, tuple[_WakeState | None, str]],
    step: Callable[[_WakeState], list[tuple[str, _WakeState]]],
) -> None:
    edges = {s: [n for _, n in step(s)] for s in parents}
    coop = {
        s: [
            n
            for lbl, n in step(s)
            if lbl not in ("wake_fail", "user_stop")
        ]
        for s in parents
    }
    for st in parents:
        assert st.retries <= MAX_FAILURES, _trace(parents, st)
        assert st.requeues <= MAX_ASYNC_WAKE_RETRIES, _trace(parents, st)
        if st.retries > MAX_ASYNC_WAKE_RETRIES:
            assert st.wake == "failed", _trace(parents, st)
            assert st.exhausted_logged, _trace(parents, st)
            revived = _reachable(
                st, edges, lambda s: s.wake in ("queued", "running", "done")
            )
            assert revived is None, _trace(parents, revived)
        if st.stopped:
            revived = _reachable(
                st, edges, lambda s: s.wake in ("queued", "running", "done")
            )
            assert revived is None, _trace(parents, revived)
        needs_wake = (
            not st.stopped
            and st.retries <= MAX_ASYNC_WAKE_RETRIES
            and st.wake != "done"
        )
        if needs_wake:
            done = _reachable(st, coop, lambda s: s.wake == "done")
            assert done is not None, _trace(parents, st)


def _sent_goal(s: _OutboxState) -> bool:
    return s.row == "sent" and s.sends == 1 and not s.pump


def _check_outbox_invariants(
    parents: dict[_OutboxState, tuple[_OutboxState | None, str]],
    step: Callable[[_OutboxState], list[tuple[str, _OutboxState]]],
) -> None:
    edges = {s: [n for _, n in step(s)] for s in parents}
    for st in parents:
        assert st.sends <= 1, _trace(parents, st)
        if st.recovered and st.row == "pending":
            assert st.pump, _trace(parents, st)
            assert _reachable(st, edges, _sent_goal) is not None, _trace(
                parents, st
            )
        if st.row == "sent":
            assert st.sends == 1 and not st.pump, _trace(parents, st)
            resent = _reachable(st, edges, lambda s: s.sends > 1)
            assert resent is None, _trace(parents, resent)


def test_formal_async_wake_recovery_exhaustive() -> None:
    parents = _explore(
        _WakeState(wake="none", reply_marked=False), _wake_transitions
    )
    assert len(parents) == 77
    _check_wake_invariants(parents, _wake_transitions)


def test_formal_outbox_startup_recovery_exhaustive() -> None:
    parents = _explore(_OutboxState(row="pending"), _outbox_transitions)
    assert len(parents) == 9
    _check_outbox_invariants(parents, _outbox_transitions)


def test_formal_wake_model_flags_uncapped_retry() -> None:
    def uncapped(st: _WakeState) -> list[tuple[str, _WakeState]]:
        return [
            (
                lbl,
                replace(n, retries=0, reply_marked=False)
                if lbl == "wake_fail"
                else n,
            )
            for lbl, n in _wake_transitions(st)
        ]

    parents = _explore(_WakeState(wake="none", reply_marked=False), uncapped)
    try:
        _check_wake_invariants(parents, uncapped)
    except AssertionError as exc:
        assert "restart_recover" in str(exc)
    else:
        raise AssertionError("uncapped retry must fail model checking")


def test_formal_outbox_model_flags_missing_retry_kick() -> None:
    def no_kick(st: _OutboxState) -> list[tuple[str, _OutboxState]]:
        if not st.recovered:
            return [("startup_recover", replace(st, recovered=True))]
        return _outbox_transitions(st)

    parents = _explore(_OutboxState(row="pending"), no_kick)
    try:
        _check_outbox_invariants(parents, no_kick)
    except AssertionError as exc:
        assert "startup_recover" in str(exc)
    else:
        raise AssertionError("missing retry kick must fail model checking")


def _apply_wake_row(
    conn: sqlite3.Connection, *, tid: str, st: _WakeState
) -> None:
    conn.execute(
        "UPDATE tasks SET status = ?, wake_retries = ?, stop_reason = ? "
        "WHERE task_id = ?",
        (st.wake, st.retries, "user_stopped" if st.stopped else "", tid),
    )


def _mark_delivered(conn: sqlite3.Connection, *, cid: str) -> None:
    conn.execute(
        "UPDATE tasks SET reply_delivered_at = '2026-01-01' WHERE task_id = ?",
        (cid,),
    )


def _child_spec(tk: str, ev: str, parent_id: str) -> ChildTaskSpec:
    return ChildTaskSpec(
        parent_task_id=parent_id,
        origin_event_id=ev,
        origin_call_id="call_c",
        thread_key=tk,
        kind=TaskKind.DISPATCH,
        specialist="coder",
        depth=0,
        prompt="coder",
        async_wait=True,
    )


async def _seed_equiv_child(
    ledger: NikaLedger, idx: int, st: _WakeState
) -> str:
    tk = f"web:eq_{idx}"
    parent = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=f"ev_p_{idx}",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist="main",
            depth=0,
            prompt="main",
        )
    )
    child = await ledger.create_card_agent_task(
        _child_spec(tk, f"ev_c_{idx}", parent.task_id)
    )
    for tid, tag in ((parent.task_id, "fp"), (child.task_id, "fc")):
        await ledger.mark_task_running(tid)
        await ledger.settle_delivered(tid, tag, tag)
    if st.reply_marked:
        await ledger._run_write(partial(_mark_delivered, cid=child.task_id))
    if st.wake != "none":
        wake = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=None,
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=1,
                prompt="w",
            )
        )
        await ledger._run_write(
            partial(_apply_wake_row, tid=wake.task_id, st=st)
        )
    return child.task_id


async def test_unwoken_sql_matches_model_on_reachable_states(
    tmp_path: Path,
) -> None:
    """Cross-check the formal unwoken predicate against real SQLite SQL."""
    ledger = NikaLedger(tmp_path / "equiv.db")
    try:
        parents = _explore(
            _WakeState(wake="none", reply_marked=False), _wake_transitions
        )
        for idx, st in enumerate(parents):
            cid = await _seed_equiv_child(ledger, idx, st)
            found = await ledger.list_unwoken_detached_children()
            got = any(c.task_id == cid for c, _ in found)
            assert got == _unwoken(st), st
    finally:
        await ledger.close()
