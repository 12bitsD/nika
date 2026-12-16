"""Adversarial tests for idle-only manual `/compact` (Issue #29)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    FinishReason,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    NewEvent,
    ProviderError,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ValidatedCall,
)
from nextloop.events.approval import (
    approval_requested_event,
    make_approval_request,
)
from nextloop.events.codec import message_to_data
from nextloop.events.repair import repair_events

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    TaskStatus,
)
from nika.core.context_meter import CONTEXT_METERS
from nika.core.tools import NikaToolRuntime
from nika.runtime.compact_ops import compact_lock_for, preflight_compact_surface
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.runtime.scheduler import NikaScheduler
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)


def _user_ev(turn: int, text: str, *, input_id: str = "") -> NewEvent:
    payload: dict[str, Any] = {
        "message": message_to_data(Message("user", text))
    }
    if input_id:
        payload["input_id"] = input_id
    return NewEvent(
        EventType.USER_MESSAGE,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
    )


def _assistant_ev(
    turn: int, text: str, *, calls: Sequence[ToolCall] = ()
) -> NewEvent:
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload={
            "message": message_to_data(
                Message("assistant", text, tool_calls=tuple(calls))
            )
        },
    )


def _closed_turn(text_size: int = 6_000) -> list[NewEvent]:
    text = "context " * (text_size // 8)
    return [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            1,
            0,
            payload={"input_id": "in1", "content": text},
        ),
        NewEvent(EventType.TURN_START, 1, 0),
        NewEvent(EventType.STEP_START, 1, 1),
        _user_ev(1, text, input_id="in1"),
        _assistant_ev(1, "answer " * (text_size // 7)),
        NewEvent(EventType.STEP_END, 1, 1, payload={"status": "final"}),
        NewEvent(
            EventType.TURN_END, 1, 1, payload={"status": "succeeded"}
        ),
    ]


async def _write_events(
    store: SQLiteEventStore, sid: str, drafts: Sequence[NewEvent]
) -> tuple[Event, ...]:
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    if drafts:
        await store.append(sid, epoch, seq + 1, drafts)
    return tuple(await store.load_recovery(sid))


def _approval_event() -> NewEvent:
    from nextloop import ApprovalPolicy, ToolEffect, ToolSpec

    spec = ToolSpec(
        name="bash",
        description="run",
        parameters={"type": "object", "properties": {}},
        effect=ToolEffect.NON_IDEMPOTENT,
        approval=ApprovalPolicy(version="1"),
    )
    call = ToolCall(
        call_id="c1",
        name="bash",
        arguments='{"command":"ls"}',
        operation_id="op1",
    )
    validated = ValidatedCall(
        call=call, spec=spec, arguments={"command": "ls"}
    )
    req = make_approval_request([validated], turn=1, step=1)
    assert req is not None
    return approval_requested_event(req)



def _packs() -> Any:
    packs = make_minimal_packs()
    return {
        k: type(v)(
            specialist=v.specialist,
            tools=v.tools,
            skills=v.skills,
            loop_config=LoopConfig(
                system_prompt=v.loop_config.system_prompt,
                compaction_prompt="Summarize the conversation concisely.",
            ),
        )
        for k, v in packs.items()
    }


def _deps(ls: Any, provider: Any) -> Any:
    return make_scheduler_deps(ls, provider, NikaToolRuntime(), packs=_packs())


def _materialize(drafts: Sequence[NewEvent]) -> list[Event]:
    return [
        Event(
            session_id="s",
            seq=i + 1,
            turn=d.turn,
            step=d.step,
            attempt=d.attempt,
            writer_epoch=1,
            event_id=f"e{i}",
            event_type=d.event_type,
            surface_op=d.surface_op,
            payload=d.payload,
            occurred_at="2026-01-01T00:00:00Z",
        )
        for i, d in enumerate(drafts)
    ]


def test_preflight_all_rejection_branches() -> None:
    assert preflight_compact_surface([], []) == "empty_session"
    short = _materialize(_closed_turn(400))
    assert preflight_compact_surface(short, short) == "context_too_small"

    good = _materialize(_closed_turn(6_000))
    assert preflight_compact_surface(good, good) is None

    with_approval = _materialize([*_closed_turn(6_000), _approval_event()])
    assert (
        preflight_compact_surface(good, with_approval) == "approval_pending"
    )

    with_pending = _materialize(
        [
            *_closed_turn(6_000),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                2,
                0,
                payload={"input_id": "in2", "content": "queued"},
            ),
        ]
    )
    assert preflight_compact_surface(good, with_pending) == "pending_inputs"

    interrupted = _materialize(
        [*_closed_turn(6_000), NewEvent(EventType.TURN_START, 2, 0)]
    )
    assert (
        preflight_compact_surface(good, interrupted) == "interrupted_turn"
    )

    unpaired = _materialize(
        [
            *_closed_turn(6_000),
            _assistant_ev(
                1,
                "calling tool",
                calls=[ToolCall(call_id="c9", name="bash", arguments="{}")],
            ),
        ]
    )
    assert preflight_compact_surface(unpaired, good) == "unresolved_tools"


class _GateProvider(ModelProvider):
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        self.calls += 1
        self.entered.set()
        await self.gate.wait()
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        res = await self.complete(request, attempt=attempt, cancel=cancel)
        emit({"channel": "content", "delta": res.content})
        return res


def _compact_action(tk: str, target: str = "main") -> ControlAction:
    return ControlAction(
        action=ControlActionKind.COMPACT,
        thread_key=tk,
        source="web",
        actor_id="u1",
        target=target,
    )


def _snapshot_tables(db_path: Path) -> tuple[list[Any], list[Any]]:
    import sqlite3

    conn = sqlite3.connect(db_path)
    evs = conn.execute(
        "SELECT session_id, seq, event_id, event_type, surface_op, "
        "payload_json "
        "FROM session_events ORDER BY session_id, seq"
    ).fetchall()
    writers = conn.execute(
        "SELECT session_id, writer_epoch FROM session_writers "
        "ORDER BY session_id"
    ).fetchall()
    conn.close()
    return evs, writers


async def test_compact_empty_archived_and_cross_thread_isolation(
    tmp_path: Path,
) -> None:
    ls = build_ledger_store(tmp_path / "c1.db")
    provider = StaticModelProvider("unused")
    sched = NikaScheduler(_deps(ls, provider))
    try:
        tk_a, tk_b = "web:ca", "web:cb"
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_a",
                source="web",
                thread_key=tk_a,
                prompt="seed " * 600,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        tid_b = await sched.ingest(
            IngressEnvelope(
                event_id="ev_b",
                source="web",
                thread_key=tk_b,
                prompt="seed " * 600,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert tid and tid_b
        before = _snapshot_tables(ls.path)

        empty = await sched.apply_control(_compact_action(tk_a, "coder"))
        assert empty["ok"] is False and empty["code"] == "empty_session"

        other = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.COMPACT,
                thread_key=tk_a,
                source="web",
                actor_id="u1",
                text="web:cb",
            )
        )
        assert other["ok"] is False
        assert _snapshot_tables(ls.path) == before

        await sched.apply_control(
            ControlAction(
                action=ControlActionKind.ARCHIVE,
                thread_key=tk_b,
                source="web",
                actor_id="u1",
            )
        )
        before_arch = _snapshot_tables(ls.path)
        arch = await sched.apply_control(_compact_action(tk_b, "main"))
        assert arch["ok"] is False and arch["code"] == "archived"
        assert _snapshot_tables(ls.path) == before_arch
    finally:
        await sched.close()
        await ls.close()


async def test_compact_rejected_while_running_and_stream_survives(
    tmp_path: Path,
) -> None:
    """AT-18: active turn must reject /compact and finish with final intact."""
    ls = build_ledger_store(tmp_path / "busy.db")
    provider = _GateProvider()
    sched = NikaScheduler(_deps(ls, provider))
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_busy",
                source="web",
                thread_key="web:busy",
                prompt="work " * 800,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.entered.wait(), timeout=5)
        res = await sched.apply_control(_compact_action("web:busy"))
        assert res["ok"] is False and res["code"] == "session_busy"
        provider.gate.set()
        await sched.drain()
        task = await ls.ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE
        evs = await ls.ledger.list_output_events_for_tasks(
            "web:busy", [tid], include_thread_events=False
        )
        assert any(
            e.kind == "final" and e.payload.get("text") == "done"
            for e in evs
        )
    finally:
        provider.gate.set()
        await sched.close()
        await ls.close()


async def test_compact_rejects_native_approval_and_interrupted_turn(
    tmp_path: Path,
) -> None:
    """AT-19 / AT-12: approval-pending & crashed sessions are read-only."""
    ls = build_ledger_store(tmp_path / "ap.db")
    sched = NikaScheduler(
        _deps(ls, StaticModelProvider("no"))
    )
    try:
        for tk, extra in (
            ("web:ap", [_approval_event()]),
            ("web:int", [NewEvent(EventType.TURN_START, 2, 0)]),
        ):
            dec = await ls.ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev_{tk}",
                    source="web",
                    thread_key=tk,
                    prompt="seed",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
            await _write_events(
                ls.store, dec.task.session_id, [*_closed_turn(6_000), *extra]
            )
        before = _snapshot_tables(ls.path)
        r_ap = await sched.apply_control(_compact_action("web:ap"))
        r_int = await sched.apply_control(_compact_action("web:int"))
        assert r_ap["code"] == "approval_pending"
        assert r_int["code"] == "interrupted_turn"
        assert _snapshot_tables(ls.path) == before
    finally:
        await sched.close()
        await ls.close()


async def test_compact_model_failure_empty_or_growing_summary_zero_writes(
    tmp_path: Path,
) -> None:
    """AT-20: provider error / empty / non-shrinking summaries write nothing."""

    class _BadSummaryProvider(ModelProvider):
        def __init__(self, mode: str) -> None:
            self.mode = mode

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            if self.mode == "error":
                raise ProviderError("503 backend down")
            if self.mode == "empty":
                return ModelResponse(
                    content="   ", finish_reason=FinishReason.STOP
                )
            return ModelResponse(
                content="bloat " * 8_000, finish_reason=FinishReason.STOP
            )

    for mode, expected in (
        ("error", "provider_error"),
        ("empty", "not_shrinking"),
        ("grow", "not_shrinking"),
    ):
        ls = build_ledger_store(tmp_path / f"bad_{mode}.db")
        sched = NikaScheduler(
            _deps(ls, _BadSummaryProvider(mode))
        )
        try:
            dec = await ls.ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev_{mode}",
                    source="web",
                    thread_key=f"web:{mode}",
                    prompt="seed",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
            await _write_events(
                ls.store, dec.task.session_id, _closed_turn(6_000)
            )
            before = _snapshot_tables(ls.path)
            res = await sched.apply_control(_compact_action(f"web:{mode}"))
            assert res["ok"] is False and res["code"] == expected
            assert _snapshot_tables(ls.path) == before
        finally:
            await sched.close()
            await ls.close()


async def test_compact_success_atomic_preserves_working_context_and_continues(
    tmp_path: Path,
) -> None:
    """AT-21: /compact writes closed EPOCH turn and next turn works."""
    ls = build_ledger_store(tmp_path / "ok.db")
    provider = StaticModelProvider("concise summary", "followup answer")
    sched = NikaScheduler(_deps(ls, provider))
    try:
        dec = await ls.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_ok",
                source="web",
                thread_key="web:ok",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
        sid = dec.task.session_id
        wc = NewEvent(
            EventType.USER_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(Message("user", "goal: ship HUD")),
                "working_context": {"action": "set", "scope": "session"},
            },
        )
        await _write_events(ls.store, sid, [wc, *_closed_turn(8_000)])
        CONTEXT_METERS.evict(sid)
        res = await sched.apply_control(_compact_action("web:ok"))
        assert res["ok"] is True, res
        assert res["after_tokens"] < res["before_tokens"]
        assert res["compactions"] == 1

        history = await ls.store.load_recovery(sid)
        assert repair_events(history).interrupted_turns == ()
        surface = await ls.store.load_surface(sid)
        assert surface[0].event_type == EventType.COMPACTION
        assert any(
            e.payload.get("working_context", {}).get("action") == "set"
            for e in surface
        )
        snap = res["context"]
        assert snap["used_tokens"] < res["before_tokens"]
        assert snap["used_tokens"] < 1_000
        assert snap["source"] == "estimate"
        assert snap["totals"]["compactions"] == 1

        # Follow-up conversation must run cleanly on top of the manual EPOCH
        tid2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_ok_2",
                source="web",
                thread_key="web:ok",
                prompt="continue please",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        t2 = await ls.ledger.get_task(tid2)
        assert t2 is not None and t2.status == TaskStatus.DONE
        followup_req = provider.requests[-1]
        assert any("[Task summary]" in m.content for m in followup_req.messages)
        assert any("goal: ship HUD" in m.content for m in followup_req.messages)
    finally:
        await sched.close()
        await ls.close()


async def test_compact_concurrent_seq_change_rolls_back(tmp_path: Path) -> None:
    """Concurrent write during summary aborts commit, epoch intact."""
    ls = build_ledger_store(tmp_path / "race.db")

    class _RacingProvider(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sid = request.session_id
            epoch, seq, _ = await ls.store.attach_writer(sid, force=True)
            await ls.store.append(
                sid,
                epoch,
                seq + 1,
                [NewEvent(EventType.TURN_START, 99, 0)],
            )
            return ModelResponse(
                content="short summary", finish_reason=FinishReason.STOP
            )

    sched = NikaScheduler(
        _deps(ls, _RacingProvider())
    )
    try:
        dec = await ls.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_race",
                source="web",
                thread_key="web:race",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
        sid = dec.task.session_id
        await _write_events(ls.store, sid, _closed_turn(6_000))
        res = await sched.apply_control(_compact_action("web:race"))
        assert res["ok"] is False and res["code"] == "concurrent_update"
        history = await ls.store.load_recovery(sid)
        assert all(e.event_type != EventType.COMPACTION for e in history)
        assert history[-1].turn == 99
    finally:
        await sched.close()
        await ls.close()


async def test_compact_unlocked_control_and_concurrent_mutex(
    tmp_path: Path,
) -> None:
    """AT-22: slow /compact leaves switch/stop fast; 2nd rejected."""
    ls = build_ledger_store(tmp_path / "lock.db")

    class _SlowCompactProvider(ModelProvider):
        def __init__(self) -> None:
            self.compacting = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.compacting.set()
            await self.release.wait()
            return ModelResponse(
                content="tidy summary", finish_reason=FinishReason.STOP
            )

    provider = _SlowCompactProvider()
    sched = NikaScheduler(_deps(ls, provider))
    try:
        dec = await ls.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_lock",
                source="web",
                thread_key="web:lock",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
        sid = dec.task.session_id
        await _write_events(ls.store, sid, _closed_turn(6_000))

        first = asyncio.create_task(
            sched.apply_control(_compact_action("web:lock"))
        )
        await asyncio.wait_for(provider.compacting.wait(), timeout=5)

        t0 = time.monotonic()
        sw = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key="web:lock",
                source="web",
                actor_id="u1",
                target="coder",
            )
        )
        switch_ms = (time.monotonic() - t0) * 1000
        assert sw["ok"] is True and switch_ms < 200

        dup = await sched.apply_control(_compact_action("web:lock"))
        assert dup["ok"] is False and dup["code"] == "compact_in_progress"

        provider.release.set()
        res = await first
        assert res["ok"] is True
        history = await ls.store.load_recovery(sid)
        comps = [e for e in history if e.event_type == EventType.COMPACTION]
        assert len(comps) == 1
    finally:
        provider.release.set()
        await sched.close()
        await ls.close()


async def test_feishu_slash_compact_routes_and_passthrough(
    tmp_path: Path,
) -> None:
    ls = build_ledger_store(tmp_path / "fs.db")
    sched = NikaScheduler(
        _deps(ls, StaticModelProvider("brief summary"))
    )
    try:
        dec = await ls.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_fs",
                source="web",
                thread_key="feishu:dm:oc1",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ls.ledger.settle_delivered(dec.task.task_id, "fm1", "seed")
        await _write_events(ls.store, dec.task.session_id, _closed_turn(6_000))
        assert (
            await handle_feishu_slash_command(
                "/compact/notes.md",
                thread_key="feishu:dm:oc1",
                actor_id="ou_u",
                scheduler=sched,
            )
            is None
        )
        reply = await handle_feishu_slash_command(
            "/compact",
            thread_key="feishu:dm:oc1",
            actor_id="ou_u",
            scheduler=sched,
        )
        assert reply is not None and "已整理上下文" in reply
    finally:
        await sched.close()
        await ls.close()


async def test_compact_gates_new_turn_before_loop_and_rechecks_busy(
    tmp_path: Path,
) -> None:
    """P0-1: new turn waits on compact lock before loop; no stale epoch."""

    class _CompactThenTurnProvider(ModelProvider):
        def __init__(self) -> None:
            self.compact_started = asyncio.Event()
            self.release_compact = asyncio.Event()
            self.compact_calls = 0
            self.armed = False

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            if not self.armed or self.compact_started.is_set():
                return ModelResponse(
                    content="turn2 answer", finish_reason=FinishReason.STOP
                )
            self.compact_calls += 1
            self.compact_started.set()
            await self.release_compact.wait()
            return ModelResponse(
                content="short summary", finish_reason=FinishReason.STOP
            )

        async def complete_with_preview(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
            emit: Callable[[Mapping[str, Any]], None],
        ) -> ModelResponse:
            if self.armed and not self.compact_started.is_set():
                return await self.complete(
                    request, attempt=attempt, cancel=cancel
                )
            del request, attempt, cancel
            emit({"channel": "content", "delta": "turn2 answer"})
            return ModelResponse(
                content="turn2 answer", finish_reason=FinishReason.STOP
            )

    ls = build_ledger_store(tmp_path / "gate.db")
    sched = NikaScheduler(
        _deps(ls, StaticModelProvider("seed " * 900))
    )
    try:
        tid1 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_g1",
                source="web",
                thread_key="web:gate",
                prompt="q " * 2_500,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        t1 = await ls.ledger.get_task(tid1)
        assert t1 is not None
        sid = t1.session_id

        provider = _CompactThenTurnProvider()
        sched._deps.provider = provider
        entered_loop = asyncio.Event()
        orig_run = sched._loop.run

        async def _spy_run(ctx: Any) -> Any:
            entered_loop.set()
            return await orig_run(ctx)

        sched._loop.run = _spy_run  # type: ignore[assignment]
        provider.armed = True

        compact_task = asyncio.create_task(
            sched.apply_control(_compact_action("web:gate"))
        )
        await asyncio.wait_for(provider.compact_started.wait(), timeout=5)
        tid2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_g2",
                source="web",
                thread_key="web:gate",
                prompt="new msg while compacting",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.sleep(0.1)
        # Loop must NOT have entered AgentLoop.run while /compact holds lock
        assert not entered_loop.is_set()
        provider.release_compact.set()
        compact_res = await asyncio.wait_for(compact_task, timeout=5)
        # Post-LLM busy recheck rejects commit because turn 2 is now active
        assert compact_res["ok"] is False
        assert compact_res["code"] == "session_busy"
        await sched.drain()
        assert entered_loop.is_set()
        t2 = await ls.ledger.get_task(tid2)
        assert t2 is not None and t2.status == TaskStatus.DONE
        hist = await ls.store.load_recovery(sid)
        assert all(e.event_type != EventType.COMPACTION for e in hist)
    finally:
        provider.release_compact.set()
        await sched.close()
        await ls.close()


async def test_compact_commits_then_queued_turn_runs_on_new_epoch(
    tmp_path: Path,
) -> None:
    """P0-1: compact finishing first lets the next turn attach on new EPOCH."""
    ls = build_ledger_store(tmp_path / "gate2.db")
    provider = StaticModelProvider("seed " * 900, "tidy summary", "after")
    sched = NikaScheduler(_deps(ls, provider))
    try:
        tid1 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_gg1",
                source="web",
                thread_key="web:gate2",
                prompt="q " * 2_500,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        t1 = await ls.ledger.get_task(tid1)
        assert t1 is not None
        sid = t1.session_id

        res = await sched.apply_control(_compact_action("web:gate2"))
        assert res["ok"] is True
        lock = compact_lock_for(sid)
        assert lock is None or not lock.locked()

        tid2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_gg2",
                source="web",
                thread_key="web:gate2",
                prompt="follow up",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        t2 = await ls.ledger.get_task(tid2)
        assert t2 is not None and t2.status == TaskStatus.DONE
        hist = await ls.store.load_recovery(sid)
        assert repair_events(hist).interrupted_turns == ()
        assert sum(e.event_type == EventType.COMPACTION for e in hist) == 1
    finally:
        await sched.close()
        await ls.close()


async def test_compact_overhead_includes_presented_tool_catalog(
    tmp_path: Path,
) -> None:
    """P2-1: post-compact HUD includes tool schemas; no next-turn jump."""
    from nextloop import Completed, ToolSpec

    from nika.contracts import SpecialistId
    from nika.skills.packs import SpecialistPack

    class _TurnProvider(ModelProvider):
        def __init__(self) -> None:
            self.requests: list[CandidateRequest] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.requests.append(request)
            return ModelResponse(
                content="tiny summary", finish_reason=FinishReason.STOP
            )

        async def complete_with_preview(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
            emit: Callable[[Mapping[str, Any]], None],
        ) -> ModelResponse:
            del attempt, cancel
            self.requests.append(request)
            emit({"channel": "content", "delta": "answer"})
            return ModelResponse(
                content="answer",
                finish_reason=FinishReason.STOP,
                usage=None,
            )

    ls = build_ledger_store(tmp_path / "jump.db")
    rt = NikaToolRuntime()
    for i in range(12):
        rt.register(
            ToolSpec(
                name=f"tool_{i}",
                description="d" * 300,
                parameters={
                    "type": "object",
                    "properties": {
                        f"p{j}": {"type": "string", "description": "x" * 60}
                        for j in range(8)
                    },
                },
            ),
            lambda args, ctx: Completed("ok"),
        )
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            tools=frozenset(f"tool_{i}" for i in range(12)),
            skills=(),
            loop_config=LoopConfig(
                system_prompt="sys " * 300, compaction_prompt="Summarize."
            ),
        )
    }
    provider = _TurnProvider()
    sched = NikaScheduler(
        make_scheduler_deps(ls, provider, rt, packs=packs)
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="ev_j1",
                source="web",
                thread_key="web:jump",
                prompt="q " * 3_000,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        res = await sched.apply_control(_compact_action("web:jump"))
        assert res["ok"] is True
        hud_after = int(res["context"]["used_tokens"])
        assert hud_after > 2_000

        tid2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_j2",
                source="web",
                thread_key="web:jump",
                prompt="next",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        t2 = await ls.ledger.get_task(tid2)
        assert t2 is not None and t2.status == TaskStatus.DONE
        real_tokens = (
            len(provider.requests[-1].canonical_bytes()) + 3
        ) // 4
        assert abs(hud_after - real_tokens) <= max(200, real_tokens // 5)
    finally:
        await sched.close()
        await ls.close()


async def test_stop_while_waiting_compact_lock_skips_specialist_turn(
    tmp_path: Path,
) -> None:
    from nika.contracts import SpecialistId
    from nika.skills.packs import SpecialistPack

    class _CountingProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.compacting = asyncio.Event()
            self.release = asyncio.Event()
            self.turn2_started = asyncio.Event()
            self.release_turn2 = asyncio.Event()
            self.armed = False

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt
            self.calls += 1
            if self.armed and not self.compacting.is_set():
                self.compacting.set()
                await self.release.wait()
                return ModelResponse(
                    content="short summary",
                    finish_reason=FinishReason.STOP,
                )
            if self.compacting.is_set():
                self.turn2_started.set()
                await self.release_turn2.wait()
                if cancel.is_set():
                    raise asyncio.CancelledError
            return ModelResponse(
                content="ok",
                finish_reason=FinishReason.STOP,
            )

    ls = build_ledger_store(tmp_path / "stop_wait.db")
    rt = NikaToolRuntime()
    packs = make_minimal_packs()
    packs[SpecialistId.CODER] = SpecialistPack(
        specialist=SpecialistId.CODER,
        tools=frozenset(),
        skills=(),
        loop_config=LoopConfig(
            system_prompt="coder sys", compaction_prompt="Summarize."
        ),
    )
    provider = _CountingProvider()
    sched = NikaScheduler(make_scheduler_deps(ls, provider, rt, packs=packs))
    try:
        await sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key="web:stopwait",
                source="web",
                actor_id="u1",
                target="coder",
            )
        )
        t1 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_sw1",
                source="web",
                thread_key="web:stopwait",
                prompt="seed " * 2_000,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task1 = await ls.ledger.get_task(t1)
        assert task1 is not None and task1.status == TaskStatus.DONE
        calls_before = provider.calls
        provider.armed = True

        compact_task = asyncio.create_task(
            sched.apply_control(
                ControlAction(
                    action=ControlActionKind.COMPACT,
                    thread_key="web:stopwait",
                    source="web",
                    actor_id="u1",
                    target="coder",
                )
            )
        )
        await asyncio.wait_for(provider.compacting.wait(), timeout=5)
        t2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_sw2",
                source="web",
                thread_key="web:stopwait",
                prompt="should be stopped",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await asyncio.sleep(0.05)
        assert not provider.turn2_started.is_set()
        stopped = await sched.stop("web:stopwait")
        assert stopped is True
        res = await asyncio.wait_for(compact_task, timeout=5)
        assert res["ok"] is False and res["code"] == "cancelled"
        provider.release.set()
        provider.release_turn2.set()
        await sched.drain()

        task2 = await ls.ledger.get_task(t2)
        assert task2 is not None
        assert task2.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED)
        assert not provider.turn2_started.is_set()
        assert provider.calls == calls_before + 1
    finally:
        provider.release.set()
        provider.release_turn2.set()
        await sched.close()
        await ls.close()


async def test_resident_tool_specs_do_not_pollute_session_cache_in_plan_mode(
    tmp_path: Path,
) -> None:
    from nika.runtime.compact_ops import _resident_tool_specs
    from nika.workspace.plan_mode import register_plan_tools
    from nika.workspace.workspace import (
        WorkspaceMount,
        register_workspace_tools,
    )

    ls = build_ledger_store(tmp_path / "specs_cache.db")
    rt = NikaToolRuntime()
    register_workspace_tools(
        rt, WorkspaceMount(roots=(tmp_path,), scratch_roots=())
    )
    register_plan_tools(rt, ls.ledger)
    packs = make_minimal_packs()
    main_pack = next(iter(packs.values()))
    sched = NikaScheduler(make_scheduler_deps(ls, StaticModelProvider(), rt, packs=packs))
    try:
        specs = _resident_tool_specs(
            sched,
            sid="sess_uncached",
            specialist="main",
            pack=main_pack,
            page_bytes=1024,
            planning=True,
        )
        assert specs is not None
        names = {s.name for s in specs}
        assert "write" not in names and "edit" not in names
        assert "sess_uncached" not in rt._session_scopes
        assert rt.get_identity("sess_uncached") is None
    finally:
        await sched.close()
        await ls.close()


async def test_compact_user_stop_returns_cancelled_code_and_neutral_notice(
    tmp_path: Path,
) -> None:
    class _SlowCompactProvider:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.armed = False

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            if self.armed:
                self.started.set()
                await self.release.wait()
                return ModelResponse(
                    content="short summary",
                    finish_reason=FinishReason.STOP,
                )
            return ModelResponse(
                content="ok",
                finish_reason=FinishReason.STOP,
            )

    ls = build_ledger_store(tmp_path / "stop_compact.db")
    provider = _SlowCompactProvider()
    deps = make_scheduler_deps(ls, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="ev_sc1",
                source="web",
                thread_key="web:stopcompact",
                prompt="seed " * 2_000,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        provider.armed = True
        notices: list[str] = []
        async with deps.event_bus.subscribe("web:stopcompact") as bus_q:  # type: ignore[union-attr]
            compact_task = asyncio.create_task(
                sched.apply_control(
                    ControlAction(
                        action=ControlActionKind.COMPACT,
                        thread_key="web:stopcompact",
                        source="web",
                        actor_id="u1",
                    )
                )
            )
            await asyncio.wait_for(provider.started.wait(), timeout=5)
            assert await sched.stop("web:stopcompact") is True
            provider.release.set()
            res = await asyncio.wait_for(compact_task, timeout=5)
            while not bus_q.empty():
                ev = bus_q.get_nowait()
                if ev.kind == "state_sync":
                    notices.append(str(ev.payload.get("text") or ""))
        assert res["ok"] is False
        assert res["code"] == "cancelled"
        assert "正在运行" not in res["error"]
        assert "已取消" in res["error"]
        assert any(
            "已取消" in note and "正在运行" not in note for note in notices
        )
        agent = await ls.ledger.get_latest_card_agent("web:stopcompact", "main")
        assert agent is not None
        history = await ls.store.load_recovery(agent.session_id)
        assert not any(e.event_type == EventType.COMPACTION for e in history)
    finally:
        provider.release.set()
        await sched.close()
        await ls.close()
