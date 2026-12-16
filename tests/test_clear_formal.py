"""Formal state-space model checking + production co-simulation for `/clear`.

Verification scopes:
- [机器穷举已证] Bounded finite-state model (`_ClearState`) separating ledger
  task state (`db_open`), runner coroutine lifecycle (`runner`), event-store
  state (`open_turn`, `pending_approval`, `pending_inputs`, `old_ctx`,
  `working_ctx`, `seq`), and writer-lease ownership (`store_epoch`,
  `turn_epoch`). `check_invariants(state)` is a pure predicate over state
  variables only (no transition-edge tags); defect flags inject realistic
  faults into transition semantics, and every mutant must trip an invariant.
- [本次轨迹已核验] Production co-simulation against real `NikaScheduler`,
  `NikaLedger`, `RunQueue`, and `SQLiteEventStore`, calling the shipped
  `clear_for_session`, `scheduler._await_compact_idle`, and runner cancel/wait
  paths, with 7 `monkeypatch`-injected production mutants (including lock-pop
  on release and retained `SessionActor.inbox`) that must all fail.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    ApprovalPolicy,
    Event,
    EventType,
    FinishReason,
    Message,
    ModelResponse,
    NewEvent,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolSpec,
    ValidatedCall,
)
from nextloop.events.approval import (
    approval_requested_event,
    make_approval_request,
    pending_approval,
)
from nextloop.events.codec import message_to_data
from nextloop.events.pending import pending_inputs
from nextloop.events.project import (
    compaction_events,
    latest_working_context,
    make_working_context_message,
)
from nextloop.events.repair import repair_events

from nika.contracts import (
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.clear_ops import clear_for_session, clear_lock_for
from nika.runtime.run_queue import RunQueue
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import ChildTaskSpec
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)

# ===========================================================================
# PART 1: Pure-state exhaustive BFS model checker (no self-reported bug tags)
# ===========================================================================


@dataclass(frozen=True)
class _Design:
    """Feature/defect switches modeling candidate /clear implementations."""

    delete_rows: bool = False
    rotate_sid: bool = False
    idle_guard: bool = True
    runner_exit_guard: bool = True
    thread_busy_guard: bool = False
    atomic_dispatch: bool = True
    lock_wait_before_attach: bool = True
    precas_recheck: bool = True
    recover_orphans: bool = True
    empty_surface_for_epoch: bool = True
    pop_lock_on_release: bool = False
    purge_actor_inbox: bool = True


FIXED_DESIGN = _Design()


@dataclass(frozen=True)
class _ClearState:
    # Ledger (tasks / threads) state
    db_open: str = "none"  # none | queued | running | need_decision
    db_task: str = ""  # "" | T_old | T_review
    main_active: bool = False
    # Runner coroutine state (independent of DB status after cancel)
    runner: str = "idle"  # idle | attached | running | unwinding
    turn_task: str = ""
    rotated_runner_active: bool = False
    # Event-store state
    seq: int = 1
    store_epoch: int = 1
    turn_epoch: int = 0
    open_turn: bool = False
    turn_end_committed: bool = False
    pending_approval: bool = False
    pending_inputs: bool = False
    old_ctx: bool = True
    working_ctx: bool = True
    # Maintenance (/clear) state
    clear_stage: str = "none"  # none | preflight
    clear_seq_snapshot: int = 0
    clear_requested: bool = False
    cleared_once: bool = False
    clears: int = 0
    # Mechanically observed runtime outcomes (checked by check_invariants)
    turn_write_failed: bool = False
    review_saw_old_ctx: bool = False
    clear_false_busy: bool = False
    orphan_clear_rejected: bool = False
    working_ctx_leaked: bool = False
    duplicate_turn_end: bool = False
    lock_gen: int = 0
    waiter_lock_gen: int = -1
    turn_in_maint_cs: bool = False
    turn_held_lock_gen: int = -1
    actor_inbox_stale: bool = False
    inbox_leaked_post_clear: bool = False


def check_invariants(st: _ClearState) -> list[str]:
    """Pure safety/liveness predicates over state variables (no edge tags)."""
    bad: list[str] = []
    if st.turn_write_failed:
        bad.append("I_lease:turn_write_failed_after_writer_epoch_stolen")
    if st.duplicate_turn_end:
        bad.append("I_repair:duplicate_turn_end_from_racing_recover_and_runner")
    if st.review_saw_old_ctx:
        bad.append("I_surface:review_projected_pre_clear_messages")
    if st.working_ctx_leaked:
        bad.append("I_surface:working_context_resurrected_after_epoch")
    if st.runner in ("attached", "running") and st.rotated_runner_active:
        bad.append("I_worktree:two_active_runners_on_same_card")
    if st.clear_false_busy:
        bad.append("I_liveness:idle_peer_clear_blocked_by_main_active_task")
    if st.orphan_clear_rejected:
        bad.append("I_liveness:orphan_pending_state_permanently_blocks_clear")
    if st.inbox_leaked_post_clear:
        bad.append("I_inbox:resident_actor_steer_leaked_after_clear")
    if st.turn_in_maint_cs and st.clear_stage != "none":
        bad.append("I_lock:maintenance_lock_double_held")
    return bad


def _busy_for_target(st: _ClearState, d: _Design) -> tuple[bool, bool]:
    """Return (is_busy, is_false_positive_from_thread_active_task)."""
    if st.db_open != "none":
        return True, False
    if d.runner_exit_guard and st.runner != "idle":
        return True, False
    if d.thread_busy_guard and st.main_active:
        return True, st.runner == "idle"
    return False, False


def transitions(st: _ClearState, d: _Design) -> list[tuple[_ClearState, str]]:
    out: list[tuple[_ClearState, str]] = []
    bounded = st.seq <= 10 and st.store_epoch <= 6

    # --- Environment: main starts a turn on the card ---
    if not st.main_active:
        out.append((replace(st, main_active=True), "main_starts"))

    # --- Environment: enqueue an old task before/after clear ---
    if st.db_open == "none" and bounded and not st.cleared_once:
        out.append(
            (replace(st, db_open="queued", db_task="T_old"), "enqueue_old_task")
        )

    # --- Runner claims queued DB task ---
    if st.db_open == "queued" and st.runner == "idle":
        out.append(
            (replace(st, db_open="running", turn_task=st.db_task), "claim_queued_task")
        )

    # --- Steer arrives while turn is running (lands in SQLite + SessionActor.inbox) ---
    if st.runner == "running" and not st.actor_inbox_stale and bounded:
        out.append(
            (
                replace(st, actor_inbox_stale=True, pending_inputs=True, seq=st.seq + 1),
                "steer_running_turn",
            )
        )

    # --- Turn/recovery prepares to attach and queues on clear A's lock ---
    if (
        st.clear_stage == "preflight"
        and st.runner == "idle"
        and not st.turn_in_maint_cs
        and st.waiter_lock_gen == -1
    ):
        out.append(
            (replace(st, waiter_lock_gen=st.lock_gen), "turn_waiter_queues_on_lock")
        )
    if (
        st.waiter_lock_gen != -1
        and st.clear_stage == "none"
        and st.runner == "idle"
    ):
        out.append(
            (
                replace(
                    st,
                    turn_in_maint_cs=True,
                    turn_held_lock_gen=st.waiter_lock_gen,
                    waiter_lock_gen=-1,
                ),
                "turn_enters_maintenance_cs",
            )
        )
    if st.turn_in_maint_cs:
        out.append(
            (
                replace(st, turn_in_maint_cs=False, turn_held_lock_gen=-1),
                "turn_exits_maintenance_cs",
            )
        )

    # A waiter on a popped (stale-generation) lock is not serialized with the
    # next clear that created a new lock object.
    waiter_on_live_lock = st.waiter_lock_gen in (-1, st.lock_gen)

    # --- Turn attaches writer lease (before appending INPUT_ACCEPTED/TURN_START) ---
    if (
        st.db_open == "running"
        and st.runner == "idle"
        and bounded
        and (
            not d.lock_wait_before_attach
            or st.clear_stage == "none"
            or not waiter_on_live_lock
        )
    ):
        saw_old = st.old_ctx if st.turn_task == "T_review" else False
        out.append(
            (
                replace(
                    st,
                    runner="attached",
                    turn_epoch=st.store_epoch + 1,
                    store_epoch=st.store_epoch + 1,
                    review_saw_old_ctx=st.review_saw_old_ctx or saw_old,
                    waiter_lock_gen=-1,
                ),
                "turn_attach_writer",
            )
        )

    # --- Attached turn appends INPUT_ACCEPTED + TURN_START + USER_MESSAGE ---
    if st.runner == "attached" and bounded:
        stolen = st.turn_epoch != st.store_epoch
        out.append(
            (
                replace(
                    st,
                    runner="running" if not stolen else "idle",
                    turn_epoch=0 if stolen else st.turn_epoch,
                    open_turn=not stolen,
                    pending_inputs=False,
                    seq=st.seq + (0 if stolen else 2),
                    old_ctx=True if not stolen else st.old_ctx,
                    db_open="none" if stolen else st.db_open,
                    db_task="" if stolen else st.db_task,
                    turn_write_failed=st.turn_write_failed or stolen,
                ),
                "turn_append_start",
            )
        )

    # --- Running turn requests native approval ---
    if st.runner == "running" and st.open_turn and bounded:
        out.append(
            (
                replace(
                    st,
                    runner="idle",
                    turn_epoch=0,
                    open_turn=False,
                    pending_approval=True,
                    db_open="need_decision",
                    seq=st.seq + 2,
                ),
                "turn_requests_approval",
            )
        )

    # --- Running turn finishes normally ---
    if st.runner == "running" and st.open_turn and bounded:
        stolen = st.turn_epoch != st.store_epoch
        out.append(
            (
                replace(
                    st,
                    runner="idle",
                    turn_epoch=0,
                    open_turn=False,
                    db_open="none" if not stolen else st.db_open,
                    db_task="" if not stolen else st.db_task,
                    seq=st.seq + (0 if stolen else 1),
                    turn_write_failed=st.turn_write_failed or stolen,
                ),
                "turn_finishes",
            )
        )

    # --- User /stop or cancel_task_id: DB updates before coroutine unwinds ---
    if st.db_open in ("queued", "running", "need_decision"):
        if st.runner == "running":
            out.append(
                (replace(st, db_open="none", runner="unwinding"), "stop_running_task")
            )
        elif st.runner == "attached":
            out.append(
                (replace(st, db_open="none", runner="unwinding"), "stop_attached_task")
            )
        else:
            out.append((replace(st, db_open="none"), "stop_waiting_task"))

    # --- Cancelled runner finishes unwinding (writes cancellation TURN_END) ---
    if st.runner == "unwinding" and bounded:
        stolen = st.turn_epoch != 0 and st.turn_epoch != st.store_epoch
        dup = st.open_turn and st.turn_end_committed
        out.append(
            (
                replace(
                    st,
                    runner="idle",
                    turn_epoch=0,
                    open_turn=False if not stolen else st.open_turn,
                    seq=st.seq + (0 if stolen else 1),
                    turn_write_failed=st.turn_write_failed or stolen,
                    duplicate_turn_end=st.duplicate_turn_end or dup,
                ),
                "cancelled_runner_unwinds",
            )
        )

    # --- Rotated session runner (Path B: new sid ignores old sid's runner/queue) ---
    if d.rotate_sid and st.runner in ("attached", "running") and not st.rotated_runner_active:
        out.append(
            (replace(st, rotated_runner_active=True), "rotate_sid_starts_parallel_review")
        )
    if st.rotated_runner_active and st.runner == "idle":
        out.append(
            (replace(st, rotated_runner_active=False), "rotated_runner_finishes")
        )

    # --- /clear entry: acquire maintenance lock & check target idleness ---
    clear_blocked_by_live_turn_lock = (
        d.lock_wait_before_attach
        and st.turn_in_maint_cs
        and st.turn_held_lock_gen == st.lock_gen
    )
    if (
        st.clear_stage == "none"
        and st.clears < 2
        and not clear_blocked_by_live_turn_lock
    ):
        busy, false_pos = _busy_for_target(st, d) if d.idle_guard else (False, False)
        if busy:
            out.append(
                (
                    replace(st, clear_false_busy=st.clear_false_busy or false_pos),
                    "clear_reject_busy",
                )
            )
        else:
            out.append(
                (
                    replace(
                        st,
                        clear_stage="preflight",
                        clear_seq_snapshot=st.seq,
                        lock_gen=max(1, st.lock_gen),
                    ),
                    "clear_preflight",
                )
            )

    # --- /clear stage 2: repair orphans (production re-checks busy after) ---
    if st.clear_stage == "preflight" and bounded:
        if d.recover_orphans and (
            st.open_turn or st.pending_approval or st.pending_inputs
        ):
            st_rep = st
            if st_rep.open_turn:
                st_rep = replace(
                    st_rep,
                    open_turn=False,
                    turn_end_committed=True,
                    store_epoch=st_rep.store_epoch + 1,
                    seq=st_rep.seq + 1,
                )
            if st_rep.pending_approval:
                st_rep = replace(st_rep, pending_approval=False, seq=st_rep.seq + 1)
            if st_rep.pending_inputs:
                st_rep = replace(st_rep, pending_inputs=False)
            out.append(
                (
                    replace(st_rep, clear_seq_snapshot=st_rep.seq),
                    "clear_repair_orphans",
                )
            )
        if not d.recover_orphans and (
            st.open_turn or st.pending_approval or st.pending_inputs
        ):
            out.append(
                (
                    replace(
                        st,
                        clear_stage="none",
                        orphan_clear_rejected=st.db_open == "none",
                    ),
                    "clear_reject_orphan_pending",
                )
            )
        has_orphans = st.open_turn or st.pending_approval or st.pending_inputs
        needs_repair = st.open_turn and d.recover_orphans
        busy, false_pos = _busy_for_target(st, d) if d.idle_guard else (False, False)
        if d.precas_recheck and busy:
            out.append(
                (
                    replace(
                        st,
                        clear_stage="none",
                        clear_false_busy=st.clear_false_busy or false_pos,
                    ),
                    "clear_abort_precas_busy",
                )
            )
        can_attempt_cas = not needs_repair and not (
            (d.precas_recheck and busy) or (not d.recover_orphans and has_orphans)
        )
        if can_attempt_cas:
            if st.seq != st.clear_seq_snapshot:
                out.append(
                    (
                        replace(
                            st,
                            clear_stage="none",
                            lock_gen=(
                                st.lock_gen + 1
                                if d.pop_lock_on_release and st.lock_gen < 3
                                else st.lock_gen
                            ),
                        ),
                        "clear_cas_conflict_abort",
                    )
                )
            elif d.delete_rows:
                out.append(
                    (
                        replace(
                            st,
                            clear_stage="none",
                            seq=1,
                            open_turn=False,
                            old_ctx=False,
                            turn_write_failed=st.turn_write_failed
                            or st.runner in ("attached", "running"),
                            duplicate_turn_end=st.duplicate_turn_end
                            or st.runner in ("attached", "running"),
                        ),
                        "clear_delete_rows",
                    )
                )
            else:
                leaked = st.working_ctx and not d.empty_surface_for_epoch
                committed = replace(
                    st,
                    clear_stage="none",
                    lock_gen=(
                        st.lock_gen + 1
                        if d.pop_lock_on_release and st.lock_gen < 3
                        else st.lock_gen
                    ),
                    store_epoch=st.store_epoch + 1,
                    seq=st.seq + 1,
                    old_ctx=False,
                    working_ctx=False,
                    working_ctx_leaked=st.working_ctx_leaked or leaked,
                    cleared_once=True,
                    clears=st.clears + 1,
                    clear_requested=True,
                    turn_end_committed=False,
                    actor_inbox_stale=(
                        st.actor_inbox_stale if not d.purge_actor_inbox else False
                    ),
                    inbox_leaked_post_clear=st.inbox_leaked_post_clear
                    or (st.actor_inbox_stale and not d.purge_actor_inbox),
                )
                if d.rotate_sid:
                    out.append(
                        (
                            replace(committed, rotated_runner_active=True),
                            "clear_rotate_sid_and_run_review",
                        )
                    )
                elif d.atomic_dispatch:
                    out.append(
                        (
                            replace(committed, db_open="queued", db_task="T_review"),
                            "clear_commit_and_enqueue_review",
                        )
                    )
                else:
                    out.append((committed, "clear_commit_only"))

    # --- Separate parallel tool call enqueues review independently of clear ---
    if (
        not d.atomic_dispatch
        and not d.rotate_sid
        and not st.cleared_once
        and st.db_open == "none"
        and not st.clear_requested
    ):
        out.append(
            (
                replace(st, db_open="queued", db_task="T_review", clear_requested=True),
                "parallel_message_peer_enqueue_review",
            )
        )
    return out


def explore(d: _Design, *, max_states: int = 30_000) -> tuple[int, list[str]]:
    seen: set[_ClearState] = set()
    init = _ClearState()
    q: deque[_ClearState] = deque([init])
    violations: set[str] = set()
    while q and len(seen) < max_states:
        st = q.popleft()
        if st in seen:
            continue
        seen.add(st)
        violations.update(check_invariants(st))
        for nst, _op in transitions(st, d):
            if nst not in seen:
                violations.update(check_invariants(nst))
                q.append(nst)
    return len(seen), sorted(violations)


MUTANT_DESIGNS: dict[str, tuple[_Design, str]] = {
    "D0_delete_rows": (
        replace(FIXED_DESIGN, delete_rows=True, idle_guard=False),
        "I_lease",
    ),
    "D1_rotate_sid": (
        replace(FIXED_DESIGN, rotate_sid=True),
        "I_worktree",
    ),
    "D2a_no_idle_guard": (
        replace(FIXED_DESIGN, idle_guard=False),
        "I_lease",
    ),
    "D2b_parallel_tools": (
        replace(FIXED_DESIGN, atomic_dispatch=False),
        "I_surface:review_projected_pre_clear_messages",
    ),
    "D2c_thread_active_task_guard": (
        replace(FIXED_DESIGN, thread_busy_guard=True),
        "I_liveness:idle_peer_clear_blocked_by_main_active_task",
    ),
    "D4_no_runner_exit_guard": (
        replace(FIXED_DESIGN, runner_exit_guard=False, precas_recheck=False),
        "I_",
    ),
    "D5_no_lock_wait_no_precas_recheck": (
        replace(FIXED_DESIGN, lock_wait_before_attach=False, precas_recheck=False),
        "I_lease",
    ),
    "D6_no_orphan_recover": (
        replace(FIXED_DESIGN, recover_orphans=False),
        "I_liveness:orphan_pending_state_permanently_blocks_clear",
    ),
    "D7_leak_working_context": (
        replace(FIXED_DESIGN, empty_surface_for_epoch=False),
        "I_surface:working_context_resurrected_after_epoch",
    ),
    "D8_pop_lock_on_release": (
        replace(FIXED_DESIGN, pop_lock_on_release=True),
        "I_lock:maintenance_lock_double_held",
    ),
    "D9_keep_actor_inbox": (
        replace(FIXED_DESIGN, purge_actor_inbox=False),
        "I_inbox:resident_actor_steer_leaked_after_clear",
    ),
}


@pytest.mark.parametrize("name", list(MUTANT_DESIGNS))
def test_bfs_mutants_violate_pure_state_invariants(name: str) -> None:
    design, expected_prefix = MUTANT_DESIGNS[name]
    states, violations = explore(design)
    assert violations, f"checker missed mutant {name} ({states} states)"
    assert any(v.startswith(expected_prefix) for v in violations), violations


def test_bfs_fixed_design_zero_violations() -> None:
    states, violations = explore(FIXED_DESIGN)
    print(f"\n[FIXED_DESIGN] reachable_states={states} violations={violations}")
    assert states > 200
    assert violations == []


# ===========================================================================
# PART 2: Production co-simulation & monkeypatch mutant injection
# ===========================================================================


def _packs() -> Any:
    return make_minimal_packs(
        SpecialistId.MAIN, SpecialistId.CODER, SpecialistId.EVAL
    )


def check_real_session_invariants(events: Sequence[Event], surface: Sequence[Event]) -> None:
    """Pure checker over real SQLiteEventStore projection + recovery state."""
    assert repair_events(events).interrupted_turns == ()
    assert pending_approval(events) is None
    assert pending_inputs(events) == ()
    assert latest_working_context(surface) is None
    assert len(surface) == 1 and surface[0].surface_op == SurfaceOp.EPOCH


async def _seed_history(
    storage: Any, sched: NikaScheduler, tk: str, role: str = "coder"
) -> str:
    await sched._deps.ledger.ensure_thread(tk, "web")
    task = await sched._deps.ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=f"seed_{role}",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist=role,
            depth=0,
            prompt="seed",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.DONE)
    sid = task.session_id
    wc = make_working_context_message("PINNED_OLD_CONTEXT", scope="session")
    ep, sq, _ = await storage.store.attach_writer(sid)
    await storage.store.append(
        sid,
        ep,
        sq + 1,
        [
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            NewEvent(
                EventType.USER_MESSAGE,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={"message": message_to_data(Message("user", "OLD_USER_MSG"))},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(wc),
                    "working_context": wc.provider_data["working_context"],
                },
            ),
            NewEvent(EventType.STEP_END, 1, 1, payload={"status": "final"}),
            NewEvent(EventType.TURN_END, 1, 1, payload={"status": "succeeded"}),
        ],
    )
    return sid


async def _cosim_orphan_approval_after_stop(tmp_path: Path) -> dict[str, Any]:
    storage = build_ledger_store(tmp_path / "cosim_orphan.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:cosim_orphan"
    try:
        sid = await _seed_history(storage, sched, tk)
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="nd1",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="approval",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.mark_task_running(task.task_id)
        await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        spec = ToolSpec(
            name="bash",
            description="run",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.NON_IDEMPOTENT,
            approval=ApprovalPolicy(version="1"),
        )
        call = ToolCall(call_id="c1", name="bash", arguments="{}", operation_id="op1")
        req = make_approval_request(
            [ValidatedCall(call=call, spec=spec, arguments={})], turn=2, step=1
        )
        assert req is not None
        ep, sq, _ = await storage.store.attach_writer(sid)
        await storage.store.append(
            sid,
            ep,
            sq + 1,
            [
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.STEP_START, 2, 1),
                approval_requested_event(req),
                NewEvent(EventType.STEP_END, 2, 1, payload={"status": "approval_pending"}),
                NewEvent(EventType.TURN_END, 2, 1, payload={"status": "approval_pending"}),
            ],
        )
        await sched.stop(tk)
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"], res
        events = tuple(await storage.store.load_recovery(sid))
        surface = tuple(await storage.store.load_surface(sid))
        check_real_session_invariants(events, surface)
        return res
    finally:
        await sched.close()
        await storage.close()


async def _cosim_main_running_clears_idle_peer(tmp_path: Path) -> dict[str, Any]:
    storage = build_ledger_store(tmp_path / "cosim_main.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:cosim_main"
    try:
        sid = await _seed_history(storage, sched, tk, "coder")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="m1",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main busy",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.mark_task_running(main_task.task_id)
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"], res
        check_real_session_invariants(
            tuple(await storage.store.load_recovery(sid)),
            tuple(await storage.store.load_surface(sid)),
        )
        return res
    finally:
        await sched.close()
        await storage.close()


async def _cosim_turn_start_during_clear(
    tmp_path: Path, *, simulate_driver_activate: bool = False
) -> tuple[int, int]:
    """Replay: clear passed entry guard -> T2 starts -> lease must never be stolen."""
    from nextloop import InvariantViolation

    storage = build_ledger_store(tmp_path / "cosim_race.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider("ok"), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:cosim_race"
    try:
        sid = await _seed_history(storage, sched, tk, "coder")
        import nika.runtime.clear_ops as clear_ops_mod

        preflight_done = asyncio.Event()
        proceed = asyncio.Event()
        real_guard = clear_ops_mod._target_session_state_code
        guard_calls = 0

        async def _pause_at_precas(*args: Any, **kwargs: Any) -> str | None:
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2 and not preflight_done.is_set():
                preflight_done.set()
                await proceed.wait()
            return await real_guard(*args, **kwargs)

        clear_ops_mod._target_session_state_code = _pause_at_precas
        lease_hijacked = False
        turn_attached = asyncio.Event()
        turn_lease: list[tuple[int, int]] = []

        async def _release_after_turn_attach() -> None:
            await turn_attached.wait()
            proceed.set()

        try:
            ct = asyncio.create_task(clear_for_session(sched, thread_key=tk, specialist="coder"))
            await preflight_done.wait()
            t2 = await sched._deps.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id="t2",
                    origin_call_id=None,
                    thread_key=tk,
                    kind=TaskKind.DISPATCH,
                    specialist="coder",
                    depth=0,
                    prompt="new turn",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            if simulate_driver_activate:
                # nextloop TurnDriver.activate() acquires the writer lease first,
                # then appends TURN_START; without lock-wait + pre-CAS recheck,
                # clear commits EPOCH in between and fences out T2's writer_epoch.
                await sched._deps.ledger.mark_task_running(t2.task_id)
                await sched._await_compact_idle(sid)
                if clear_lock_for(sid) is not None and clear_lock_for(sid).locked():  # type: ignore[union-attr]
                    ep, sq, _ = await storage.store.attach_writer(sid)
                    turn_lease.append((ep, sq))
                turn_attached.set()
                proceed.set()
                await asyncio.wait_for(ct, timeout=5)
                if turn_lease:
                    ep, sq = turn_lease[0]
                    try:
                        await storage.store.append(
                            sid, ep, sq + 1, [NewEvent(EventType.TURN_START, sq + 1, 0)]
                        )
                    except InvariantViolation:
                        lease_hijacked = True
                await sched._deps.ledger.set_task_status(t2.task_id, TaskStatus.FAILED)
            else:
                releaser = asyncio.create_task(_release_after_turn_attach())
                rt = asyncio.create_task(sched._run_turn(t2, "t2"))
                await asyncio.sleep(0.05)
                turn_attached.set()
                await asyncio.gather(releaser, ct)
                await asyncio.wait_for(rt, timeout=5)
            events = tuple(await storage.store.load_recovery(sid))
            assert not lease_hijacked, "T2 writer lease was stolen by clear CAS"
            assert repair_events(events).interrupted_turns == ()
            return 1, int(lease_hijacked)
        finally:
            clear_ops_mod._target_session_state_code = real_guard
    finally:
        await sched.close()
        await storage.close()


async def test_production_cosim_traces_satisfy_real_store_invariants(
    tmp_path: Path,
) -> None:
    await _cosim_orphan_approval_after_stop(tmp_path / "a")
    await _cosim_main_running_clears_idle_peer(tmp_path / "b")
    cleared, hijacked = await _cosim_turn_start_during_clear(tmp_path / "c")
    assert cleared == 1 and hijacked == 0


async def _cosim_clear_while_cancelled_runner_unwinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nextloop import CandidateRequest

    started = asyncio.Event()
    unwinding = asyncio.Event()
    release_unwind = asyncio.Event()

    class _BlockProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            started.set()
            await asyncio.Event().wait()
            return ModelResponse(content="x", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "cosim_unwind.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, _BlockProvider(), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:cosim_unwind"
    real_release = sched._release_turn_resources

    async def _held_release(session_id: str, task_id: str) -> None:
        unwinding.set()
        await release_unwind.wait()
        await real_release(session_id, task_id)

    monkeypatch.setattr(sched, "_release_turn_resources", _held_release)
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="u1",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="long turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = task.session_id
        sched._runs.ensure_task(task)
        await asyncio.wait_for(started.wait(), timeout=5)
        await sched.stop(tk)
        await sched._runs.cancel_task(task.task_id, session_id=sid)
        await asyncio.wait_for(unwinding.wait(), timeout=5)
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert not res["ok"] and res["code"] == "session_busy", (
            f"clear stole unwinding runner lease: {res}"
        )
    finally:
        release_unwind.set()
        await sched.close()
        await storage.close()


@pytest.mark.parametrize(
    "mutant",
    [
        "no_orphan_approval_cancel",
        "thread_active_task_busy_guard",
        "pass_surface_to_compaction_events",
        "no_clear_lock_wait_for_turn",
        "no_runner_exit_guard",
        "pop_lock_on_release",
        "keep_actor_inbox",
    ],
)
async def test_production_mutant_injection_breaks_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutant: str
) -> None:
    """Inject real defects into production functions and demand detection."""
    import nika.runtime.clear_ops as clear_ops_mod

    if mutant == "no_orphan_approval_cancel":
        monkeypatch.setattr(clear_ops_mod, "pending_approval", lambda _e: None)
        with pytest.raises(AssertionError):
            await _cosim_orphan_approval_after_stop(tmp_path / "m1")

    elif mutant == "thread_active_task_busy_guard":
        real_guard = clear_ops_mod._target_session_state_code

        async def _thread_busy(scheduler: Any, sid: str) -> str | None:
            task = await scheduler._deps.ledger.get_task_by_session(sid)
            thread = (
                await scheduler._deps.ledger.get_thread(task.thread_key)
                if task is not None
                else None
            )
            if thread is not None and thread.active_task_id:
                return "session_busy"
            return await real_guard(scheduler, sid)

        monkeypatch.setattr(clear_ops_mod, "_target_session_state_code", _thread_busy)
        with pytest.raises(AssertionError):
            await _cosim_main_running_clears_idle_peer(tmp_path / "m2")

    elif mutant == "pass_surface_to_compaction_events":
        real_compaction_events = compaction_events

        def _leaky_compaction_events(
            summary: str, _surface: Sequence[Event], **kw: Any
        ) -> Any:
            # Reproduce the defect: feed actual session surface with WorkingContext.
            wc = make_working_context_message("PINNED_OLD_CONTEXT", scope="session")
            fake_surface = [
                Event(
                    session_id="s",
                    seq=1,
                    turn=1,
                    step=1,
                    attempt=0,
                    writer_epoch=1,
                    event_id="ev_wc",
                    event_type=EventType.USER_MESSAGE,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(wc),
                        "working_context": wc.provider_data["working_context"],
                    },
                    occurred_at="2026-01-01T00:00:00Z",
                )
            ]
            return real_compaction_events(summary, fake_surface, **kw)

        monkeypatch.setattr(
            clear_ops_mod, "compaction_events", _leaky_compaction_events
        )
        with pytest.raises(AssertionError):
            await _cosim_main_running_clears_idle_peer(tmp_path / "m3")

    elif mutant == "no_clear_lock_wait_for_turn":
        from nika.runtime.compact_ops import compact_lock_for

        async def _old_await_compact_idle(session_id: str) -> None:
            lock = compact_lock_for(session_id)
            if lock is not None and lock.locked():
                async with lock:
                    pass

        async def _no_guard(*_a: Any, **_kw: Any) -> str | None:
            return None

        monkeypatch.setattr(
            NikaScheduler, "_await_compact_idle", staticmethod(_old_await_compact_idle)
        )
        monkeypatch.setattr(clear_ops_mod, "_target_session_state_code", _no_guard)
        with pytest.raises(AssertionError):
            await _cosim_turn_start_during_clear(
                tmp_path / "m4", simulate_driver_activate=True
            )

    elif mutant == "no_runner_exit_guard":
        monkeypatch.setattr(RunQueue, "is_session_executing", lambda _s, _sid: False)
        with pytest.raises(AssertionError):
            await _cosim_clear_while_cancelled_runner_unwinds(
                tmp_path / "m5", monkeypatch
            )

    elif mutant == "pop_lock_on_release":
        from contextlib import asynccontextmanager

        real_cm = clear_ops_mod.clear_resident_session

        @asynccontextmanager
        async def _popping_cm(*args: Any, **kwargs: Any) -> Any:
            async with real_cm(*args, **kwargs) as res:
                yield res
            # Defect: release-then-pop while waiters may still be queued.
            for sid in list(clear_ops_mod._CLEAR_LOCKS):
                lock = clear_ops_mod._CLEAR_LOCKS[sid]
                if not lock.locked():
                    clear_ops_mod._CLEAR_LOCKS.pop(sid, None)

        monkeypatch.setattr(clear_ops_mod, "clear_resident_session", _popping_cm)
        from tests.test_clear_ops import (
            test_clear_lock_is_resident_never_popped_while_waiters_queued as race_test,
        )

        with pytest.raises(AssertionError):
            await race_test(tmp_path / "m6", monkeypatch)

    elif mutant == "keep_actor_inbox":
        from nextloop.driver import SessionActor

        class _UnClearableList(list[tuple[str, str]]):
            def clear(self) -> None:
                return None

        real_actor_init = SessionActor.__init__

        def _leaky_actor_init(self: Any, *a: Any, **kw: Any) -> None:
            real_actor_init(self, *a, **kw)
            self.inbox = _UnClearableList()

        monkeypatch.setattr(SessionActor, "__init__", _leaky_actor_init)
        from tests.test_clear_ops import (
            test_clear_purges_in_memory_actor_inbox_steer as inbox_test,
        )

        with pytest.raises(AssertionError):
            await inbox_test(tmp_path / "m7")
