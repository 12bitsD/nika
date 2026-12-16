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
from nika.outbox_policy import MAX_OUTBOX_ATTEMPTS
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec

S = TypeVar("S")
MAX_FAILURES = MAX_ASYNC_WAKE_RETRIES + 1


@dataclass(frozen=True)
class _WakeState:
    wake: str  # none|queued|running|failed|done
    reply_marked: bool
    retries: int = 0
    daemon_up: bool = True
    stopped: bool = False
    exhausted_logged: bool = False
    requeues: int = 0


def _unwoken(st: _WakeState) -> bool:
    if st.reply_marked or st.stopped or st.retries > MAX_ASYNC_WAKE_RETRIES:
        return False
    return st.wake in ("none", "failed")


def _wake_nonterminal_failure(st: _WakeState) -> _WakeState:
    """Shared FAILED / consecutive-INTERRUPTED budget transition."""
    retries = st.retries + 1
    within_cap = retries <= MAX_ASYNC_WAKE_RETRIES
    return replace(
        st,
        wake="failed",
        retries=retries,
        reply_marked=not within_cap,
        exhausted_logged=not within_cap,
    )


def _requeue_wake(st: _WakeState) -> _WakeState:
    return replace(
        st,
        wake="queued",
        reply_marked=True,
        requeues=st.requeues + int(st.wake == "failed"),
    )


def _wake_boot_transitions(st: _WakeState) -> list[tuple[str, _WakeState]]:
    # Process boot settles any in-flight RUNNING wake (charging the same
    # persistent budget) and runs the startup unwoken-children scan.
    booted = _wake_nonterminal_failure(st) if st.wake == "running" else st
    booted = replace(booted, daemon_up=True)
    out = [("restart_recover", booted)]
    if _unwoken(booted):
        out.append(("startup_scan", _requeue_wake(booted)))
    return out


def _wake_live_transitions(st: _WakeState) -> list[tuple[str, _WakeState]]:
    # Unconditional crash: no artificial cap on how many times the process dies.
    out = [("crash", replace(st, daemon_up=False))]
    # Live-process backoff pump: requeues FAILED wakes without any restart.
    if st.wake == "failed" and _unwoken(st):
        out.append(("live_wake_retry", _requeue_wake(st)))
    if st.wake == "none" and _unwoken(st):
        out.append(
            ("watch_deliver", replace(st, wake="queued", reply_marked=True))
        )
    if st.wake == "queued":
        out.append(("wake_start", replace(st, wake="running")))
    if st.wake in ("queued", "running") and not st.stopped:
        out.append(("user_stop", replace(st, wake="failed", stopped=True)))
    if st.wake == "running":
        out.append(("wake_succeed", replace(st, wake="done")))
        out.append(("wake_fail", _wake_nonterminal_failure(st)))
    return out


def _wake_transitions(
    st: _WakeState,
) -> list[tuple[str, _WakeState]]:
    if not st.daemon_up:
        return _wake_boot_transitions(st)
    return _wake_live_transitions(st)


@dataclass(frozen=True)
class _OutboxState:
    """One outbox intent retried by the backoff pump with/without dedup."""

    row: str  # pending|sent|failed
    dedup: bool  # whether remote transport deduplicates idempotency_key
    remote_seen: bool = False  # remote has accepted this idempotency_key
    remote_msgs: int = 0  # externally visible messages created remotely
    attempts: int = 0
    category: str = ""  # permanent|ambiguous|retryable
    pump: bool = True


