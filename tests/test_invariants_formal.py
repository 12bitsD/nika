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
from dataclasses import dataclass, replace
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
from nika.core.tools import NikaToolRuntime
from nika.daemon.dreaming import DreamingEngine, DreamingProposal
from nika.im.feishu import RecordedFeishuTransport
from nika.memory.wiki_registry import WikiRegistry, register_wiki_registry_tools
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.run_queue import RunQueue
from nika.runtime.scheduler import ORCHESTRATION_TOOLS, NikaScheduler
from nika.skills.packs import load_specialist_packs
from nika.storage.db import ChildTaskSpec, NikaLedger
from nika.watch.schedules import ScheduleRunner
from nika.web.auth import SESSION_COOKIE_NAME, SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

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
            'min_nextloop = "1.3.3"\nevent_schema = "1.1"\ntools = []\n'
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
# PART 1B: EXHAUSTIVE BFS MODEL CHECKING OF THE SKILL LIFECYCLE STATE MACHINE
# ===========================================================================


@dataclass(frozen=True)
class _SkillModelState:
    """Abstract state of one skill slot across origin, health, tools, roles."""

    has_builtin: bool
    user_present: bool = False
    user_health: str = "none"  # none | ok | corrupt
    coder_tools_ok: bool = True
    main_binding: str = "default"  # default | enabled | disabled
    coder_binding: str = "default"  # default | enabled | disabled


def _skill_origin(st: _SkillModelState) -> str:
    if st.user_present and st.user_health == "ok":
        return "user(overrides builtin)" if st.has_builtin else "user"
    if st.user_present and not st.has_builtin:
        return "user"
    return "builtin" if st.has_builtin else "absent"


def _skill_valid(st: _SkillModelState) -> bool:
    if st.user_present and (st.user_health == "ok" or not st.has_builtin):
        return st.user_health == "ok"
    return st.has_builtin


def _skill_default_roles(st: _SkillModelState) -> frozenset[str]:
    # Content origin and default role bindings are decoupled: a user override
    # of a built-in skill keeps the built-in's default role bindings.
    return frozenset({"main"}) if st.has_builtin else frozenset()


def _skill_binding(st: _SkillModelState, role: str) -> str:
    return st.main_binding if role == "main" else st.coder_binding


def _with_binding(
    st: _SkillModelState, role: str, value: str
) -> _SkillModelState:
    if role == "main":
        return replace(st, main_binding=value)
    return replace(st, coder_binding=value)


def _skill_explicit(st: _SkillModelState, value: str) -> frozenset[str]:
    return frozenset(
        role
        for role in ("main", "coder")
        if _skill_binding(st, role) == value
    )


def _skill_effective_roles(st: _SkillModelState) -> frozenset[str]:
    if _skill_origin(st) == "absent":
        return frozenset()
    return (
        _skill_default_roles(st) | _skill_explicit(st, "enabled")
    ) - _skill_explicit(st, "disabled")


def _skill_active_roles(st: _SkillModelState) -> frozenset[str]:
    if not _skill_valid(st):
        return frozenset()
    return frozenset(
        role
        for role in _skill_effective_roles(st)
        if role == "main" or st.coder_tools_ok
    )


def _skill_step(
    st: _SkillModelState, action: str, caller: str, target: str
) -> tuple[_SkillModelState, bool]:
    """Reference transition relation mirroring SkillAdmin guards and AuthZ."""
    if caller == "consult":
        return st, False
    if action == "install":
        if caller != "main":
            return st, False
        if _skill_origin(st) != "absent" and target != "override":
            return st, False
        if target == "role_coder" and not st.coder_tools_ok:
            return st, False
        nxt = replace(st, user_present=True, user_health="ok")
        if target == "role_main":
            nxt = _with_binding(nxt, "main", "enabled")
        elif target == "role_coder":
            nxt = _with_binding(nxt, "coder", "enabled")
        return nxt, True
    if action in ("corrupt", "repair"):
        if not st.user_present:
            return st, False
        health = "corrupt" if action == "corrupt" else "ok"
        return replace(st, user_health=health), True
    if action in ("enable", "disable"):
        if target not in ("main", "coder") or _skill_origin(st) == "absent":
            return st, False
        if caller != "main" and caller != target:
            return st, False
        if action == "enable":
            if not _skill_valid(st):
                return st, False
            if target == "coder" and not st.coder_tools_ok:
                return st, False
        return _with_binding(st, target, f"{action}d"), True
    if action == "remove":
        if caller != "main" or not st.user_present:
            return st, False
        nxt = replace(st, user_present=False, user_health="none")
        for role in ("main", "coder"):
            if _skill_binding(st, role) == "enabled" or not st.has_builtin:
                nxt = _with_binding(nxt, role, "default")
        return nxt, True
    if action == "toggle_tool":
        return replace(st, coder_tools_ok=not st.coder_tools_ok), True
    raise AssertionError(f"Unknown model action: {action}")


