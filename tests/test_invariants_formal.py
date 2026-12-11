"""Formal invariant proofs (exhaustive state-space checks) & counterexample suite.

Part 1: Exhaustive BFS finite-state model checking of Nika's core state machines
(Task/Thread exclusivity, Consult read-only closure, LiveCard single-owner).
Part 2: Concrete verification of every counterexample discovered in HEAD
(now fixed and permanently guarded).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    Completed,
    EventType,
    FinishReason,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.auth import SESSION_COOKIE_NAME, SingleUserAuth
from nika.config import WikiRepoConfig
from nika.contracts import (
    ApprovalScope,
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.db import ChildTaskSpec, NikaLedger, TaskRecord
from nika.delivery import SchedulerDeps
from nika.dreaming import DreamingEngine, DreamingProposal
from nika.events import OutputEventBus
from nika.feishu import RecordedFeishuTransport
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.packs import load_specialist_packs
from nika.run_queue import RunQueue
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler
from nika.schedules import ScheduleRunner
from nika.tools import NikaToolRuntime
from nika.wiki_registry import WikiRegistry, register_wiki_registry_tools

# ===========================================================================
# PART 1: FORMAL EXHAUSTIVE FINITE-STATE MODEL CHECKING
# ===========================================================================


@dataclass(frozen=True)
class _TaskModelState:
    """Abstract finite-state model of a single thread + 2 tasks (parent/child)."""

    parent_status: str  # none|queued|running|need_decision|done|failed
    child_status: str  # none|queued|running|done|failed
    active_task: str  # none|parent|child
    focus: str  # main|coder


def _cancel_transition(st: _TaskModelState) -> list[_TaskModelState]:
    p_open = st.parent_status in ("queued", "running", "need_decision")
    c_open = st.child_status in ("queued", "running")
    if not (p_open or c_open):
        return []
    p_st = "failed" if p_open else st.parent_status
    c_st = "failed" if c_open else st.child_status
    new_active = (
        "none" if st.active_task in ("parent", "child") else st.active_task
    )
    return [_TaskModelState(p_st, c_st, new_active, "main")]


def _settle_transitions(st: _TaskModelState) -> list[_TaskModelState]:
    nxt: list[_TaskModelState] = []
    if st.parent_status == "running":
        p_act = "none" if st.active_task == "parent" else st.active_task
        nxt.append(_TaskModelState("done", st.child_status, p_act, st.focus))
        nxt.append(
            _TaskModelState(
                "need_decision", st.child_status, st.active_task, st.focus
            )
        )
    if st.child_status == "running":
        c_act = "none" if st.active_task == "child" else st.active_task
        nxt.append(_TaskModelState(st.parent_status, "done", c_act, "main"))
    return nxt


def _model_transitions(st: _TaskModelState) -> list[_TaskModelState]:
    """All legal guarded transitions matching fixed db.py + scheduler.py."""
    nxt: list[_TaskModelState] = []
    if st.parent_status in ("none", "done", "failed"):
        nxt.append(_TaskModelState("queued", st.child_status, "parent", "main"))
    if st.parent_status == "queued":
        nxt.append(
            _TaskModelState(
                "running", st.child_status, st.active_task, st.focus
            )
        )
    if st.child_status == "queued":
        nxt.append(
            _TaskModelState(
                st.parent_status, "running", st.active_task, st.focus
            )
        )
    if st.parent_status == "running" and st.child_status in (
        "none",
        "done",
        "failed",
    ):
        nxt.append(
            _TaskModelState("running", "queued", st.active_task, "coder")
        )
    nxt.extend(_settle_transitions(st))
    nxt.extend(_cancel_transition(st))
    return nxt


def test_formal_bfs_task_thread_exclusivity_invariant() -> None:
    """Prove over all reachable states that active_task is never terminal."""
    init = _TaskModelState("none", "none", "none", "main")
    visited: set[_TaskModelState] = {init}
    queue: deque[_TaskModelState] = deque([init])
    while queue:
        st = queue.popleft()
        # Invariant 1: active_task never points to DONE or FAILED or NONE
        if st.active_task == "parent":
            assert st.parent_status not in ("none", "done", "failed"), st
        if st.active_task == "child":
            assert st.child_status not in ("none", "done", "failed"), st
        # Invariant 2: dreaming eligibility (active_task == none and no open
        # tasks) is never true while any task is queued/running/need_decision.
        no_open = st.parent_status not in (
            "queued",
            "running",
            "need_decision",
        ) and st.child_status not in ("queued", "running")
        if no_open:
            assert st.active_task == "none", st
        for nxt in _model_transitions(st):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) >= 15


async def test_formal_consult_read_only_closure_exhaustive() -> None:
    """Exhaustively verify every (ToolEffect x mode x presentation) under TaskKind.CONSULT."""
    rt = NikaToolRuntime()
    executed: list[str] = []

    async def _handler(args: Mapping[str, Any], _ctx: Any) -> Completed:
        executed.append(str(args.get("tag", "run")))
        return Completed("ok")

    specs = (
        ToolSpec(
            name="ro_tool",
            description="Read only",
            parameters={
                "type": "object",
                "properties": {"tag": {"type": "string"}},
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        ToolSpec(
            name="mut_tool",
            description="Mutating",
            parameters={
                "type": "object",
                "properties": {"tag": {"type": "string"}},
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        ToolSpec(
            name="idem_tool",
            description="Idempotent write",
            parameters={
                "type": "object",
                "properties": {"tag": {"type": "string"}},
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.IDEMPOTENT,
        ),
    )
    for sp in specs:
        rt.register(sp, _handler, roles=["coder"])

    ident = SessionIdentity(
        "s_consult", "t_c", SpecialistId.CODER, TaskKind.CONSULT, 1
    )
    allowed = frozenset(sp.name for sp in specs)
    scoped = rt.scope(ident, allowed)
    outer = rt.wrap_outermost(scoped, ident)

    for mode in ("off", "auto", "on"):
        presented = rt.present_for_session(outer, ident, mode)
        for sp in specs:
            out = await presented.execute(
                ToolCall(f"c_{mode}_{sp.name}", sp.name, '{"tag": "x"}'),
                {"tag": "x"},
                session_id=ident.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            assert isinstance(out, Completed)
            if sp.effect == ToolEffect.READ_ONLY:
                assert not out.is_error
            else:
                assert out.is_error
    assert len(executed) == 3  # Only ro_tool across the 3 disclosure modes


# ===========================================================================
# PART 2: VERIFIED COUNTEREXAMPLES FOUND IN HEAD (FIXED & GUARDED)
# ===========================================================================


async def test_ce_1_1_cancel_task_if_open_clears_child_active_task_id(
    tmp_path: Path,
) -> None:
    """Counterexample 1.1: cancel_task_if_open(parent) must clear active_task_id when child holds it."""
    ledger = NikaLedger(tmp_path / "ce11.db")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                IngressSource.WEB,
                "web:ce11",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=dec.task.task_id,
                origin_event_id="ev1",
                origin_call_id="c1",
                thread_key="web:ce11",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="child",
            )
        )
        th_before = await ledger.get_thread("web:ce11")
        assert (
            th_before is not None and th_before.active_task_id == child.task_id
        )
        assert await ledger.cancel_task_if_open(dec.task.task_id) is True
        th_after = await ledger.get_thread("web:ce11")
        assert th_after is not None and th_after.active_task_id is None
        assert await ledger.get_active_task("web:ce11") is None
    finally:
        await ledger.close()


async def test_ce_1_2_stopped_task_cannot_resurrect_via_mark_running(
    tmp_path: Path,
) -> None:
    """Counterexample 1.2: a task stopped before _run_turn starts cannot transition to RUNNING."""
    ledger = NikaLedger(tmp_path / "ce12.db")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                IngressSource.WEB,
                "web:ce12",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.cancel_open_card_tasks("web:ce12")
        assert await ledger.mark_task_running(dec.task.task_id) is False
        row = await ledger.get_task(dec.task.task_id)
        assert row is not None and row.status == TaskStatus.FAILED
    finally:
        await ledger.close()


async def test_ce_2_1_recovery_resumes_queued_handoff_child(
    tmp_path: Path,
) -> None:
    """Counterexample 2.1: queued handoff child whose parent settled DONE+HANDOFF is NOT an orphan."""
    specs_dir = tmp_path / "specialists"
    specs_dir.mkdir()
    (specs_dir / "SYSTEM.md").write_text("sys\n")
    for name in ("main", "coder"):
        (specs_dir / name).mkdir()
        (specs_dir / name / "pack.toml").write_text(
            f'schema = "nika.specialist/v1"\nname = "{name}"\n'
            'min_nextloop = "1.1.0rc1"\nevent_schema = "1.1"\ntools = []\n'
        )
        (specs_dir / name / "AGENTS.md").write_text(f"{name}\n")

    class _DoneProvider:
        async def complete(self, *_a: Any, **_kw: Any) -> ModelResponse:
            return ModelResponse(
                content="handoff done", finish_reason=FinishReason.STOP
            )

    ledger = NikaLedger(tmp_path / "ce21.db")
    store = SQLiteEventStore(str(tmp_path / "ce21.db"))
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_DoneProvider(),
            runtime=NikaToolRuntime(),
            packs=load_specialist_packs(
                specs_dir, available_tools=ORCHESTRATION_TOOLS
            ),
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_ho",
                IngressSource.WEB,
                "web:ce21",
                "start",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.record_report(
            dec.task.task_id,
            ReportStatus.HANDOFF,
            "pass to coder",
            handoff_target="coder",
        )
        await ledger.settle_delivered(dec.task.task_id, "fm_1", "pass to coder")
        ho_child = await ledger.get_handoff_child(dec.task.task_id)
        assert ho_child is not None and ho_child.status == TaskStatus.QUEUED
        summary = await sched.recover()
        await sched.drain()
        assert summary.resumed_queued == 1
        assert summary.failed_interrupted == 0
        after = await ledger.get_task(ho_child.task_id)
        assert after is not None and after.status == TaskStatus.DONE
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_ce_2_3_control_steer_rejects_need_decision_task(
    tmp_path: Path,
) -> None:
    """Counterexample 2.3: _control_steer must reject NEED_DECISION / BLOCKED tasks."""
    ledger = NikaLedger(tmp_path / "ce23.db")
    store = SQLiteEventStore(str(tmp_path / "ce23.db"))
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=object(),  # type: ignore[arg-type]
            runtime=NikaToolRuntime(),
            packs={},
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                IngressSource.WEB,
                "web:ce23",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.set_task_status(dec.task.task_id, TaskStatus.NEED_DECISION)
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.STEER,
                thread_key="web:ce23",
                source="web",
                text="hello",
            )
        )
        assert res["ok"] is False
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_ce_2_4_wait_settled_multi_waiter_cancel_does_not_orphan(
    tmp_path: Path,
) -> None:
    """Counterexample 2.4: cancelling waiter 1 must not orphan waiter 2 on the same task_id."""
    ledger = NikaLedger(tmp_path / "ce24.db")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                IngressSource.WEB,
                "web:ce24",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        rq = RunQueue(
            ledger,
            object(),  # type: ignore[arg-type]
            lambda _t, _i: asyncio.sleep(0),
        )
        w1 = asyncio.create_task(rq.wait_settled(tid))
        w2 = asyncio.create_task(rq.wait_settled(tid))
        await asyncio.sleep(0.02)
        w1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1
        await ledger.set_task_status(tid, TaskStatus.DONE)
        rq.notify_settled(tid)
        settled = await asyncio.wait_for(w2, timeout=1.0)
        assert settled is not None and settled.status == TaskStatus.DONE
    finally:
        await ledger.close()


async def test_ce_3_1_managed_runtime_starts_under_auto_disclosure() -> None:
    """Counterexample 3.1: Compact/Disclosure runtimes proxy start/close."""
    events: list[str] = []

    class _FakeManaged:
        def __init__(self) -> None:
            self._started = False

        async def start(self) -> None:
            self._started = True
            events.append("start")

        async def close(self) -> None:
            events.append("close")

        def catalog(self) -> tuple[ToolSpec, ...]:
            if not self._started:
                return ()
            return (
                ToolSpec(
                    name="mcp_ping",
                    description="Ping MCP",
                    parameters={"type": "object", "properties": {}},
                    mode=ToolExecutionMode.PARALLEL,
                    effect=ToolEffect.READ_ONLY,
                ),
            )

        def validate(
            self, calls: Any
        ) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
            return (), ()

        async def execute(self, *_a: Any, **_kw: Any) -> Completed:
            return Completed("pong")

    rt = NikaToolRuntime()
    ident = SessionIdentity(
        "s_mcp", "t_mcp", SpecialistId.MAIN, TaskKind.INGRESS, 0
    )
    for mode in ("auto", "on"):
        events.clear()
        scoped = rt.scope(ident, frozenset())
        outer = rt.wrap_outermost(
            scoped, ident, managed_runtimes=(_FakeManaged(),)
        )
        presented = rt.present_for_session(outer, ident, mode)
        start_fn = getattr(presented, "start", None)
        close_fn = getattr(presented, "close", None)
        assert callable(start_fn) and callable(close_fn)
        await start_fn()
        assert "mcp_ping" in {s.name for s in presented.catalog()}
        await close_fn()
        assert events == ["start", "close"]
        rt.release_session_state(ident.session_id)


async def test_ce_4_2_wiki_curate_approval_not_burned_on_validation_error(
    tmp_path: Path,
) -> None:
    """Counterexample 4.2: failed validate_cmd must NOT consume single-use WIKI_CURATE grant."""
    repo = tmp_path / "w"
    repo.mkdir()
    reg = WikiRegistry(
        {
            "w": WikiRepoConfig(
                name="w",
                root_path=repo,
                default_write_dir="drafts",
                validate_cmd=("false",),
            )
        }
    )
    rt = NikaToolRuntime()
    register_wiki_registry_tools(rt, reg)
    rt.grant_approval("direct", ApprovalScope.WIKI_CURATE, uses=1)
    res = await rt.invoke_direct(
        "wiki_propose_or_write",
        {"repo": "w", "path": "curated/doc.md", "content": "# doc"},
    )
    assert res.is_error is True
    assert rt.has_approval("direct", ApprovalScope.WIKI_CURATE) is True


async def test_ce_5_1_client_api_rejects_oversized_json_body(
    tmp_path: Path,
) -> None:
    """Counterexample 5.1: /api/threads/*/messages enforces 413 payload limit."""
    del tmp_path
    auth = SingleUserAuth.from_plaintext("pw")
    tok = auth.login("127.0.0.1", "pw").token
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=object(),  # type: ignore[arg-type]
            scheduler=object(),  # type: ignore[arg-type]
            auth=auth,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: tok},
    ) as client:
        oversized = b'{"text":"' + (b"x" * (1_048_576 + 32)) + b'"}'
        resp = await client.post(
            "/api/threads/web:big/messages",
            content=oversized,
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 413


async def test_ce_5_3_sse_overflow_triggers_sqlite_catchup(
    tmp_path: Path,
) -> None:
    """Counterexample 5.3: >256 burst events trigger overflow detection & lossless SQLite replay."""
    ledger = NikaLedger(tmp_path / "ce53.db")
    bus = OutputEventBus(ledger)
    try:
        async with bus.subscribe("web:burst") as q:
            for i in range(270):
                await bus.emit(
                    thread_key="web:burst",
                    task_id="t1",
                    session_id="s1",
                    specialist="main",
                    kind="text_delta",
                    payload={"i": i},
                )
            assert bus.consume_overflow(q) is True
            replayed = await bus.replay("web:burst", after_seq=0, limit=500)
            assert len(replayed) == 270
            assert [e.seq for e in replayed] == list(range(1, 271))
    finally:
        await ledger.close()


async def test_ce_6_1_schedule_due_comparison_handles_microseconds(
    tmp_path: Path,
) -> None:
    """Counterexample 6.1: '.' < 'Z' ASCII bug must neither delay cron nor fire once early."""
    ledger = NikaLedger(tmp_path / "ce61.db")
    try:
        # 1. Cron at exact second 12:00:00Z MUST be due at 12:00:00.500000Z
        s_cron = await ledger.create_schedule(
            kind="cron",
            expr="0 12 * * *",
            prompt="noon",
            next_run_at="2026-12-03T12:00:00Z",
        )
        # 2. Once at 12:00:00.500000Z MUST NOT fire early at 12:00:00Z
        s_once = await ledger.create_schedule(
            kind="once",
            expr="2026-12-03T12:00:00.500000Z",
            prompt="half-past",
            next_run_at="2026-12-03T12:00:00.500000Z",
        )
        due_at_exact = await ledger.list_due_schedules("2026-12-03T12:00:00Z")
        assert [s.schedule_id for s in due_at_exact] == [s_cron.schedule_id]
        due_at_half = await ledger.list_due_schedules(
            "2026-12-03T12:00:00.500000Z"
        )
        assert {s.schedule_id for s in due_at_half} == {
            s_cron.schedule_id,
            s_once.schedule_id,
        }
        fired: list[str] = []

        async def _ingest(env: IngressEnvelope) -> str:
            fired.append(env.event_id)
            return "t"

        runner = ScheduleRunner(ledger, _ingest)
        res = await runner.poll_due(
            now=datetime(2026, 12, 3, 12, 0, 0, 500000, tzinfo=UTC)
        )
        assert set(res) == {s_cron.schedule_id, s_once.schedule_id}
    finally:
        await ledger.close()


async def test_ce_6_2_dreaming_does_not_archive_reopened_active_thread(
    tmp_path: Path,
) -> None:
    """Counterexample 6.2: thread that receives new ingress mid-analyzer must NOT be archived."""
    ledger = NikaLedger(tmp_path / "ce62.db")
    store = SQLiteEventStore(str(tmp_path / "ce62.db"))
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                IngressSource.WEB,
                "web:ce62",
                "first",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    0,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "user",
                            "content": "first message",
                        }
                    },
                )
            ],
        )
        await ledger.settle_delivered(dec.task.task_id, "fm1", "done")

        async def _slow_analyzer(_bundle: str) -> DreamingProposal:
            # New ingress arrives on web:ce62 while analyzer runs.
            await ledger.accept_ingress(
                IngressEnvelope(
                    "ev2",
                    IngressSource.WEB,
                    "web:ce62",
                    "new active work",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            return DreamingProposal(facts=("remember x",))

        engine = DreamingEngine(
            ledger=ledger,
            store=store,
            memory_dir=mem_dir,
            analyzer=_slow_analyzer,
        )
        await engine.run_once()
        th = await ledger.get_thread("web:ce62")
        assert th is not None
        assert th.active_task_id is not None
        assert th.archived_at is None
        assert th.dreamed_at is None
    finally:
        store.close()
        await ledger.close()


# ===========================================================================
# PART 1B: EXHAUSTIVE BFS FINITE-STATE MODEL CHECKING OF PLAN MODE
# ===========================================================================


@dataclass(frozen=True)
class _PlanModeState:
    """Abstract finite-state model of Plan Mode, approvals, children, grants."""

    mode: str  # normal | plan
    epoch: int  # 0 | 1 | 2 (plan generation)
    task: str  # idle | running | wait_plan | wait_bash | wait_other
    child: str  # none | queued | running | wait_child
    grant_epoch: int  # -1 = none; 0|1|2 = stored grant bound to that epoch


_PLAN_EVENTS = (
    "enter_plan",
    "exit_plan_manual",
    "submit_plan",
    "request_bash",
    "approve_plan",
    "revise_plan",
    "reject_plan",
    "approve_bash",
    "consume_bash_exact",
    "finish_task",
    "dispatch_child",
    "start_child",
    "child_ask",
    "finish_child",
    "non_approval_wake",
    "fork_thread",
)
_EPOCH_EVENTS = frozenset(
    {
        "enter_plan",
        "exit_plan_manual",
        "approve_plan",
        "revise_plan",
        "reject_plan",
    }
)
_CLEAR_EVENTS = _EPOCH_EVENTS | {"submit_plan"}


def _plan_step(
    st: _PlanModeState,
    event: str,
    *,
    bump_on: frozenset[str] = _EPOCH_EVENTS,
    clear_on: frozenset[str] = _CLEAR_EVENTS,
) -> _PlanModeState | None:
    epoch = (st.epoch + 1) % 3 if event in bump_on else st.epoch
    grant = -1 if event in clear_on else st.grant_epoch
    if event == "enter_plan":
        if st.mode != "normal":
            return None
        return _PlanModeState("plan", epoch, st.task, st.child, grant)
    if event == "exit_plan_manual":
        if st.mode != "plan" or st.task == "wait_plan":
            return None
        return _PlanModeState("normal", epoch, st.task, st.child, grant)
    if event == "submit_plan":
        if st.mode != "plan" or st.task != "running":
            return None
        sub_grant = -1 if "submit_plan" in clear_on else st.grant_epoch
        return _PlanModeState(
            st.mode, st.epoch, "wait_plan", st.child, sub_grant
        )
    if event == "request_bash":
        if st.mode != "plan" or st.task != "running":
            return None
        return _PlanModeState(st.mode, st.epoch, "wait_bash", st.child, -1)
    if event == "approve_plan":
        if st.mode != "plan" or st.task != "wait_plan":
            return None
        return _PlanModeState("normal", epoch, "running", st.child, -1)
    if event == "revise_plan":
        if st.task != "wait_plan":
            return None
        return _PlanModeState("plan", epoch, "running", st.child, grant)
    if event == "reject_plan":
        if st.task not in ("wait_plan", "wait_bash"):
            return None
        return _PlanModeState("plan", epoch, "idle", "none", -1)
    if event == "approve_bash":
        if st.mode != "plan" or st.task != "wait_bash":
            return None
        return _PlanModeState(
            st.mode, st.epoch, "running", st.child, st.epoch
        )
    if event == "consume_bash_exact":
        fresh = st.grant_epoch != -1 and st.grant_epoch == st.epoch
        if st.mode != "plan" or st.task != "running" or not fresh:
            return None
        return _PlanModeState(st.mode, st.epoch, st.task, st.child, -1)
    if event == "finish_task":
        if st.task != "running":
            return None
        return _PlanModeState(st.mode, st.epoch, "idle", st.child, -1)
    if event == "dispatch_child":
        if st.mode != "plan" or st.task != "running" or st.child != "none":
            return None
        return _PlanModeState(
            st.mode, st.epoch, st.task, "queued", st.grant_epoch
        )
    if event == "start_child":
        if st.child != "queued":
            return None
        return _PlanModeState(
            st.mode, st.epoch, st.task, "running", st.grant_epoch
        )
    if event == "child_ask":
        if st.child != "running":
            return None
        return _PlanModeState(
            st.mode, st.epoch, st.task, "wait_child", st.grant_epoch
        )
    if event == "finish_child":
        if st.child not in ("running", "wait_child"):
            return None
        return _PlanModeState(
            st.mode, st.epoch, st.task, "none", st.grant_epoch
        )
    if event == "non_approval_wake":
        if st.task == "idle":
            return _PlanModeState(
                st.mode, st.epoch, "running", st.child, st.grant_epoch
            )
        if st.task in ("wait_plan", "wait_bash", "wait_other"):
            return _PlanModeState(
                st.mode, st.epoch, "running", st.child, -1
            )
        return None
    if event == "fork_thread":
        return _PlanModeState(st.mode, st.epoch, "idle", "none", -1)
    raise AssertionError(f"unknown event {event}")


def _plan_bfs(
    *,
    bump_on: frozenset[str] = _EPOCH_EVENTS,
    clear_on: frozenset[str] = _CLEAR_EVENTS,
) -> tuple[
    set[_PlanModeState],
    dict[tuple[_PlanModeState, str], _PlanModeState],
    dict[_PlanModeState, tuple[_PlanModeState | None, str]],
]:
    init = _PlanModeState("normal", 0, "idle", "none", -1)
    visited = {init}
    edges: dict[tuple[_PlanModeState, str], _PlanModeState] = {}
    parent: dict[_PlanModeState, tuple[_PlanModeState | None, str]] = {
        init: (None, "")
    }
    queue: deque[_PlanModeState] = deque([init])
    while queue:
        st = queue.popleft()
        for ev in _PLAN_EVENTS:
            nxt = _plan_step(st, ev, bump_on=bump_on, clear_on=clear_on)
            if nxt is None:
                continue
            edges[(st, ev)] = nxt
            if nxt not in visited:
                visited.add(nxt)
                parent[nxt] = (st, ev)
                queue.append(nxt)
    return visited, edges, parent


def _trace_to(
    parent: dict[_PlanModeState, tuple[_PlanModeState | None, str]],
    target: _PlanModeState,
) -> list[str]:
    path: list[str] = []
    cur: _PlanModeState | None = target
    seen: set[_PlanModeState] = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        prev, ev = parent[cur]
        if ev:
            path.append(ev)
        cur = prev
    return list(reversed(path))


def test_formal_bfs_plan_mode_invariants() -> None:
    """Exhaustively verify P1-P6 over every reachable Plan Mode state."""
    visited, edges, _ = _plan_bfs()
    assert 30 <= len(visited) <= 160, len(visited)
    for st in visited:
        # P1 & P2: atomic mode/approval coherence
        assert not (st.mode == "normal" and st.task == "wait_plan"), st
        if st.task == "wait_plan":
            assert st.mode == "plan", st
        # P3: grant confinement (grant only exists while plan + running)
        if st.grant_epoch != -1:
            assert st.mode == "plan" and st.task == "running", st
            assert st.grant_epoch == st.epoch, st
        # P4: no stale grant (grant_epoch != current epoch) ever lingers
        assert not (st.grant_epoch != -1 and st.grant_epoch != st.epoch), st
    for (src, ev), dst in edges.items():
        # P5: only explicit exit or approve_plan may leave plan mode; only
        # approve_bash may mint a fresh grant.
        if src.mode == "plan" and dst.mode == "normal":
            assert ev in ("approve_plan", "exit_plan_manual"), (src, ev, dst)
        if src.grant_epoch == -1 and dst.grant_epoch != -1:
            assert ev == "approve_bash", (src, ev, dst)
        if ev not in _EPOCH_EVENTS:
            assert dst.epoch == src.epoch, (src, ev, dst)


@pytest.mark.parametrize(
    ("no_bump", "no_clear", "boundary"),
    [
        ({"revise_plan"}, {"submit_plan", "revise_plan"}, "revise_plan"),
        (
            {"exit_plan_manual"},
            {"exit_plan_manual", "enter_plan"},
            "exit_plan_manual",
        ),
        (set(), {"exit_plan_manual", "enter_plan"}, "exit_plan_manual"),
    ],
)
def test_formal_bfs_plan_mode_mutation_detects_stale_grant(
    no_bump: set[str], no_clear: set[str], boundary: str
) -> None:
    """Meta-test: missing epoch bump (or mod-3 wrap without revoke) replays."""
    bump_on = _EPOCH_EVENTS - no_bump
    clear_on = _CLEAR_EVENTS - no_clear
    _, edges, parent = _plan_bfs(bump_on=bump_on, clear_on=clear_on)
    # Search full graph (not just shortest-path tree) for a replay after
    # crossing the boundary since the most recent approve_bash.
    counterexamples: list[list[str]] = []
    starts = [
        (dst, [*_trace_to(parent, src), "approve_bash"])
        for (src, ev), dst in edges.items()
        if ev == "approve_bash"
    ]
    q: deque[tuple[_PlanModeState, bool, list[str]]] = deque(
        (st, False, tr) for st, tr in starts
    )
    seen_pairs: set[tuple[_PlanModeState, bool]] = {
        (st, False) for st, _ in starts
    }
    while q and len(counterexamples) < 4:
        cur, crossed, trace = q.popleft()
        for ev in _PLAN_EVENTS:
            nxt = _plan_step(cur, ev, bump_on=bump_on, clear_on=clear_on)
            if nxt is None:
                continue
            if ev == "consume_bash_exact" and crossed:
                counterexamples.append([*trace, ev])
                continue
            if ev == "approve_bash":
                key = (nxt, False)
                item = (nxt, False, ["approve_bash"])
            else:
                now_crossed = crossed or ev == boundary
                key = (nxt, now_crossed)
                item = (nxt, now_crossed, [*trace, ev])
            if key not in seen_pairs:
                seen_pairs.add(key)
                q.append(item)
    assert counterexamples, f"mutant {no_bump}/{no_clear} escaped BFS"
    # Sanity: none of these replay traces is legal in the unmutated model.
    for trace in counterexamples:
        cur = _PlanModeState("normal", 0, "idle", "none", -1)
        replayed = True
        for ev in trace:
            nxt = _plan_step(cur, ev)
            if nxt is None:
                replayed = False
                break
            cur = nxt
        assert not replayed, trace


# ===========================================================================
# PART 2B: CONCRETE PLAN MODE DB / SCHEDULER ATOMICITY & WAKE SAFETY
# ===========================================================================


async def _seed_pending_plan(
    ledger: NikaLedger, thread_key: str
) -> TaskRecord:
    from nika.contracts import ExecutionMode

    await ledger.set_thread_execution_mode(
        thread_key, ExecutionMode.PLAN.value
    )
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            f"ev_{thread_key}",
            IngressSource.WEB,
            thread_key,
            "plan this feature",
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    tid = dec.task.task_id
    await ledger.record_report(
        tid,
        ReportStatus.NEED_DECISION,
        "1. read a.py\n2. edit a.py",
        approval_scope=ApprovalScope.PLAN_EXECUTE,
    )
    await ledger.set_task_status(tid, TaskStatus.NEED_DECISION)
    task = await ledger.get_task(tid)
    assert task is not None
    return task


async def test_plan_approve_atomic_under_lock(tmp_path: Path) -> None:
    from support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "atomic.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), runtime))
    try:
        tk = "web:plan_atomic"
        plan_task = await _seed_pending_plan(storage.ledger, tk)
        observed: list[tuple[str, str, str]] = []
        stop_read = asyncio.Event()

        async def _reader() -> None:
            conn = storage.ledger._read_conn or storage.ledger._conn
            while not stop_read.is_set():
                # Single WAL snapshot query: mode and task state at one instant
                row = conn.execute(
                    "SELECT th.execution_mode AS m, t.status AS s, "
                    "t.pending_approval_scope AS sc FROM threads th "
                    "JOIN tasks t ON t.thread_key = th.thread_key "
                    "WHERE th.thread_key = ? AND t.task_id = ?",
                    (tk, plan_task.task_id),
                ).fetchone()
                if row is not None:
                    observed.append((row["m"], row["s"], row["sc"]))
                await asyncio.sleep(0)

        reader = asyncio.create_task(_reader())
        try:
            res = await sched.apply_control(
                ControlAction(
                    ControlActionKind.DECIDE,
                    tk,
                    "web",
                    approval_id=plan_task.task_id,
                    decision="approve",
                )
            )
        finally:
            stop_read.set()
            await reader
        assert res["ok"] is True
        assert observed
        for mode, status, scope in observed:
            assert not (mode == "normal" and status == "need_decision")
            assert not (mode == "plan" and status == "done" and not scope)
        th = await storage.ledger.get_thread(tk)
        assert th is not None and th.execution_mode == "normal"
        await sched.drain()
    finally:
        await sched.close()
        await storage.close()


async def test_plan_double_approve_single_resume(tmp_path: Path) -> None:
    from support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "dbl.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), runtime))
    try:
        tk = "web:plan_dbl"
        plan_task = await _seed_pending_plan(storage.ledger, tk)
        results = await asyncio.gather(
            *[
                sched.apply_control(
                    ControlAction(
                        ControlActionKind.DECIDE,
                        tk,
                        "web",
                        approval_id=plan_task.task_id,
                        decision="approve",
                    )
                )
                for _ in range(8)
            ]
        )
        oks = [r for r in results if r.get("ok")]
        assert len(oks) == 1
        resumed_tid = oks[0]["task_id"]
        assert resumed_tid != plan_task.task_id
        tasks = await storage.ledger.list_tasks_for_thread(tk)
        resumes = [t for t in tasks if t.task_id != plan_task.task_id]
        assert len(resumes) == 1
        assert resumes[0].session_id == plan_task.session_id
        assert resumes[0].specialist == plan_task.specialist
        await sched.drain()
        events = await storage.store.load_surface(plan_task.session_id)
        user_msgs = [
            e for e in events if e.event_type == EventType.USER_MESSAGE
        ]
        assert len(user_msgs) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_plan_cron_and_peer_wake_never_approve(tmp_path: Path) -> None:
    from support import (
        AckModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    storage = build_ledger_store(tmp_path / "wake.db")
    runtime = NikaToolRuntime()
    sent: list[str] = []

    async def _pocket_cb(notice: Any) -> None:
        sent.append(notice.content)

    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            AckModelProvider(),
            runtime,
            pocket_callback_sender=_pocket_cb,
        )
    )
    try:
        tk = "web:plan_wake"
        plan_task = await _seed_pending_plan(storage.ledger, tk)
        runtime.set_thread_mode(tk, "plan")
        # 1) Cron wake on the awaiting thread
        cron_res = await sched.ingest(
            IngressEnvelope(
                "cron:wake1",
                IngressSource.CRON,
                tk,
                "periodic check",
                ReplyTarget(ReplyKind.CRON_NOTIFY),
                actor_id="cron",
            )
        )
        assert cron_res == plan_task.task_id
        # 2) Async peer reply wake
        child = await storage.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=plan_task.task_id,
                origin_event_id=plan_task.origin_event_id,
                origin_call_id="call_1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="inspect",
            )
        )
        await sched._deliver_async_reply(plan_task, child, "peer findings")
        await sched.drain()
        th = await storage.ledger.get_thread(tk)
        still = await storage.ledger.get_task(plan_task.task_id)
        assert th is not None and th.execution_mode == "plan"
        assert still is not None
        assert still.status == TaskStatus.NEED_DECISION
        assert still.pending_approval_scope == ApprovalScope.PLAN_EXECUTE.value
        assert not runtime.has_approval(plan_task.session_id, "*")
    finally:
        await sched.close()
        await storage.close()
