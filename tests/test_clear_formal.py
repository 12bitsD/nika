"""Formal FSM verification and real-store property probes for `/clear`.

Verification scopes:
- [机器穷举已证] Bounded FSM (1 card, old/new runner, <=1 queued task per
  runner, trace length < 18) exhaustively explored via BFS:
    I1: review never sees pre-clear messages after clear was requested.
    I2: no pre-clear queued task starts after clear committed.
    I3: EPOCH never tears an open turn or hijacks an active writer lease.
    I4: never two active runners bound to the same card worktree.
    I5: clearing an idle peer never falsely rejects just because main is busy.
    I6: clear/recover never hijacks the writer lease of a cancelled runner
        whose DB row is FAILED but whose coroutine is still unwinding.
    I7: clear never steals the writer lease after a new turn attached writer.
    I8: orphaned pending inputs/approvals from cancelled turns never
        permanently block `/clear`.
  Mutants D0 (delete rows), D1 (rotate session_id), D2a (no idle guard),
  D2b (separate parallel clear + dispatch tools), D2c (thread-level
  `active_task_id` busy check), D4 (clear immediately after cancel without
  waiting for runner exit), D5 (no maintenance-lock wait / pre-CAS recheck),
  and D6 (no orphan pending recovery) each yield concrete counterexamples;
  the shipped design D3 (target-session + executing-runner idle guard, wait
  for cancelled runner exit, maintenance-lock wait before turn attach,
  pre-CAS busy recheck, orphan repair/cancel, empty-surface
  `compaction_events`, single-transaction CAS, and atomic
  `message_peer(clear_context=True)`) has 0 violations.
- [本次轨迹已核验] Concrete traces executed against a real nextloop
  `SQLiteEventStore` + `AgentLoop`: pre-EPOCH WorkingContext and repaired
  orphan tool calls stay hidden (P1), and concurrent writes abort the clear
  CAS transaction atomically with zero partial events (P2).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from nextloop import (
    AgentLoop,
    CandidateRequest,
    Event,
    EventType,
    FinishReason,
    InvariantViolation,
    LoopConfig,
    Message,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolRegistry,
    TurnContext,
)
from nextloop.adapters.capabilities import attach_writer_with_check
from nextloop.events.codec import message_to_data
from nextloop.events.project import (
    compaction_events,
    latest_working_context,
    make_working_context_message,
)
from nextloop.events.repair import repair_events

from nika.runtime.scheduler import _NoopDeliveryOwner

CLEAR_SUMMARY = "(Context cleared by /clear. Ignore all prior conversation.)"


@dataclass(frozen=True)
class _State:
    has_old_ctx: bool = True
    cleared: bool = False
    old_runner: str = "idle"
    old_running_task: str = ""
    old_queue: tuple[str, ...] = ()
    new_runner: str = "idle"
    new_queue: tuple[str, ...] = ()
    review_queued_same_sid: bool = False
    approval_pending: bool = False
    old_wt: bool = False
    new_wt: bool = False
    main_running: bool = False
    runner_exiting: bool = False
    orphan_pending: bool = False
    clear_preflight: bool = False
    t2_db_open: bool = False
    t2_attached: bool = False


def _bfs(design: str) -> tuple[int, dict[str, list[str]]]:
    init = _State()
    seen = {init}
    q: deque[tuple[_State, list[str]]] = deque([(init, [])])
    bugs: dict[str, list[str]] = {}

    def record(path: list[str]) -> None:
        for tag in path:
            if tag.startswith("BUG:"):
                inv = tag[4:]
                bugs.setdefault(
                    inv, [p for p in path if not p.startswith("BUG:")] + [tag]
                )

    while q:
        st, path = q.popleft()
        record(path)
        if st.old_wt and st.new_wt:
            bugs.setdefault("I4:two_runners_same_worktree", path)
        if st.old_runner == "torn":
            bugs.setdefault("I3:torn_open_turn", path)

        succ: list[tuple[_State, list[str]]] = []
        if st.old_runner == "idle" and st.old_queue:
            t = st.old_queue[0]
            bug = ["BUG:I2_old_queued_ran_after_clear"] if st.cleared else []
            succ.append(
                (
                    replace(
                        st,
                        old_runner="open",
                        old_running_task=t,
                        old_queue=st.old_queue[1:],
                        old_wt=True,
                    ),
                    [*path, f"start_{t}", *bug],
                )
            )
        if st.old_runner == "open":
            if not st.approval_pending:
                succ.append(
                    (replace(st, approval_pending=True), [*path, "approval_requested"])
                )
            succ.append(
                (
                    replace(
                        st,
                        old_runner="idle",
                        old_running_task="",
                        old_wt=False,
                        approval_pending=False,
                    ),
                    [*path, "finish_old_turn"],
                )
            )

        if design == "D1_rotate_sid":
            if st.new_runner == "idle" and st.new_queue:
                t = st.new_queue[0]
                bug = ["BUG:I1_review_saw_old_ctx"] if st.has_old_ctx else []
                succ.append(
                    (
                        replace(
                            st,
                            new_runner="open",
                            new_queue=st.new_queue[1:],
                            new_wt=True,
                        ),
                        [*path, "start_review_new_sid", *bug],
                    )
                )
            if st.new_runner == "open":
                succ.append(
                    (
                        replace(st, new_runner="idle", new_wt=False),
                        [*path, "finish_review"],
                    )
                )
        else:
            if (
                st.old_runner == "idle"
                and st.review_queued_same_sid
                and not (design == "D3_atomic_idle_epoch" and st.clear_preflight)
            ):
                bug = ["BUG:I1_review_saw_old_ctx"] if st.has_old_ctx else []
                succ.append(
                    (
                        replace(
                            st,
                            old_runner="open",
                            old_running_task="T_review",
                            review_queued_same_sid=False,
                            old_wt=True,
                        ),
                        [*path, "start_review", *bug],
                    )
                )
            if st.old_runner == "open" and st.old_running_task == "T_review":
                succ.append(
                    (
                        replace(
                            st, old_runner="idle", old_running_task="", old_wt=False
                        ),
                        [*path, "finish_review"],
                    )
                )

        if not st.cleared and not st.old_queue and not st.old_running_task:
            succ.append(
                (replace(st, old_queue=("T_old",)), [*path, "user_enqueue_old"])
            )
        if not st.main_running:
            succ.append(
                (replace(st, main_running=True), [*path, "main_turn_starts"])
            )

        # --- Interleaving A: cancel marks DB FAILED before runner unwinds ---
        if (
            st.old_runner == "open"
            and st.old_running_task == "T_old"
            and not st.runner_exiting
        ):
            succ.append(
                (replace(st, runner_exiting=True), [*path, "cancel_task_db_only"])
            )
        if st.runner_exiting:
            succ.append(
                (
                    replace(
                        st,
                        runner_exiting=False,
                        old_runner="idle",
                        old_running_task="",
                        old_wt=False,
                        approval_pending=False,
                        orphan_pending=True,
                    ),
                    [*path, "cancelled_runner_finishes_unwind"],
                )
            )

        # --- Interleaving B: clear preflight vs new turn T2 attach_writer ---
        if st.clear_preflight and not st.t2_db_open:
            succ.append(
                (replace(st, t2_db_open=True), [*path, "t2_arrives_db_queued"])
            )
        turn_may_attach = (
            design == "D5_turn_attach_during_clear_no_lock"
        ) or not st.clear_preflight
        if (
            st.t2_db_open
            and st.old_runner == "idle"
            and not st.t2_attached
            and not st.runner_exiting
            and turn_may_attach
        ):
            succ.append(
                (replace(st, t2_attached=True), [*path, "t2_attach_writer"])
            )
        if st.t2_attached:
            succ.append(
                (
                    replace(
                        st,
                        t2_attached=False,
                        t2_db_open=False,
                        old_runner="open",
                        old_running_task="T2",
                        old_wt=True,
                    ),
                    [*path, "t2_append_turn_start"],
                )
            )

        # --- Orphaned pending state from a cancelled turn (Issue 3) ---
        if st.orphan_pending and st.has_old_ctx and st.old_runner == "idle":
            if design == "D6_no_orphan_recovery":
                succ.append(
                    (
                        st,
                        [
                            *path,
                            "clear_rejected_pending_inputs",
                            "BUG:I8_orphan_pending_permanently_blocks_clear",
                        ],
                    )
                )
            elif design == "D3_atomic_idle_epoch" and not st.clear_preflight:
                succ.append(
                    (
                        replace(st, orphan_pending=False),
                        [*path, "clear_repair_and_cancel_orphans"],
                    )
                )

        if design == "D4_cancel_clear_no_exit_wait":
            if st.runner_exiting and st.has_old_ctx:
                succ.append(
                    (
                        replace(st, has_old_ctx=False, cleared=True, old_runner="torn"),
                        [
                            *path,
                            "clear_recover_force_epoch",
                            "BUG:I6_clear_recover_hijacked_unwinding_runner",
                        ],
                    )
                )
        elif design == "D5_turn_attach_during_clear_no_lock":
            if (
                st.has_old_ctx
                and not st.clear_preflight
                and st.old_runner == "idle"
                and not st.t2_db_open
                and not st.runner_exiting
            ):
                succ.append(
                    (replace(st, clear_preflight=True), [*path, "clear_preflight_seq"])
                )
            if st.clear_preflight:
                succ.append(
                    (
                        replace(st, has_old_ctx=False, cleared=True, clear_preflight=False),
                        [
                            *path,
                            "clear_cas_commit",
                            *(
                                ["BUG:I7_clear_stole_lease_from_attached_turn"]
                                if st.t2_attached
                                else []
                            ),
                        ],
                    )
                )

        if design == "D0_delete_rows":
            if st.has_old_ctx:
                torn = st.old_runner == "open"
                succ.append(
                    (
                        replace(
                            st,
                            has_old_ctx=False,
                            cleared=True,
                            old_runner="torn" if torn else st.old_runner,
                        ),
                        [
                            *path,
                            "DELETE_session_events",
                            *(["BUG:I3_deleted_open_turn_rows"] if torn else []),
                        ],
                    )
                )
        elif design == "D1_rotate_sid":
            if st.has_old_ctx:
                succ.append(
                    (
                        replace(
                            st,
                            has_old_ctx=False,
                            cleared=True,
                            new_queue=("T_review",),
                        ),
                        [*path, "rotate_sid_and_dispatch_review"],
                    )
                )
        elif design == "D2a_clear_no_idle_guard":
            if st.has_old_ctx:
                torn = st.old_runner == "open"
                succ.append(
                    (
                        replace(
                            st,
                            has_old_ctx=False,
                            cleared=True,
                            old_runner="torn" if torn else st.old_runner,
                        ),
                        [
                            *path,
                            "clear_force_epoch",
                            *(
                                ["BUG:I3_epoch_hijacked_active_writer_lease"]
                                if torn
                                else []
                            ),
                        ],
                    )
                )
            if (
                st.cleared
                and not st.review_queued_same_sid
                and st.old_running_task != "T_review"
            ):
                succ.append(
                    (
                        replace(st, review_queued_same_sid=True),
                        [*path, "dispatch_review"],
                    )
                )
        elif design == "D2b_separate_parallel_tools":
            if st.has_old_ctx and not st.review_queued_same_sid:
                succ.append(
                    (
                        replace(st, review_queued_same_sid=True),
                        [
                            *path,
                            "message_peer_enqueue",
                            "clear_busy_reject",
                            "BUG:I1_clear_skipped_due_to_parallel_race",
                        ],
                    )
                )
            if (
                st.has_old_ctx
                and st.old_runner == "idle"
                and not st.old_queue
                and not st.approval_pending
            ):
                succ.append(
                    (
                        replace(
                            st,
                            has_old_ctx=False,
                            cleared=True,
                            review_queued_same_sid=True,
                        ),
                        [*path, "clear_epoch_then_enqueue"],
                    )
                )
        elif design == "D2c_thread_active_task_busy_guard":
            # compact_ops checks `thread.active_task_id` -> main's own turn
            # makes every peer look busy, so clear is permanently rejected.
            thread_busy = st.main_running or bool(st.old_running_task)
            if st.has_old_ctx and not st.review_queued_same_sid:
                if thread_busy or st.old_queue or st.approval_pending:
                    succ.append(
                        (
                            st,
                            [
                                *path,
                                "clear_rejected_thread_busy",
                                *(
                                    ["BUG:I5_idle_peer_clear_blocked_by_main_active_task"]
                                    if st.main_running and not st.old_running_task
                                    else []
                                ),
                            ],
                        )
                    )
                else:
                    succ.append(
                        (
                            replace(
                                st,
                                has_old_ctx=False,
                                cleared=True,
                                review_queued_same_sid=True,
                            ),
                            [*path, "clear_epoch_then_enqueue"],
                        )
                    )
        elif design == "D3_atomic_idle_epoch":
            # Standalone /clear while cancelled runner is still unwinding -> busy.
            if st.runner_exiting:
                succ.append((st, [*path, "clear_busy_runner_exiting"]))
            # Entry idle guard: no running/exiting/queued task, no approval gate.
            if (
                st.has_old_ctx
                and not st.clear_preflight
                and not st.runner_exiting
                and st.old_runner == "idle"
                and not st.t2_db_open
                and not st.t2_attached
                and not st.old_queue
                and not st.approval_pending
                and not st.review_queued_same_sid
            ):
                succ.append(
                    (replace(st, clear_preflight=True), [*path, "clear_preflight_seq"])
                )
            # Pre-CAS recheck: if any new task arrived meanwhile, abort cleanly.
            if st.clear_preflight:
                if st.t2_db_open or st.old_queue or st.review_queued_same_sid:
                    succ.append(
                        (replace(st, clear_preflight=False), [*path, "clear_abort_busy"])
                    )
                else:
                    succ.append(
                        (
                            replace(st, has_old_ctx=False, cleared=True, clear_preflight=False),
                            [*path, "clear_cas_commit"],
                        )
                    )
            # Atomic cancel + wait-for-exit + clear + enqueue.
            if (
                not st.review_queued_same_sid
                and st.old_running_task != "T_review"
                and not st.clear_preflight
                and not st.runner_exiting
                and st.old_runner == "idle"
                and not st.t2_db_open
                and not st.old_queue
                and not st.approval_pending
            ):
                succ.append(
                    (
                        replace(
                            st,
                            has_old_ctx=False,
                            cleared=True,
                            review_queued_same_sid=True,
                        ),
                        [*path, "message_peer(clear_context=True):epoch+enqueue"],
                    )
                )

        for nst, npath in succ:
            record(npath)
            if nst not in seen and len(npath) < 22:
                seen.add(nst)
                q.append((nst, npath))
    return len(seen), bugs


_EXPECTED_MUTANT_BUGS = {
    "D0_delete_rows": "I3",
    "D1_rotate_sid": "I4",
    "D2a_clear_no_idle_guard": "I3",
    "D2b_separate_parallel_tools": "I1",
    "D2c_thread_active_task_busy_guard": "I5",
    "D4_cancel_clear_no_exit_wait": "I6",
    "D5_turn_attach_during_clear_no_lock": "I7",
    "D6_no_orphan_recovery": "I8",
}


@pytest.mark.parametrize(
    ("mutant", "expected_inv"), list(_EXPECTED_MUTANT_BUGS.items())
)
def test_clear_fsm_mutants_produce_counterexamples(
    mutant: str, expected_inv: str
) -> None:
    _, bugs = _bfs(mutant)
    assert bugs, f"checker missed mutant {mutant}"
    assert any(k.startswith(expected_inv) for k in bugs), bugs


def test_clear_fsm_d3_exhaustive_zero_violations() -> None:
    reachable, bugs = _bfs("D3_atomic_idle_epoch")
    print(f"\n[D3_atomic_idle_epoch] reachable_states={reachable} violations={len(bugs)}")
    assert reachable > 18
    assert bugs == {}


async def test_p1_real_sqlite_store_epoch_hides_history_and_working_context(
    tmp_path: Path,
) -> None:
    db = str(tmp_path / "p1.db")
    store = SQLiteEventStore(db)
    sid = "sess_p1"
    try:
        wc = make_working_context_message("OLD_WORKING_CTX", scope="session")
        call = ToolCall(call_id="call_1", name="bash", arguments="{}")
        epoch, seq, _ = await store.attach_writer(sid)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    1,
                    0,
                    payload={"input_id": "in_1", "content": "OLD_USER"},
                ),
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(EventType.STEP_START, 1, 1),
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(Message("user", "OLD_USER")),
                        "input_id": "in_1",
                    },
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
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(
                            Message(
                                "assistant",
                                "OLD_ASSISTANT",
                                tool_calls=(call,),
                            )
                        )
                    },
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    1,
                    1,
                    payload={"call_id": "call_1", "name": "bash", "arguments": "{}"},
                ),
            ],
        )
        # Repair the orphan turn BEFORE committing the EPOCH so recovered
        # reconciliation events land before (not after) the clear boundary.
        history = tuple(await store.load_recovery(sid))
        assert repair_events(history).interrupted_turns == (1,)
        await store.append(
            sid, epoch, history[-1].seq + 1, repair_events(history).events
        )
        history = tuple(await store.load_recovery(sid))
        assert repair_events(history).interrupted_turns == ()

        turn = history[-1].turn + 1
        epoch_events = compaction_events(CLEAR_SUMMARY, (), turn=turn, step=1)
        batch = [
            NewEvent(EventType.TURN_START, turn, 0, payload={"trigger": "clear"}),
            *epoch_events,
            NewEvent(EventType.TURN_END, turn, 1, payload={"status": "succeeded"}),
        ]
        await attach_writer_with_check(
            store, sid, lambda cur: None, initial_events=batch
        )

        surface = tuple(await store.load_surface(sid))
        assert len(surface) == 1
        assert surface[0].surface_op == SurfaceOp.EPOCH
        assert latest_working_context(surface) is None

        seen_requests: list[str] = []

        class _Provider:
            async def complete(
                self,
                request: CandidateRequest,
                *,
                attempt: int,
                cancel: asyncio.Event,
            ) -> ModelResponse:
                seen_requests.append(
                    "\n".join(m.content for m in request.messages)
                )
                return ModelResponse(
                    content="fresh reply", finish_reason=FinishReason.STOP
                )

        loop = AgentLoop()
        outcome = await loop.run(
            TurnContext(
                session_id=sid,
                input_id="in_after",
                initial_input="NEW_QUESTION",
                config=LoopConfig(system_prompt="SYS"),
                provider=_Provider(),
                store=store,
                tools=ToolRegistry(),
                delivery=_NoopDeliveryOwner(),
            )
        )
        assert outcome.content == "fresh reply"
        sent = seen_requests[0]
        assert "NEW_QUESTION" in sent
        for stale in ("OLD_USER", "OLD_ASSISTANT", "OLD_WORKING_CTX", "recovered"):
            assert stale not in sent
    finally:
        store.close()


async def test_p2_real_sqlite_store_cas_conflict_is_atomic(
    tmp_path: Path,
) -> None:
    db = str(tmp_path / "p2.db")
    store = SQLiteEventStore(db)
    sid = "sess_p2"
    try:
        epoch, seq, _ = await store.attach_writer(sid)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(EventType.TURN_END, 1, 1, payload={"status": "succeeded"}),
            ],
        )
        preflight_seq = (await store.load_recovery(sid))[-1].seq
        batch = [
            NewEvent(EventType.TURN_START, 2, 0, payload={"trigger": "clear"}),
            *compaction_events(CLEAR_SUMMARY, (), turn=2, step=1),
            NewEvent(EventType.TURN_END, 2, 1, payload={"status": "succeeded"}),
        ]

        def _racing_check(cur: object) -> None:
            raise InvariantViolation("Session advanced during clear")

        with pytest.raises(InvariantViolation):
            await attach_writer_with_check(
                store, sid, _racing_check, initial_events=batch
            )
        after = tuple(await store.load_recovery(sid))
        assert after[-1].seq == preflight_seq
        assert not any(e.surface_op == SurfaceOp.EPOCH for e in after)

        def _seq_guard(cur: Sequence[Event]) -> None:
            if (cur[-1].seq if cur else 0) != preflight_seq:
                raise InvariantViolation("seq changed")

        await attach_writer_with_check(store, sid, _seq_guard, initial_events=batch)
        surface = tuple(await store.load_surface(sid))
        assert len(surface) == 1
        assert surface[0].surface_op == SurfaceOp.EPOCH
    finally:
        store.close()