_SKILL_MODEL_ACTIONS = (
    ("install", "main", "plain"),
    ("install", "main", "override"),
    ("install", "main", "role_main"),
    ("install", "main", "role_coder"),
    ("install", "coder", "override"),
    ("install", "consult", "override"),
    ("corrupt", "external", ""),
    ("repair", "external", ""),
    ("enable", "main", "main"),
    ("enable", "main", "coder"),
    ("enable", "coder", "coder"),
    ("enable", "coder", "main"),
    ("enable", "consult", "main"),
    ("disable", "main", "main"),
    ("disable", "main", "coder"),
    ("disable", "coder", "coder"),
    ("disable", "eval", "coder"),
    ("remove", "main", ""),
    ("remove", "coder", ""),
    ("remove", "consult", ""),
    ("toggle_tool", "main", "coder"),
)


def _assert_skill_state_invariants(
    st: _SkillModelState, initial_builtin: bool
) -> None:
    # Built-ins are immutable and can never be uninstalled by user actions.
    assert st.has_builtin is initial_builtin
    if not st.user_present:
        assert st.user_health == "none"
    active = _skill_active_roles(st)
    effective = _skill_effective_roles(st)
    # Corrupt skills never activate; a broken override never hides a builtin.
    if not _skill_valid(st):
        assert active == frozenset()
    if st.user_present and st.user_health == "corrupt" and st.has_builtin:
        assert _skill_valid(st) and _skill_origin(st) == "builtin"
    # Roles lacking required tools never activate the skill.
    if not st.coder_tools_ok:
        assert "coder" not in active
    # Active roles are always a subset of effective bindings.
    assert active <= effective


def test_formal_skill_lifecycle_bfs_all_reachable_states() -> None:
    """Explore the full skill lifecycle product machine and check invariants."""
    total_states = 0
    for initial_builtin in (False, True):
        start = _SkillModelState(has_builtin=initial_builtin)
        seen = {start}
        queue: deque[_SkillModelState] = deque([start])
        while queue:
            st = queue.popleft()
            _assert_skill_state_invariants(st, initial_builtin)
            for action, caller, target in _SKILL_MODEL_ACTIONS:
                nxt, accepted = _skill_step(st, action, caller, target)
                _assert_skill_state_invariants(nxt, initial_builtin)
                if caller in ("consult", "eval"):
                    assert not accepted and nxt == st
                if caller == "coder" and accepted:
                    assert action in ("enable", "disable") and target == "coder"
                    assert nxt.user_present == st.user_present
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        total_states += len(seen)
    assert total_states >= 80