def _outbox_transitions(
    st: _OutboxState,
) -> list[tuple[str, _OutboxState]]:
    if st.row != "pending":
        return []
    out: list[tuple[str, _OutboxState]] = []
    attempts = st.attempts + 1

    # 1) Permanent 4xx rejection: immediate diagnosable terminal failure.
    out.append(
        (
            "remote_400",
            replace(
                st,
                row="failed",
                attempts=attempts,
                category="permanent",
                pump=False,
            ),
        )
    )

    # 2) Transient 429 before remote acceptance: bounded retry, no remote copy.
    if attempts >= MAX_OUTBOX_ATTEMPTS:
        out.append(
            (
                "remote_429",
                replace(
                    st,
                    row="failed",
                    attempts=attempts,
                    category="retryable",
                    pump=False,
                ),
            )
        )
    else:
        out.append(
            ("remote_429", replace(st, attempts=attempts, category="retryable"))
        )

    # 3) Remote accepts and ack arrives (or dedup hit returns prior ack).
    out.append(
        (
            "remote_ack",
            replace(
                st,
                row="sent",
                attempts=attempts,
                remote_seen=True,
                remote_msgs=st.remote_msgs
                + (0 if st.remote_seen and st.dedup else 1),
                pump=False,
            ),
        )
    )

    # 4) Remote accepts but confirmation is lost (timeout / connection drop).
    if not st.remote_seen:
        after_accept = replace(
            st, remote_seen=True, remote_msgs=st.remote_msgs + 1
        )
    else:
        # Retry hits remote dedup (no duplicate) or re-sends without dedup.
        after_accept = (
            replace(st)
            if st.dedup
            else replace(st, remote_msgs=st.remote_msgs + 1)
        )
    if attempts >= MAX_OUTBOX_ATTEMPTS:
        out.append(
            (
                "remote_lose_ack",
                replace(
                    after_accept,
                    row="failed",
                    attempts=attempts,
                    category="ambiguous",
                    pump=False,
                ),
            )
        )
    else:
        out.append(
            (
                "remote_lose_ack",
                replace(after_accept, attempts=attempts, category="ambiguous"),
            )
        )
    return out