@pytest.mark.parametrize("has_builtin", [False, True])
async def test_formal_skill_lifecycle_concrete_refinement(
    tmp_path: Path, has_builtin: bool
) -> None:
    """Replay accepted model actions against SkillAdmin and NikaScheduler."""
    import json
    import random
    import shutil

    from nextloop import CandidateRequest, LoopConfig

    from nika.config import NikaConfig, RuntimePathsConfig, WorkspaceConfig
    from nika.contracts import SpecialistId, TaskStatus
    from nika.daemon.assembly import _load_serve_packs
    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.events import OutputEventBus
    from nika.runtime.scheduler import NikaScheduler
    from nika.skills.packs import SpecialistPack
    from nika.skills.skill_admin import SkillAdmin, register_skill_admin
    from nika.storage.db import NikaLedger
    from tests.support import AckModelProvider

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    repo = tmp_path / "repo"
    home.mkdir()
    ws.mkdir()
    repo_src = Path(__file__).parent.parent
    shutil.copytree(repo_src / "specialists", repo / "specialists")
    shutil.copytree(repo_src / "skills", repo / "skills")
    if has_builtin:
        (repo / "skills" / "probe_skill").mkdir()
        (repo / "skills" / "probe_skill" / "SKILL.md").write_text(
            "---\nname: probe_skill\ndescription: builtin\n"
            "requires_tools: [wiki]\n---\n\nBUILTIN_BODY\n",
            encoding="utf-8",
        )
    runtime = NikaToolRuntime()
    for tname in ("wiki", "read"):
        runtime.register(
            ToolSpec(
                name=tname,
                description=tname,
                parameters={"type": "object", "properties": {}},
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.READ_ONLY,
            ),
            lambda _a, _c: Completed("ok"),
        )
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=home,
            db_path=tmp_path / "x.db",
            memory_dir=tmp_path / "mem",
            extensions_dir=tmp_path / "ext",
            attachments_dir=tmp_path / "att",
            logs_dir=tmp_path / "logs",
        ),
        workspace=WorkspaceConfig(roots=(ws,), scratch_root=tmp_path / "scr"),
    )
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=home,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
    )
    packs = _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin, roles=("main", "coder"))
    for role in (SpecialistId.MAIN, SpecialistId.CODER):
        base = packs[role].loop_config
        packs[role] = SpecialistPack(
            specialist=role,
            tools=frozenset({"wiki", "read"}),
            skills=(),
            loop_config=LoopConfig(system_prompt=f"sys_{role}"),
        )
        del base
    admin.bind(
        packs,
        runtime=runtime,
        default_roles=(
            {"probe_skill": frozenset({"main"})} if has_builtin else {}
        ),
    )
    admin.refresh()
    caller_sid = {
        "main": "m_main",
        "coder": "m_coder",
        "eval": "m_eval",
        "consult": "m_consult",
    }
    for sid, spec, kind in (
        ("m_main", SpecialistId.MAIN, TaskKind.INGRESS),
        ("m_coder", SpecialistId.CODER, TaskKind.INGRESS),
        ("m_eval", SpecialistId.EVAL, TaskKind.INGRESS),
        ("m_consult", SpecialistId.MAIN, TaskKind.CONSULT),
    ):
        runtime.bind_session(
            SessionIdentity(
                session_id=sid, task_id=f"t_{sid}", specialist=spec, kind=kind
            )
        )

    src = ws / "probe_skill"
    src.mkdir()
    (src / "SKILL.md").write_text(
        "---\nname: probe_skill\ndescription: user\n"
        "requires_tools: [wiki]\n---\n\nUSER_BODY\n",
        encoding="utf-8",
    )

    class _ViewProvider(AckModelProvider):
        def __init__(self) -> None:
            super().__init__()
            self.sys_prompts: list[str] = []
            self.user_prompts: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            self.sys_prompts.append(request.messages[0].content or "")
            users = [
                m.content or "" for m in request.messages if m.role == "user"
            ]
            self.user_prompts.append(users[-1] if users else "")
            tools = [
                m for m in request.messages if m.role == "tool"
            ]
            if "probe_skill" in users[-1] and len(tools) < len(users):
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            f"sv_{len(tools)}",
                            "skill_view",
                            json.dumps({"name": "probe_skill"}),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    ledger = NikaLedger(tmp_path / "sched.db")
    store = SQLiteEventStore(str(tmp_path / "sched.db"))
    provider = _ViewProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(ledger),
            skill_roots=(repo / "skills", home / "skills"),
        )
    )
    st = _SkillModelState(has_builtin=has_builtin)
    rng = random.Random(2026 + int(has_builtin))
    try:
        for step in range(120):
            action, caller, target = rng.choice(_SKILL_MODEL_ACTIONS)
            nxt, accepted = _skill_step(st, action, caller, target)
            if action == "install":
                res = await runtime.invoke_direct(
                    "skill_manage",
                    {
                        "action": "install",
                        "source": str(src),
                        "allow_override": target == "override",
                        **(
                            {"role": target.removeprefix("role_")}
                            if target.startswith("role_")
                            else {}
                        ),
                    },
                    session_id=caller_sid[caller],
                )
            elif action in ("corrupt", "repair"):
                if accepted:
                    md = home / "skills" / "probe_skill" / "SKILL.md"
                    md.write_text(
                        "broken frontmatter"
                        if action == "corrupt"
                        else (src / "SKILL.md").read_text(encoding="utf-8"),
                        encoding="utf-8",
                    )
                    admin.refresh()
                res = None
            elif action in ("enable", "disable"):
                res = await runtime.invoke_direct(
                    "skill_manage",
                    {"action": action, "name": "probe_skill", "role": target},
                    session_id=caller_sid[caller],
                )
            elif action == "remove":
                res = await runtime.invoke_direct(
                    "skill_manage",
                    {"action": "remove", "name": "probe_skill"},
                    session_id=caller_sid[caller],
                )
            else:
                if nxt.coder_tools_ok:
                    runtime.grant_role("wiki", "coder")
                else:
                    runtime.revoke_role("wiki", "coder")
                admin.refresh()
                res = None
            if res is not None:
                assert res.is_error is not accepted, (step, action, res.content)
            st = nxt
            entries = [
                e
                for e in admin.snapshot()["skills"]
                if e["name"] == "probe_skill"
            ]
            if _skill_origin(st) == "absent":
                assert entries == []
                continue
            assert len(entries) == 1
            snap = entries[0]
            assert snap["origin"] == _skill_origin(st), step
            assert (snap["status"] == "ok") == _skill_valid(st), step
            assert set(snap["default_roles"]) == _skill_default_roles(st), step
            eff_roles = _skill_effective_roles(st)
            assert set(snap["enabled_roles"]) == eff_roles, step
            assert set(snap["active_roles"]) == _skill_active_roles(st), step

        # Real NikaScheduler: system prompt stays frozen across turns while
        # the live skill catalog reaches the next turn of the same session.
        for idx_turn in range(2):
            tid = await sched.ingest(
                IngressEnvelope(
                    event_id=f"formal_ev_{idx_turn}",
                    source=IngressSource.WEB,
                    thread_key="web:formal_refinement",
                    prompt="use probe_skill",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    requested_specialist="main",
                )
            )
            await sched.drain()
            task = await ledger.get_task(tid)
            assert task is not None and task.status == TaskStatus.DONE
        assert provider.sys_prompts[0] == "sys_main"
        assert all(sp == provider.sys_prompts[0] for sp in provider.sys_prompts)
    finally:
        await sched.close()
        store.close()
        await ledger.close()