def _explore(
    initial: S,
    step: Callable[[S], list[tuple[str, S]]],
    *,
    max_states: int = 20_000,
) -> dict[S, tuple[S | None, str]]:
    parents: dict[S, tuple[S | None, str]] = {initial: (None, "init")}
    queue: deque[S] = deque([initial])
    while queue:
        if len(parents) > max_states:
            raise AssertionError(
                f"state space exceeded {max_states} states (unbounded)"
            )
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
    # Cooperative in-process liveness: no crash, restart, or LLM failure.
    coop = {
        s: [
            n
            for lbl, n in step(s)
            if lbl
            in (
                "live_wake_retry",
                "watch_deliver",
                "wake_start",
                "wake_succeed",
            )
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
            st.daemon_up
            and not st.stopped
            and st.retries <= MAX_ASYNC_WAKE_RETRIES
            and st.wake != "done"
        )
        if needs_wake:
            done = _reachable(st, coop, lambda s: s.wake == "done")
            assert done is not None, _trace(parents, st)


def _check_outbox_invariants(
    parents: dict[_OutboxState, tuple[_OutboxState | None, str]],
    step: Callable[[_OutboxState], list[tuple[str, _OutboxState]]],
) -> None:
    for st in parents:
        assert st.attempts <= MAX_OUTBOX_ATTEMPTS, _trace(parents, st)
        assert st.remote_msgs <= st.attempts, _trace(parents, st)
        if st.category == "permanent":
            assert st.row == "failed" and st.attempts >= 1, _trace(parents, st)
        if st.row in ("sent", "failed"):
            assert not st.pump, _trace(parents, st)
            assert step(st) == [], _trace(parents, st)
        if st.dedup:
            assert st.remote_msgs <= 1, _trace(parents, st)


def test_formal_async_wake_recovery_exhaustive() -> None:
    parents = _explore(
        _WakeState(wake="none", reply_marked=False), _wake_transitions
    )
    assert len(parents) == 32
    _check_wake_invariants(parents, _wake_transitions)


def test_formal_outbox_startup_recovery_exhaustive() -> None:
    with_dedup = _explore(
        _OutboxState(row="pending", dedup=True), _outbox_transitions
    )
    without_dedup = _explore(
        _OutboxState(row="pending", dedup=False), _outbox_transitions
    )
    assert len(with_dedup) > 10 and len(without_dedup) > 10
    _check_outbox_invariants(with_dedup, _outbox_transitions)
    _check_outbox_invariants(without_dedup, _outbox_transitions)
    # Honesty check: WITHOUT remote dedup, a lost ack followed by a retry CAN
    # create 2 external messages; claiming external exactly-once is false.
    edges = {s: [n for _, n in _outbox_transitions(s)] for s in without_dedup}
    dup = _reachable(
        _OutboxState(row="pending", dedup=False),
        edges,
        lambda s: s.remote_msgs > 1,
    )
    assert dup is not None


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

    try:
        parents = _explore(
            _WakeState(wake="none", reply_marked=False), uncapped
        )
        _check_wake_invariants(parents, uncapped)
    except AssertionError as exc:
        assert "unbounded" in str(exc) or "wake_fail" in str(exc)
    else:
        raise AssertionError("uncapped retry must fail model checking")


def test_formal_outbox_model_flags_unbounded_retry() -> None:
    def uncapped(st: _OutboxState) -> list[tuple[str, _OutboxState]]:
        if st.row != "pending":
            return []
        return [
            ("remote_429", replace(st, attempts=st.attempts + 1)),
        ]

    try:
        parents = _explore(_OutboxState(row="pending", dedup=True), uncapped)
        _check_outbox_invariants(parents, uncapped)
    except AssertionError as exc:
        assert "unbounded" in str(exc) or "remote_429" in str(exc)
    else:
        raise AssertionError("unbounded outbox retry must fail model checking")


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


def test_formal_consecutive_crashes_must_consume_persistent_budget() -> None:
    """Without charging crashes to wake_retries, consecutive crashes loop."""

    def old_crash_only(st: _WakeState) -> list[tuple[str, _WakeState]]:
        return [
            (lbl, nxt)
            for lbl, nxt in _wake_transitions(st)
            if lbl != "wake_fail" and lbl != "user_stop"
        ]

    parents = _explore(
        _WakeState(wake="none", reply_marked=False), old_crash_only
    )
    states = list(parents)
    assert any(s.retries > MAX_ASYNC_WAKE_RETRIES for s in states), (
        "consecutive crashes/interrupts never hit the retry cap"
    )


async def test_outbox_model_paths_match_sqlite_terminal_states(
    tmp_path: Path,
) -> None:
    """Replay representative model traces through NikaLedger on real SQLite."""
    from nika.contracts import ReplyKind, ReplyTarget
    from nika.outbox_policy import classify_outbox_failure

    scenarios: list[tuple[list[str], str, int]] = [
        (["remote_400"], "failed", 1),
        (["remote_429"] * MAX_OUTBOX_ATTEMPTS, "failed", MAX_OUTBOX_ATTEMPTS),
        (
            ["remote_lose_ack"] * MAX_OUTBOX_ATTEMPTS,
            "failed",
            MAX_OUTBOX_ATTEMPTS,
        ),
        (["remote_429", "remote_ack"], "sent", 2),
        (["remote_429", "remote_400"], "failed", 2),
    ]
    for idx, (actions, expected_row, expected_attempts) in enumerate(scenarios):
        ledger = NikaLedger(tmp_path / f"ob_{idx}.db")
        try:
            rec = await ledger.ensure_outbox_intent(
                thread_key=f"web:ob_{idx}",
                task_id=None,
                kind="final",
                idempotency_key=f"k_{idx}",
                reply_target=ReplyTarget(
                    kind=ReplyKind.FEISHU_CARD, channel_id="oc_test"
                ),
                text="payload",
            )
            st = _OutboxState(row="pending", dedup=True)
            current = rec
            for act in actions:
                step_map = dict(_outbox_transitions(st))
                assert act in step_map
                st = step_map[act]
                if st.row == "sent":
                    await ledger.mark_outbox_sent(
                        current.outbox_id, external_id="om_1"
                    )
                else:
                    exc_by_act = {
                        "remote_400": RuntimeError("400 invalid chat_id"),
                        "remote_lose_ack": TimeoutError("ack lost"),
                        "remote_429": RuntimeError("429 Too Many Requests"),
                    }
                    exc = exc_by_act.get(act, RuntimeError("429"))
                    failure = classify_outbox_failure(
                        exc, attempts=current.attempts + 1, remote_dedup=True
                    )
                    await ledger.mark_outbox_attempt_failed(
                        current.outbox_id,
                        failure.detail,
                        terminal=failure.terminal,
                    )
                got = await ledger.get_outbox_intent(rec.idempotency_key)
                assert got is not None
                assert got.status == st.row
                assert got.attempts == st.attempts
                current = got
            assert st.row == expected_row and st.attempts == expected_attempts
        finally:
            await ledger.close()


@dataclass(frozen=True)
class _DrainState:
    """Drainer batch lifecycle under flush() cancellation."""

    queued: int  # deltas not yet popped from the bridge queue
    popped: int  # deltas popped into the current batch, not yet committed
    persisted: int  # deltas committed to SQLite
    phase: str  # idle|collecting|persisting|done
    flush_cancelled: bool = False
    shielded: bool = True


def _drain_transitions(
    st: _DrainState,
) -> list[tuple[str, _DrainState]]:
    if st.phase == "done":
        return []
    out: list[tuple[str, _DrainState]] = []
    if st.phase == "idle" and st.queued > 0:
        take = st.queued
        out.append(
            (
                "pop_batch",
                replace(st, queued=0, popped=take, phase="collecting"),
            )
        )
    if st.phase == "collecting":
        out.append(("begin_sqlite_await", replace(st, phase="persisting")))
    if st.phase == "persisting":
        if not st.flush_cancelled:
            out.append(("cancel_flush", replace(st, flush_cancelled=True)))
            out.append(
                (
                    "sqlite_commit",
                    replace(
                        st,
                        persisted=st.persisted + st.popped,
                        popped=0,
                        phase="done",
                    ),
                )
            )
        elif st.shielded:
            # Shielded emit task finishes the SQLite write before unwinding.
            out.append(
                (
                    "shielded_commit",
                    replace(
                        st,
                        persisted=st.persisted + st.popped,
                        popped=0,
                        phase="done",
                    ),
                )
            )
        else:
            # Unshielded await is cancelled mid-write; finally marks task_done
            # and the in-flight batch is lost from both queue and ledger.
            out.append(
                (
                    "cancelled_mid_write",
                    replace(st, popped=0, phase="done"),
                )
            )
    return out


def test_formal_stream_cancel_mid_persist_exhaustive() -> None:
    parents = _explore(
        _DrainState(queued=3, popped=0, persisted=1, phase="idle"),
        _drain_transitions,
    )
    assert len(parents) > 3
    for st in parents:
        assert st.persisted + st.popped + st.queued == 4
        if st.phase == "done":
            assert st.persisted == 4, _trace(parents, st)

    unshielded_parents = _explore(
        _DrainState(
            queued=3, popped=0, persisted=1, phase="idle", shielded=False
        ),
        _drain_transitions,
    )
    lost = [
        st
        for st in unshielded_parents
        if st.phase == "done" and st.persisted == 1
    ]
    assert lost, "unshielded model must reproduce the 1/4 data-loss trace"


async def test_stream_drain_model_matches_sqlite_persistence(
    tmp_path: Path,
) -> None:
    """Cross-check the model's terminal state counts against NikaLedger."""
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

    ledger = NikaLedger(tmp_path / "drain_model.db")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_dm",
                "web",
                "web:dm",
                "hello",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        st = _DrainState(queued=3, popped=0, persisted=1, phase="idle")
        await ledger.append_output_events_batch(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            items=[("text_delta", {"delta": "d0 "})],
        )
        for wanted in (
            "pop_batch",
            "begin_sqlite_await",
            "cancel_flush",
            "shielded_commit",
        ):
            step_map = dict(_drain_transitions(st))
            assert wanted in step_map
            st = step_map[wanted]
            if wanted == "shielded_commit":
                await ledger.append_output_events_batch(
                    thread_key=task.thread_key,
                    task_id=task.task_id,
                    session_id=task.session_id,
                    specialist="main",
                    items=[
                        ("text_delta", {"delta": f"d{i} "}) for i in range(1, 4)
                    ],
                )
        rows = await ledger.list_output_events(task.thread_key, limit=20)
        persisted = sum(1 for r in rows if r.kind == "text_delta")
        assert st.phase == "done" and persisted == st.persisted == 4
    finally:
        await ledger.close()