# ===========================================================================
# PART 1C: THREAD QUEUE ITEM LIFECYCLE — REAL LEDGER CAS INVARIANTS
# ===========================================================================


async def test_formal_thread_queue_item_bfs_invariants(
    tmp_path: Path,
) -> None:
    """Explore queue lifecycle transitions against real SQLite CAS methods."""
    from nextloop import FinishReason, ModelResponse

    from nika.contracts import (
        QUEUE_DELETED_MARKER,
        QUEUE_STEERED_MARKER,
        IngressEnvelope,
        IngressSource,
        ReplyKind,
        ReplyTarget,
        TaskStatus,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import build_ledger_store, make_scheduler_deps

    class _OkProvider:
        async def complete(
            self, request: object, *, attempt: int, cancel: object
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    async def _step(
        tmp_dir: Path,
        spec: str,
        busy: bool,
        history: tuple[str, ...],
    ) -> tuple[str, str, int, bool]:
        storage = build_ledger_store(
            tmp_dir / f"q_{len(history)}_{abs(hash((spec, busy, history)))}.db"
        )
        sched = NikaScheduler(
            make_scheduler_deps(storage, _OkProvider(), NikaToolRuntime())
        )
        tk = "web:bfs"
        try:
            # Seed a resident session without spawning background runners.
            anchor = await storage.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_anchor",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt="anchor",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    requested_specialist=spec,
                )
            )
            assert anchor.task is not None
            if busy:
                assert await storage.ledger.mark_task_running(anchor.task.task_id)
            else:
                await storage.ledger.settle_delivered(
                    anchor.task.task_id, "fm_a", "done"
                )
            q = await storage.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_q",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt="Q_BODY",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    requested_specialist=spec,
                    send_mode="queue",
                )
            )
            assert q.task is not None
            qid = q.task.task_id
            runs = 0
            for act, caller in zip(history[0::2], history[1::2], strict=True):
                row = await storage.ledger.get_task(qid)
                assert row is not None
                if act == "runner_claim":
                    if await storage.ledger.mark_task_running(qid):
                        runs += 1
                elif act == "runner_finish":
                    if row.status == TaskStatus.RUNNING:
                        await storage.ledger.settle_delivered(qid, f"fm_{len(history)}", "ok")
                elif act == "queue_edit":
                    await storage.ledger.update_queued_prompt(
                        qid, thread_key=tk, specialist=caller, prompt="Q_EDITED"
                    )
                elif act == "queue_delete":
                    await storage.ledger.supersede_queued_ingress(
                        qid,
                        thread_key=tk,
                        specialist=caller,
                        marker=QUEUE_DELETED_MARKER,
                    )
                elif act == "queue_steer":
                    await storage.ledger.supersede_queued_ingress(
                        qid,
                        thread_key=tk,
                        specialist=caller,
                        marker=QUEUE_STEERED_MARKER,
                    )
                after = await storage.ledger.get_task(qid)
                assert after is not None
                assert runs <= 1
                if after.summary in (QUEUE_DELETED_MARKER, QUEUE_STEERED_MARKER):
                    assert after.status == TaskStatus.FAILED
                    assert runs == 0
                    assert await storage.ledger.get_latest_interrupted_task(tk) is None
                if after.status != TaskStatus.QUEUED:
                    assert not await storage.ledger.update_queued_prompt(
                        qid, thread_key=tk, specialist=spec, prompt="LATE"
                    )
                    assert await storage.ledger.supersede_queued_ingress(
                        qid, thread_key=tk, specialist=spec, marker="x"
                    ) is None
                if caller != spec and act.startswith("queue_"):
                    assert after.prompt == row.prompt
                    assert after.status == row.status
                    assert after.summary == row.summary
            final = await storage.ledger.get_task(qid)
            assert final is not None
            nd = await storage.ledger.get_latest_interrupted_task(tk)
            return (
                final.status.value,
                final.summary or ("edited" if final.prompt == "Q_EDITED" else "orig"),
                runs,
                nd is not None,
            )
        finally:
            await sched.close()
            await storage.close()

    actions = (
        "runner_claim",
        "runner_finish",
        "queue_edit",
        "queue_delete",
        "queue_steer",
    )
    callers = ("main", "coder")
    outcomes: set[tuple[str, str, int, bool]] = set()
    sub_id = 0
    for spec in ("main", "coder"):
        for busy in (False, True):
            seen_states: set[tuple[str, str, int, bool]] = set()
            work: deque[tuple[str, ...]] = deque([()])
            while work:
                hist = work.popleft()
                sub_id += 1
                out = await _step(tmp_path / f"s{sub_id}", spec, busy, hist)
                outcomes.add(out)
                if out in seen_states or len(hist) >= 8:
                    continue
                seen_states.add(out)
                for act in actions:
                    for caller in callers:
                        work.append((*hist, act, caller))
            assert len(seen_states) >= 4
    assert sub_id > 50
    assert all(runs <= 1 for _, _, runs, _ in outcomes)
    assert any(st == TaskStatus.DONE.value and runs == 1 for st, _, runs, _ in outcomes)
    assert any(st == TaskStatus.FAILED.value for st, _, _, _ in outcomes)
