"""Cross-path regression tests for provenance pairing (review round 1).

Covers storeless fallback with operation_id, missing operation_id with system
prefix, non-intact placeholder inheritance, mid-turn EPOCH compaction,
load_surface/append concurrency, attach_writer_checked incremental feed,
event_id header matching, store wiring, memory footprint, and vision pairing.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    AgentLoop,
    CandidateRequest,
    Event,
    EventStore,
    EventType,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    Message,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    TurnContext,
    TurnStatus,
)
from nextloop.adapters.base import EventStoreWrapper
from nextloop.events.project import ProjectionState, compaction_events

from nika.core.tool_provenance import (
    INTERRUPTED_TOOL_RESULT,
    ProvenanceEventStore,
    ToolProvenanceRegistry,
    pair_with_provenance,
)
from nika.models import models as models_mod
from tests.support import build_ledger_store
from tests.test_tool_pairing_order import (
    _validate_all_protocols,
    _validate_chat_strict,
)


def _assistant(
    *calls: tuple[str, str, str | None], content: str = ""
) -> Message:
    return Message(
        role="assistant",
        content=content,
        tool_calls=tuple(
            ToolCall(cid, name, "{}", operation_id=op)
            for cid, name, op in calls
        ),
    )


def _tool(cid: str, name: str, content: str) -> Message:
    return Message(role="tool", tool_call_id=cid, name=name, content=content)


def _seed_events(
    turns: list[tuple[int, list[tuple[str, str, str | None, str | None]]]],
) -> list[NewEvent]:
    """Each call tuple: (call_id, name, operation_id, result_content|None)."""
    evs: list[NewEvent] = []
    for turn, calls in turns:
        evs.extend(
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn,
                    0,
                    payload={"input_id": f"in_{turn}", "content": f"q{turn}"},
                ),
                NewEvent(EventType.TURN_START, turn, 0, payload={}),
                NewEvent(EventType.STEP_START, turn, 1, payload={}),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": f"in_{turn}",
                        "message": {"role": "user", "content": f"q{turn}"},
                    },
                ),
                NewEvent(EventType.STEP_START, turn, 2, payload={}),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    turn,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": cid,
                                    "name": name,
                                    "arguments": "{}",
                                    **({"operation_id": op} if op else {}),
                                }
                                for cid, name, op, _ in calls
                            ],
                        },
                    },
                ),
            ]
        )
        for cid, name, op, out in calls:
            if out is None:
                continue
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    turn,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": cid,
                        **({"operation_id": op} if op else {}),
                        "origin_turn": turn,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": out,
                            "name": name,
                            "tool_call_id": cid,
                        },
                        "outcome": {"kind": "completed", "content": out},
                    },
                )
            )
        evs.append(
            NewEvent(
                EventType.TURN_END, turn, 2, payload={"status": "completed"}
            )
        )
    return evs


def _project(
    sid: str, surface: Any, turn: int, step: int = 1
) -> tuple[Message, ...]:
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="system prompt here"),
        tools=(),
        turn=turn,
    )
    proj.seed(surface)
    return proj.project(turn=turn, step=step).request.messages


# 1. Storeless fallback with operation_id (P0)
def test_storeless_late_results_with_operation_id_preserved() -> None:
    reg = ToolProvenanceRegistry()
    msgs = (
        Message(role="system", content="sys"),
        Message(role="user", content="q1"),
        _assistant(("A", "read", "op_1_A"), ("B", "bash", "op_1_B")),
        Message(role="user", content="steer"),
        _tool("B", "bash", "real B output"),
        _tool("A", "read", "real A output"),
    )
    out = pair_with_provenance("unindexed", msgs, registry=reg)
    _validate_all_protocols(out)
    contents = [m.content for m in out if m.role == "tool"]
    assert "real A output" in contents
    assert "real B output" in contents
    assert INTERRUPTED_TOOL_RESULT not in contents
    assert pair_with_provenance("unindexed", out, registry=reg) is out


# 2. Indexed events lacking operation_id + system prefix (P1)
async def test_indexed_without_operation_id_with_system_prefix(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_no_op"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "noop.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("c1", "read", None, "alpha result")]),
                (2, [("c2", "read", None, None), ("c3", "bash", None, None)]),
            ]
        )
        # Late result for turn-2's c2 committed in turn 3 after a user steer.
        evs.append(
            NewEvent(
                EventType.TOOL_RESULT,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "c2",
                    "origin_turn": 2,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": "late beta result",
                        "name": "read",
                        "tool_call_id": "c2",
                    },
                    "outcome": {
                        "kind": "completed",
                        "content": "late beta result",
                    },
                },
            )
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        raw = _project(sid, await store.load_surface(sid), turn=4)
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.role == "assistant" and m.tool_calls]
        first_block = out[out.index(assistants[0]) + 1]
        second_block = [
            m.content
            for m in out[
                out.index(assistants[1]) + 1 : out.index(assistants[1]) + 3
            ]
        ]
        assert first_block.content == "alpha result"
        assert set(second_block) == {
            "late beta result",
            INTERRUPTED_TOOL_RESULT,
        }
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


def _late_result_event(
    turn: int, origin_turn: int, cid: str, name: str, content: str
) -> NewEvent:
    return NewEvent(
        EventType.TOOL_RESULT,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload={
            "call_id": cid,
            "origin_turn": origin_turn,
            "origin_step": 2,
            "message": {
                "role": "tool",
                "content": content,
                "name": name,
                "tool_call_id": cid,
            },
            "outcome": {"kind": "completed", "content": content},
        },
    )


async def test_missing_op_duplicate_call_id_same_assistant_consumed_in_order(
    tmp_path: Path,
) -> None:
    """eval fuzz iter=27: no operation_id + duplicate call_id in one assistant."""
    reg = ToolProvenanceRegistry()
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "dup_noop.db")), reg
    )
    try:
        sid = "s_dup_both"
        evs = _seed_events(
            [
                (
                    1,
                    [
                        ("dup_cid", "read", None, None),
                        ("dup_cid", "read", None, None),
                    ],
                ),
                (2, []),
            ]
        )
        evs.extend(
            _late_result_event(2, 1, "dup_cid", "read", text)
            for text in ("first dup output", "second dup output")
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        raw = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        a_idx = out.index(assistants[0])
        block = [m.content for m in out[a_idx + 1 : a_idx + 3]]
        assert block == ["first dup output", "second dup output"]
        assert out[a_idx + 3].content == "q2"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_missing_op_duplicate_call_id_out_of_order_names_match_slots(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_dup_names"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "dup_names.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (
                    1,
                    [
                        ("dup_cid", "read", None, None),
                        ("dup_cid", "bash", None, None),
                    ],
                ),
                (2, []),
            ]
        )
        evs.extend(
            [
                _late_result_event(2, 1, "dup_cid", "bash", "bash body"),
                _late_result_event(2, 1, "dup_cid", "read", "read body"),
            ]
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        raw = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        a_idx = out.index(assistants[0])
        block = [(m.name, m.content) for m in out[a_idx + 1 : a_idx + 3]]
        # Relocated results keep commit order (bash then read) at minimum indel.
        assert block == [("bash", "bash body"), ("read", "read body")]
        from tests.test_tool_provenance_formal import (
            _exact_min_indel_dp,
            _indel,
        )

        tool_idxs = [j for j, m in enumerate(raw) if m.role == "tool"]
        owners = dict.fromkeys(tool_idxs, a_idx)
        assert _indel(raw, out) == _exact_min_indel_dp(raw, owners) == 4
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_e2e_mock_provider_without_operation_id_and_system_prefix(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_mock_no_op"
    raw_sqlite = SQLiteEventStore(str(tmp_path / "mock.db"))
    store: EventStore = ProvenanceEventStore(raw_sqlite, reg)
    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "read",
            "read",
            {"type": "object", "properties": {}},
            mode=ToolExecutionMode.PARALLEL,
        ),
        lambda arguments, ctx: f"contents for {arguments.get('path', '')}",
    )
    captured: list[tuple[Message, ...]] = []

    class _Provider:
        def __init__(self) -> None:
            self.n = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.n += 1
            captured.append(
                pair_with_provenance(
                    request.session_id, request.messages, registry=reg
                )
            )
            if self.n == 1:
                return ModelResponse(
                    tool_calls=(ToolCall("call_a", "read", '{"path":"a.py"}'),),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            if self.n == 2:
                return ModelResponse(
                    tool_calls=(ToolCall("call_b", "read", '{"path":"b.py"}'),),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    class _Delivery:
        async def deliver(self, message: Any) -> None:
            del message

    try:
        # Legacy turn 1 stored without operation_id on calls/results.
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [
                    (
                        1,
                        [
                            ("legacy_a", "read", None, "legacy a body"),
                            ("legacy_b", "read", None, None),
                        ],
                    )
                ]
            ),
        )
        outcome = await AgentLoop().run(
            TurnContext(
                session_id=sid,
                input_id="in_2",
                initial_input="read both files",
                config=LoopConfig(system_prompt="You are a helpful assistant."),
                store=store,
                provider=_Provider(),
                tools=tools,
                delivery=_Delivery(),
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED
        final_req = captured[-1]
        _validate_all_protocols(final_req)
        tool_texts = [m.content for m in final_req if m.role == "tool"]
        assert "legacy a body" in tool_texts
        assert "contents for a.py" in tool_texts
        assert "contents for b.py" in tool_texts
        assert pair_with_provenance(sid, final_req, registry=reg) is final_req
    finally:
        raw_sqlite.close()


async def test_compacted_turn_late_result_never_steals_retained_slot(
    tmp_path: Path,
) -> None:
    """T2_cut2 ('late', 'lost'): compacted turn-1's late orphan must not bind
    to turn-2's unanswered call even when call_id and name match."""
    reg = ToolProvenanceRegistry()
    sid = "s_cut_late"
    raw = SQLiteEventStore(str(tmp_path / "cut_late.db"))
    store = ProvenanceEventStore(raw, reg)
    try:
        evs = [
            NewEvent(
                EventType.COMPACTION,
                1,
                1,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "turn 1 compacted"},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                2,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": "in_2",
                    "message": {"role": "user", "content": "q2"},
                },
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_2_0",
                            }
                        ],
                    },
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1_0",
                    "message": {
                        "role": "tool",
                        "content": "late output from compacted turn 1",
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "skipped", "reason": "late"},
                },
            ),
        ]
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        contents = [m.content for m in out if m.role == "tool"]
        assert contents == [INTERRUPTED_TOOL_RESULT]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


# 3. Unowned adjacent real result in non-intact indexed transcript (P1)
async def test_unowned_real_result_in_non_intact_transcript_not_erased(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_inherit"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "inherit.db")), reg
    )
    try:
        evs = _seed_events([(2, [("c2", "read", "op_2", "stored r2")])])
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        await store.load_surface(sid)
        # Turn 1 was compacted out of the store surface; its late real result
        # arrives via extra_messages alongside a partial turn-1 assistant.
        msgs = (
            Message(role="system", content="sys"),
            _assistant(("c1a", "read", "op_1a"), ("c1b", "read", "op_1b")),
            _tool("c1a", "read", "real unindexed r1a"),
            _assistant(("c2", "read", "op_2")),
            _tool("c2", "read", "stored r2"),
        )
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        contents = [m.content for m in out if m.role == "tool"]
        assert "real unindexed r1a" in contents
        assert "stored r2" in contents
    finally:
        await store.close()


# 4. Mid-turn EPOCH compaction followed by more tool calls (High)
async def test_mid_turn_epoch_compaction_retains_real_results(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_mid_epoch"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "epoch.db")), reg
    )
    try:
        t1 = _seed_events([(1, [("c1", "read", "op_1", "old turn result")])])
        t2_head = _seed_events(
            [(2, [("c2", "read", "op_2", "retained turn2 result")])]
        )[:-1]
        ep, sq, _ = await store.attach_writer(sid, force=True)
        c1 = await store.append(sid, ep, sq + 1, t1)
        c2 = await store.append(sid, ep, c1[-1].seq + 1, t2_head)
        surface = list(await store.load_surface(sid))
        retain_from = next(
            e.seq
            for e in surface
            if e.turn == 2 and e.event_type == EventType.USER_MESSAGE
        )
        # Mid-turn compaction commits EPOCH + retained tail; driver does NOT
        # call load_surface again before executing the next tool in this turn.
        comp = compaction_events(
            "summary of turn 1",
            surface,
            turn=2,
            step=3,
            retained_from_seq=retain_from,
        )
        c3 = await store.append(sid, ep, c2[-1].seq + 1, comp)
        retained_tail = [
            e
            for e in surface
            if e.seq >= retain_from and e.surface_op != SurfaceOp.EPOCH
        ]
        # Mirrors SessionExecution.append: EPOCH first, then retained tail.
        surface = [c3[0], *retained_tail, *c3[1:]]
        # Next tool step in the SAME turn 2.
        step4 = [
            NewEvent(EventType.STEP_START, 2, 4, payload={}),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                4,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "c3",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_3",
                            },
                            {
                                "call_id": "c3b",
                                "name": "bash",
                                "arguments": "{}",
                                "operation_id": "op_3b",
                            },
                        ],
                    },
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                4,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "c3",
                    "operation_id": "op_3",
                    "message": {
                        "role": "tool",
                        "content": "post-compaction result",
                        "name": "read",
                        "tool_call_id": "c3",
                    },
                    "outcome": {
                        "kind": "completed",
                        "content": "post-compaction result",
                    },
                },
            ),
        ]
        c4 = await store.append(sid, ep, c3[-1].seq + 1, step4)
        surface.extend(c4)
        msgs = _project(sid, surface, turn=2, step=5)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        contents = [m.content for m in out if m.role == "tool"]
        # Step 4 has c3 answered and c3b missing (non-intact): both the
        # pre-EPOCH retained result and the post-EPOCH result survive.
        assert contents == [
            "retained turn2 result",
            "post-compaction result",
            INTERRUPTED_TOOL_RESULT,
        ]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_noop_incremental_epoch_keeps_retained_and_new_results_aligned(
    tmp_path: Path,
) -> None:
    """Without operation_id, incremental EPOCH must not shift frozen pos keys."""
    reg = ToolProvenanceRegistry()
    sid = "s_noop_epoch"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "noop_epoch.db")), reg
    )
    try:
        t1 = _seed_events([(1, [("c1", "read", None, "old turn1 result")])])
        t2_head = _seed_events([(2, [("c2", "read", None, "retained data")])])[
            :-1
        ]
        ep, sq, _ = await store.attach_writer(sid, force=True)
        c1 = await store.append(sid, ep, sq + 1, t1)
        c2 = await store.append(sid, ep, c1[-1].seq + 1, t2_head)
        surface = list(await store.load_surface(sid))
        retain_from = next(
            e.seq
            for e in surface
            if e.turn == 2 and e.event_type == EventType.USER_MESSAGE
        )
        comp = compaction_events(
            "summary of turn 1",
            surface,
            turn=2,
            step=3,
            retained_from_seq=retain_from,
        )
        c3 = await store.append(sid, ep, c2[-1].seq + 1, comp)
        retained_tail = [
            e
            for e in surface
            if e.seq >= retain_from and e.surface_op != SurfaceOp.EPOCH
        ]
        surface = [c3[0], *retained_tail, *c3[1:]]
        step4 = _seed_events(
            [
                (
                    2,
                    [
                        ("c3", "read", None, "post-epoch r3"),
                        ("c3b", "bash", None, None),
                    ],
                )
            ]
        )[5:-1]
        step4 = [
            NewEvent(
                e.event_type,
                2,
                4 if e.step == 2 else e.step,
                surface_op=e.surface_op,
                payload={
                    **e.payload,
                    **(
                        {"origin_turn": 2, "origin_step": 4}
                        if e.event_type == EventType.TOOL_RESULT
                        else {}
                    ),
                },
            )
            for e in step4
        ]
        c4 = await store.append(sid, ep, c3[-1].seq + 1, step4)
        surface.extend(c4)
        msgs = _project(sid, surface, turn=2, step=5)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        a2_pos = out.index(assistants[0])
        a3_pos = out.index(assistants[1])
        assert out[a2_pos + 1].content == "retained data"
        assert out[a2_pos + 1].tool_call_id == "c2"
        assert [m.content for m in out[a3_pos + 1 : a3_pos + 3]] == [
            "post-epoch r3",
            INTERRUPTED_TOOL_RESULT,
        ]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_load_surface_during_attach_checked_epoch_never_resurrects(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_epoch_race"
    raw = SQLiteEventStore(str(tmp_path / "epoch_race.db"))
    snapshot_taken = asyncio.Event()
    release = asyncio.Event()
    armed = False

    class _PausableSurface(EventStoreWrapper):
        async def load_surface(self, session_id: str) -> Any:
            events = await super().load_surface(session_id)
            if armed:
                snapshot_taken.set()
                await release.wait()
            return events

    store = ProvenanceEventStore(_PausableSurface(raw), reg)
    load_task: asyncio.Task[Any] | None = None
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [(1, [("c1", "read", "op_1", "pre-compaction secret")])]
            ),
        )
        await store.load_surface(sid)
        armed = True
        load_task = asyncio.create_task(store.load_surface(sid))
        await asyncio.wait_for(snapshot_taken.wait(), timeout=5.0)
        # Manual /compact commits EPOCH via attach_writer_checked while the
        # pre-compaction load_surface snapshot is still in flight.
        post_epoch = _seed_events(
            [(2, [("c2", "read", "op_2", "post-epoch r2")])]
        )[3:-1]
        await store.attach_writer_checked(
            sid,
            lambda h: None,
            initial_events=[
                NewEvent(
                    EventType.COMPACTION,
                    2,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "folded"},
                ),
                *post_epoch,
            ],
        )
        idx_mid = reg.get(sid)
        assert idx_mid is None or all(
            r.head != "pre-compaction secret" for r in idx_mid.results
        )
        release.set()
        stale_events = await asyncio.wait_for(load_task, timeout=5.0)
        assert stale_events  # the in-flight read itself saw pre-EPOCH rows
        idx = reg.get(sid)
        assert idx is None or all(
            r.head != "pre-compaction secret" for r in idx.results
        )
        # Post-EPOCH events from the same batch must also survive in the index.
        surf = await store.load_surface(sid)
        msgs = _project(sid, surf, turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        assert out is msgs
        assert [m.content for m in out if m.role == "tool"] == ["post-epoch r2"]
    finally:
        release.set()
        if load_task is not None:
            await asyncio.gather(load_task, return_exceptions=True)
        await store.close()


async def test_e2e_loop_compaction_mid_turn_then_more_tools() -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_e2e_compact"
    store: EventStore = ProvenanceEventStore(InMemoryEventStore(), reg)
    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "read_big",
            "read big",
            {"type": "object", "properties": {"path": {"type": "string"}}},
            mode=ToolExecutionMode.PARALLEL,
        ),
        lambda arguments, ctx: (
            f"DATA:{arguments.get('path', '')}:" + "x" * 6000
        ),
    )
    cfg = LoopConfig(
        system_prompt="sys",
        context_window=8000,
        output_reserve=200,
        compaction_soft_ratio=0.3,
        compaction_soft_min_tokens=400,
        compaction_keep_recent_turns=2,
        compaction_keep_recent_steps=1,
        compaction_graceful_fallback=True,
        compaction_prompt="Summarize concisely.",
        tool_result_bytes=100_000,
    )
    compacted_turns: list[int] = []
    post_epoch_data_counts: list[int] = []

    class _Provider:
        def __init__(self) -> None:
            self.steps = 0
            self.compacted = False

        def _record_step(self, request: CandidateRequest) -> None:
            paired = pair_with_provenance(
                request.session_id, request.messages, registry=reg
            )
            _validate_all_protocols(paired)
            if self.compacted and request.turn == 2:
                post_epoch_data_counts.append(
                    sum(
                        1
                        for m in paired
                        if m.role == "tool"
                        and (m.content or "").startswith("DATA:")
                    )
                )

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            last = request.messages[-1].content or ""
            if "Summarize concisely." in last:
                self.compacted = True
                compacted_turns.append(request.turn)
                return ModelResponse(content="短摘要：早期输出已折叠。")
            self._record_step(request)
            self.steps += 1
            want_tools = (request.turn == 1 and self.steps <= 2) or (
                request.turn == 2 and self.steps <= 6
            )
            if want_tools:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(f"c{self.steps}", "read_big", '{"path":"f"}'),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    class _Delivery:
        async def deliver(self, message: Any) -> None:
            del message

    provider = _Provider()
    for turn in (1, 2):
        outcome = await AgentLoop().run(
            TurnContext(
                session_id=sid,
                input_id=f"in_{turn}",
                initial_input=f"turn {turn} " + "y" * 1500,
                config=cfg,
                store=store,
                provider=provider,
                tools=tools,
                delivery=_Delivery(),
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED
    surface = await store.load_surface(sid)
    assert surface[0].surface_op == SurfaceOp.EPOCH
    assert "retained_from_seq" in surface[0].payload
    assert 2 in compacted_turns
    # Steps in turn 2 after mid-turn partial compaction still see the retained
    # step's DATA: tool result plus the newly executed step's DATA: result.
    assert post_epoch_data_counts
    assert max(post_epoch_data_counts) >= 2


# 5. load_surface race + attach_writer_checked (Medium)
async def test_load_surface_concurrent_append_keeps_committed_results(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_race"
    raw = SQLiteEventStore(str(tmp_path / "race.db"))
    snapshot_taken = asyncio.Event()
    release = asyncio.Event()

    class _SlowSurfaceStore(EventStoreWrapper):
        async def load_surface(self, session_id: str) -> Any:
            events = await super().load_surface(session_id)
            snapshot_taken.set()
            await release.wait()
            return events

    store = ProvenanceEventStore(_SlowSurfaceStore(raw), reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        c1 = await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events([(1, [("c1", "read", "op_1", "r1")])]),
        )
        load_task = asyncio.create_task(store.load_surface(sid))
        await asyncio.wait_for(snapshot_taken.wait(), timeout=5.0)
        c2 = await store.append(
            sid,
            ep,
            c1[-1].seq + 1,
            _seed_events(
                [
                    (
                        2,
                        [
                            ("c2", "read", "op_2", "r2 concurrent"),
                            ("c2b", "read", "op_2b", None),
                        ],
                    )
                ]
            ),
        )
        release.set()
        snap = list(await asyncio.wait_for(load_task, timeout=5.0))
        full_surface = [*snap, *c2]
        idx = reg.get(sid)
        assert idx is not None and len(idx.results) == 2
        msgs = _project(sid, full_surface, turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        contents = [m.content for m in out if m.role == "tool"]
        assert "r1" in contents
        assert "r2 concurrent" in contents
    finally:
        await store.close()


async def test_attach_writer_checked_feeds_incrementally_and_evicts_on_epoch(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_attach"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "attach.db")), reg
    )
    try:
        await store.attach_writer(sid, force=True)
        surf = await store.load_surface(sid)
        assert surf == ()
        init = _seed_events([(1, [("c1", "read", None, "attached r1")])])[:6]
        await store.attach_writer_checked(
            sid, lambda h: None, initial_events=init
        )
        assert reg.get(sid) is not None
        ep, sq, _ = await store.attach_writer(sid)
        await store.append(
            sid,
            ep,
            sq + 1,
            [
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "c1",
                        "origin_turn": 1,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": "attached r1",
                            "name": "read",
                            "tool_call_id": "c1",
                        },
                        "outcome": {
                            "kind": "completed",
                            "content": "attached r1",
                        },
                    },
                )
            ],
        )
        msgs = _project(sid, await store.load_surface(sid), turn=2)
        await store.attach_writer_checked(
            sid,
            lambda h: None,
            initial_events=[
                NewEvent(
                    EventType.USER_MESSAGE,
                    2,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "in_2",
                        "message": {"role": "user", "content": "q2"},
                    },
                )
            ],
        )
        assert reg.get(sid) is not None
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
        ep, sq, _, _ = await store.attach_writer_checked(
            sid,
            lambda h: None,
            initial_events=[
                NewEvent(
                    EventType.COMPACTION,
                    2,
                    2,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "folded"},
                )
            ],
        )
        idx = reg.get(sid)
        assert idx is not None and idx.results == []
        # Subsequent appends in the same lease must still be indexed.
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events([(3, [("c3", "read", None, "post-bare-epoch r3")])]),
        )
        idx_after = reg.get(sid)
        assert idx_after is not None and len(idx_after.results) == 1
    finally:
        await store.close()


async def test_attach_session_writer_fast_path_and_approval_pending_guard(
    tmp_path: Path,
) -> None:
    from nextloop.events.summary import SessionSummary

    reg = ToolProvenanceRegistry()
    sid = "s_fast_attach"
    raw = SQLiteEventStore(str(tmp_path / "fast.db"))

    class _ApprovalPendingStore(EventStoreWrapper):
        async def attach_session_writer(
            self, session_id: str, *, input_id: str, content: str
        ) -> Any:
            from nextloop.events.summary import SessionAttach

            del session_id, input_id, content
            return SessionAttach(replayed=None, approval_pending=True)

    store = ProvenanceEventStore(raw, reg)
    guarded = ProvenanceEventStore(_ApprovalPendingStore(raw), reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid, ep, sq + 1, _seed_events([(1, [("c1", "read", "op_1", "r1")])])
        )
        attached = await store.attach_session_writer(
            sid, input_id="in_2", content="q2"
        )
        assert attached is not None and not attached.approval_pending
        idx = reg.get(sid)
        assert idx is not None and len(idx.results) == 1
        assert SessionSummary is not None
        # Approval-pending attach carries an empty surface stub; it must not
        # wipe the existing provenance index.
        pending = await guarded.attach_session_writer(
            sid, input_id="in_3", content="q3"
        )
        assert pending is not None and pending.approval_pending
        idx_after = reg.get(sid)
        assert idx_after is not None and len(idx_after.results) == 1
    finally:
        await store.close()


async def test_attach_session_writer_fast_path_after_evict_keeps_provenance(
    tmp_path: Path,
) -> None:
    """After turn-1 evict bumps generation, turn-2 fast attach must still seed."""
    reg = ToolProvenanceRegistry()
    sid = "s_fast_after_evict"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "fast_evict.db")), reg
    )
    try:
        a1 = await store.attach_session_writer(
            sid, input_id="in_1", content="q1"
        )
        assert a1 is not None
        ep, sq, _ = await store.attach_writer(sid)
        t1 = _seed_events(
            [
                (
                    1,
                    [
                        ("call_0", "read", "op_1", "t1 sync"),
                        ("call_1", "read", "op_1b", None),
                    ],
                )
            ]
        )[2:]
        await store.append(sid, ep, sq + 1, t1)
        a2 = await store.attach_session_writer(
            sid, input_id="in_2", content="q2"
        )
        assert a2 is not None
        ep, sq, _ = await store.attach_writer(sid)
        t2 = _seed_events(
            [
                (
                    2,
                    [
                        ("call_0", "read", "op_2", "t2 real"),
                        ("call_1", "read", "op_3", None),
                    ],
                )
            ]
        )[2:]
        await store.append(sid, ep, sq + 1, t2)
        # Scheduler releases prefix at turn end -> evict bumps generation.
        reg.evict(sid)
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            [
                NewEvent(
                    EventType.TOOL_RESULT,
                    2,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_1",
                        "operation_id": "op_3",
                        "origin_turn": 2,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": "t2 late recovered",
                            "name": "read",
                            "tool_call_id": "call_1",
                        },
                        "outcome": {
                            "kind": "completed",
                            "content": "t2 late recovered",
                        },
                    },
                ),
                NewEvent(
                    EventType.USER_MESSAGE,
                    2,
                    3,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "in_steer",
                        "message": {"role": "user", "content": "queued steer"},
                    },
                ),
            ],
        )
        # Turn 3 starts via fast attach without calling load_surface first.
        a3 = await store.attach_session_writer(
            sid, input_id="in_3", content="q3"
        )
        assert a3 is not None
        assert reg.get(sid) is not None
        msgs = _project(sid, a3.surface, turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        t1_block = [
            m.content
            for m in out[
                out.index(assistants[0]) + 1 : out.index(assistants[0]) + 3
            ]
        ]
        t2_block = [
            m.content
            for m in out[
                out.index(assistants[1]) + 1 : out.index(assistants[1]) + 3
            ]
        ]
        assert t1_block == ["t1 sync", INTERRUPTED_TOOL_RESULT]
        assert t2_block == ["t2 real", "t2 late recovered"]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_null_origin_metadata_does_not_crash_and_pairs_locally(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_null_origin"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "null_origin.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (
                    1,
                    [
                        ("c1", "read", None, None),
                        ("c2", "read", None, None),
                    ],
                )
            ]
        )
        evs.append(
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "c2",
                    "origin_turn": None,
                    "origin_step": None,
                    "message": {
                        "role": "tool",
                        "content": "result with null origin",
                        "name": "read",
                        "tool_call_id": "c2",
                    },
                    "outcome": {
                        "kind": "completed",
                        "content": "result with null origin",
                    },
                },
            )
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=2)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assert "result with null origin" in [
            m.content for m in out if m.role == "tool"
        ]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_missing_origin_or_message_only_call_id_falls_back_locally(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_missing_meta"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "missing_meta.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("c1", "read", None, None), ("c2", "read", None, None)]),
                (2, []),
            ]
        )
        # a) call_id only in message.tool_call_id; b) late recovery at (2,1)
        # without origin_turn/origin_step or operation_id.
        evs.extend(
            [
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "tool",
                            "content": "c2 message-only id result",
                            "name": "read",
                            "tool_call_id": "c2",
                        },
                        "outcome": {"kind": "completed", "content": "x"},
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    2,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "c1",
                        "message": {
                            "role": "tool",
                            "content": "c1 recovered without origin",
                            "name": "read",
                            "tool_call_id": "c1",
                        },
                        "outcome": {"kind": "completed", "content": "y"},
                    },
                ),
            ]
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        block = {
            m.tool_call_id: m.content
            for m in out[
                out.index(assistants[0]) + 1 : out.index(assistants[0]) + 3
            ]
        }
        assert block == {
            "c1": "c1 recovered without origin",
            "c2": "c2 message-only id result",
        }
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_text_retry_replaces_tool_call_step_without_shifting_coords(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_text_retry"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "retry.db")), reg
    )
    try:
        evs = _seed_events([(1, [("old_cid", "read", None, None)])])[:-1]
        # Retry in the same (turn=1, step=2) emits plain text only.
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                attempt=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "direct reply"},
                },
            )
        )
        evs.extend(
            _seed_events(
                [
                    (
                        2,
                        [
                            ("new_c1", "read", None, "new real output"),
                            ("new_c2", "read", None, None),
                        ],
                    )
                ]
            )
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        # nextloop projects both attempts at (1, 2); turn-2's real output must
        # never be misattributed to the superseded attempt's old_cid slot.
        assert len(assistants) == 2
        old_result = out[out.index(assistants[0]) + 1]
        assert old_result.content == INTERRUPTED_TOOL_RESULT
        a_pos = out.index(assistants[1])
        assert out[a_pos + 1].content == "new real output"
        assert out[a_pos + 1].tool_call_id == "new_c1"
        assert out[a_pos + 2].content == INTERRUPTED_TOOL_RESULT
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_bootstrap_few_shot_tool_calls_do_not_shift_coord_slots(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_bootstrap"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "bootstrap.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (
                    1,
                    [
                        ("real_c1", "read", None, None),
                        ("real_c2", "read", None, "real c2 body"),
                    ],
                )
            ]
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(
                system_prompt="sys",
                bootstrap_messages=(
                    Message(
                        role="assistant",
                        tool_calls=(ToolCall("fs_call", "read", "{}"),),
                    ),
                    Message(
                        role="tool",
                        tool_call_id="fs_call",
                        name="read",
                        content="few shot body",
                    ),
                ),
            ),
            tools=(),
            turn=2,
        )
        proj.seed(await store.load_surface(sid))
        msgs = proj.project(turn=2, step=1).request.messages
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assistants = [m for m in out if m.tool_calls]
        assert len(assistants) == 2
        fs_pos = out.index(assistants[0])
        assert out[fs_pos + 1].content == "few shot body"
        real_pos = out.index(assistants[1])
        # F* keeps adjacent real anchors first, then fills missing slots.
        assert out[real_pos + 1].content == "real c2 body"
        assert out[real_pos + 1].tool_call_id == "real_c2"
        assert out[real_pos + 2].content == INTERRUPTED_TOOL_RESULT
        assert out[real_pos + 2].tool_call_id == "real_c1"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


# 6. event_id quoted in body must not steal ownership + store wiring (P2)
async def test_event_id_in_later_tool_body_does_not_hijack_ownership(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_evt_hijack"
    raw = SQLiteEventStore(str(tmp_path / "hijack.db"))
    store = ProvenanceEventStore(raw, reg)
    try:
        evs = _seed_events(
            [
                (1, [("c1", "read", "op_1", "first file body")]),
                (
                    2,
                    [
                        (
                            "c2",
                            "read_tool_result",
                            "op_2",
                            '[call read_tool_result(event_id="EVT1", '
                            "offset=0)]\npage body",
                        )
                    ],
                ),
            ]
        )
        evs = [
            NewEvent(
                e.event_type,
                e.turn,
                e.step,
                surface_op=e.surface_op,
                payload=e.payload,
                event_id="EVT1"
                if e.event_type == EventType.TOOL_RESULT and e.turn == 1
                else e.event_id,
            )
            for e in evs
        ]
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        projected = list(_project(sid, await store.load_surface(sid), turn=3))
        # Suppose turn 1's tool message is absent (e.g. filtered by caller);
        # turn 2's output quotes EVT1 on line 1 but belongs to op_2 / c2.
        filtered = tuple(
            m
            for m in projected
            if not (m.role == "tool" and m.tool_call_id == "c1")
        )
        out = pair_with_provenance(sid, filtered, registry=reg)
        assistants = [m for m in out if m.role == "assistant" and m.tool_calls]
        after_t2 = out[out.index(assistants[1]) + 1]
        assert after_t2.tool_call_id == "c2"
        assert "page body" in after_t2.content
    finally:
        await store.close()


def test_build_ledger_store_wraps_provenance(tmp_path: Path) -> None:
    storage = build_ledger_store(tmp_path / "wired.db")
    assert isinstance(storage.store, ProvenanceEventStore)


# 7. Memory footprint + Vision single-pass pairing
async def test_index_stores_digest_instead_of_raw_content(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_mem"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "mem.db")), reg
    )
    big = "Z" * 200_000
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid, ep, sq + 1, _seed_events([(1, [("c1", "read", "op_1", big)])])
        )
        msgs = _project(sid, await store.load_surface(sid), turn=2)
        idx = reg.get(sid)
        assert idx is not None
        entry = idx.results[0]
        assert not hasattr(entry, "raw_content")
        raw_bytes = big.encode()
        assert entry.char_len == len(big)
        assert entry.str_hash == hash(big)
        assert entry.head == big[:96]
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
        # Folded stub still matches via header event_id.
        surf = await store.load_surface(sid)
        evt_id = next(
            e.event_id for e in surf if e.event_type == EventType.TOOL_RESULT
        )
        folded = _tool(
            "c1",
            "read",
            f"[Folded tool result: event_id={evt_id} tool=read "
            f"total_bytes={len(raw_bytes)}]\nZZZ",
        )
        folded_msgs = (msgs[0], msgs[1], msgs[2], folded)
        assert (
            pair_with_provenance(sid, folded_msgs, registry=reg) is folded_msgs
        )
    finally:
        await store.close()


async def test_vision_run_skips_pairing_without_images_and_pairs_before_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    orig = models_mod._with_paired_tool_responses

    def _spy(request: CandidateRequest, *, purpose: str = "request") -> Any:
        calls.append(purpose)
        return orig(request, purpose=purpose)

    monkeypatch.setattr(models_mod, "_with_paired_tool_responses", _spy)

    class _Inner:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(
                content="plain", finish_reason=FinishReason.STOP
            )

    img = tmp_path / "p.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    prompt = (
        f"look\n[Attachments]\n- image:att_1 (p.png, image/png, path={img})"
    )
    wire: list[list[dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        _validate_chat_strict(body["messages"])
        wire.append(body["messages"])
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"}
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    ) as client:
        vis = models_mod.VisionModelProvider(
            _Inner(),
            vision=True,
            protocol="openai",
            base_url="https://api.test/v1",
            api_key="k",
            model_id="gpt-v",
            http=client,
        )
        no_img_req = CandidateRequest(
            session_id="s_vis_noimg",
            turn=1,
            step=1,
            messages=(
                Message(role="user", content="hi"),
                _assistant(("c1", "read", "op_1")),
                _tool("c1", "read", "r1"),
            ),
            tools=(),
        )
        resp = await vis.complete(no_img_req, attempt=1, cancel=asyncio.Event())
        assert resp.content == "plain"
        assert calls == []

        img_req = CandidateRequest(
            session_id="s_vis_img",
            turn=2,
            step=1,
            messages=(
                Message(role="system", content="sys"),
                Message(role="user", content="earlier"),
                _assistant(("c1", "read", "op_1")),
                Message(role="user", content=prompt),
            ),
            tools=(),
        )
        resp2 = await vis.complete(img_req, attempt=1, cancel=asyncio.Event())
        assert resp2.content == "ok"
        assert calls == ["vision request"]
        sent = wire[0]
        assert isinstance(sent[-1]["content"], list)
        assert sent[-1]["role"] == "user"
        assert sent[3]["role"] == "tool"


# 8. Round-4 review: reused call_0 across attempts / bootstrap, partial
# EPOCH via attach_writer_checked, O(1) fingerprint, single turn-start seed.
async def test_reused_call_id_across_attempt_retry_never_steals_real_result(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_attempt_reuse"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "attempt_reuse.db")), reg
    )
    try:
        # T1 step 2 attempt 0 calls call_0 (no op_id); attempt 1 is text.
        evs = _seed_events([(1, [("call_0", "read", None, None)])])[:-1]
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                attempt=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "never mind"},
                },
            )
        )
        # T2 step 2 reuses call_0 and produces the real output.
        evs.extend(
            _seed_events([(2, [("call_0", "read", None, "b real body")])])
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 2
        t1_block = out[asst_pos[0] + 1]
        assert t1_block.content == INTERRUPTED_TOOL_RESULT
        t2_block = out[asst_pos[1] + 1]
        assert t2_block.content == "b real body"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_reused_bootstrap_call_id_never_steals_late_event_result(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_bootstrap_reuse"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "bootstrap_reuse.db")), reg
    )
    try:
        # T1 leaves call_0 unresolved; T2 executes and returns call_0's real
        # result late (after T1's assistant), so it is not adjacent to T1.
        evs = _seed_events(
            [
                (1, [("call_0", "read", None, None)]),
                (2, [("call_9", "read", None, "t2 other")]),
            ]
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "origin_turn": 1,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": "t1 late real body",
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {
                        "kind": "completed",
                        "content": "t1 late real body",
                    },
                },
            ),
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(
                system_prompt="sys",
                bootstrap_messages=(
                    Message(
                        role="assistant",
                        tool_calls=(ToolCall("call_0", "read", "{}"),),
                    ),
                    Message(
                        role="tool",
                        tool_call_id="call_0",
                        name="read",
                        content="bootstrap few-shot body",
                    ),
                ),
            ),
            tools=(),
            turn=3,
        )
        proj.seed(await store.load_surface(sid))
        msgs = proj.project(turn=3, step=1).request.messages
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 3
        boot_pos = asst_pos[0]
        assert out[boot_pos + 1].content == "bootstrap few-shot body"
        t1_pos = asst_pos[1]
        assert out[t1_pos + 1].content == "t1 late real body"
        t2_pos = asst_pos[2]
        assert out[t2_pos + 1].content == "t2 other"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_checked_partial_compaction_keeps_retained_ownership(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_checked_partial"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "checked_partial.db")), reg
    )
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [
                    (1, [("c_old", "read", None, "compacted old body")]),
                    (2, [("call_0", "read", None, None)]),
                ]
            ),
        )
        pre_surface = await store.load_surface(sid)
        retain_from = next(e.seq for e in pre_surface if e.turn == 2)
        # Commit partial compaction via attach_writer_checked (same path as
        # /compact), then keep executing in the same lease without load_surface.
        ep, sq, _, _ = await store.attach_writer_checked(
            sid,
            lambda h: None,
            initial_events=[
                NewEvent(
                    EventType.COMPACTION,
                    3,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={
                        "summary": "folded turn 1",
                        "retained_from_seq": retain_from,
                    },
                )
            ],
        )
        t3 = _seed_events([(3, [("call_0", "read", None, None)])])[:-1]
        late_results = [
            NewEvent(
                EventType.TOOL_RESULT,
                3,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "origin_turn": origin_turn,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": body,
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "completed", "content": body},
                },
            )
            for origin_turn, body in (
                (2, "retained turn-2 real body"),
                (3, "turn-3 real body"),
            )
        ]
        await store.append(sid, ep, sq + 1, [*t3, *late_results])
        # Project the post-compaction surface directly from committed events
        # (load_recovery is not provenance-wrapped, so the index is untouched).
        all_events = await store.load_recovery(sid)
        epoch_seq = sq
        surface = [e for e in all_events if retain_from <= e.seq < epoch_seq]
        epoch_ev = next(e for e in all_events if e.seq == epoch_seq)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=4,
        )
        proj.seed([epoch_ev, *surface])
        proj.feed([e for e in all_events if e.seq > epoch_seq])
        msgs = proj.project(turn=4, step=1).request.messages
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 2
        pos2, pos3 = asst_pos
        assert out[pos2 + 1].content == "retained turn-2 real body"
        assert out[pos3 + 1].content == "turn-3 real body"
    finally:
        await store.close()


async def test_resolve_uses_o1_str_fingerprint_without_re_encoding(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_fp_probe"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "fp_probe.db")), reg
    )
    encodes: list[int] = []

    class _ProbeStr(str):
        def encode(self, *args: Any, **kwargs: Any) -> bytes:
            encodes.append(1)
            return super().encode(*args, **kwargs)

    try:
        big = "payload-" + "x" * 40_000
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [(t, [("c1", "read", None, f"{big}-{t}")]) for t in range(1, 5)]
            ),
        )
        base = _project(sid, await store.load_surface(sid), turn=5)
        probed = tuple(
            Message(
                role=m.role,
                content=_ProbeStr(m.content) if m.role == "tool" else m.content,
                tool_calls=m.tool_calls,
                tool_call_id=m.tool_call_id,
                name=m.name,
            )
            for m in base
        )
        encodes.clear()
        for _ in range(5):
            assert pair_with_provenance(sid, probed, registry=reg) is probed
        assert encodes == []
    finally:
        await store.close()


async def test_attach_session_writer_reuses_prior_load_session_state_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_single_seed"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "single_seed.db")), reg
    )
    feeds: list[int] = []
    from nika.core.tool_provenance import _SessionToolIndex

    orig = _SessionToolIndex.feed

    def _spy(self: Any, events: Any) -> None:
        feeds.append(len(events))
        orig(self, events)

    monkeypatch.setattr(_SessionToolIndex, "feed", _spy)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid, ep, sq + 1, _seed_events([(1, [("c1", "read", "op_1", "r1")])])
        )
        # Scheduler's _session_has_open_turns calls load_session_state first.
        state = await store.load_session_state(sid)
        assert state is not None
        assert feeds == [len(state[1])]
        feeds.clear()
        attached = await store.attach_session_writer(
            sid, input_id="in_2", content="q2"
        )
        assert attached is not None
        # Only initial_committed (2 events) is fed, not the full surface again.
        assert feeds == [len(attached.initial_committed)]
        idx = reg.get(sid)
        assert idx is not None and len(idx.results) == 1
    finally:
        await store.close()


async def test_empty_call_id_late_result_falls_back_to_local_pairing(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_empty_cid_late"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "empty_cid_late.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("", "read", None, "t1 sync body")]),
                (2, [("", "read", None, None)]),
            ]
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "done"},
                },
            ),
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "",
                    "origin_turn": 2,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": "t2 late real body",
                        "name": "read",
                        "tool_call_id": "",
                    },
                    "outcome": {
                        "kind": "completed",
                        "content": "t2 late real body",
                    },
                },
            ),
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        bodies = [
            m.content
            for m in out
            if m.role == "tool" and m.content != INTERRUPTED_TOOL_RESULT
        ]
        assert bodies == ["t1 sync body", "t2 late real body"]
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert out[asst_pos[0] + 1].content == "t1 sync body"
        assert out[asst_pos[1] + 1].content == "t2 late real body"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


# 9. Round-5 review: bootstrap few-shot idempotency, multi-attempt retry slot
# consumption, and LRU seed-token cleanup.
async def test_bootstrap_same_content_few_shot_never_steals_or_oscillates(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_boot_osc"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "boot_osc.db")), reg
    )
    try:
        # T1: call_0 -> "ok" (identical to bootstrap few-shot output).
        # T2: call_0 interrupted; T3: user message, then late result "done".
        evs = _seed_events(
            [
                (1, [("call_0", "read", "op_1", "ok")]),
                (2, [("call_0", "read", "op_2", None)]),
                (3, []),
            ]
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.TOOL_RESULT,
                3,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_2",
                    "origin_turn": 2,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": "done",
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "completed", "content": "done"},
                },
            ),
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        boot = (
            Message(
                role="assistant",
                tool_calls=(ToolCall("call_0", "read", "{}"),),
            ),
            Message(
                role="tool",
                tool_call_id="call_0",
                name="read",
                content="ok",
            ),
        )
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=4,
        )
        proj.seed(await store.load_surface(sid))
        msgs = proj.project(turn=4, step=1).request.messages
        first = pair_with_provenance(sid, msgs, registry=reg)
        second = pair_with_provenance(sid, first, registry=reg)
        third = pair_with_provenance(sid, second, registry=reg)
        assert second is first
        assert third is first
        _validate_all_protocols(first)
        asst_pos = [i for i, m in enumerate(first) if m.tool_calls]
        assert len(asst_pos) == 3
        # Bootstrap keeps its own few-shot message object (index 1 in msgs).
        boot_block = first[asst_pos[0] + 1]
        assert boot_block is msgs[2]
        t1_block = first[asst_pos[1] + 1]
        t2_block = first[asst_pos[2] + 1]
        assert t1_block.content == "ok"
        assert t1_block is not boot_block
        assert t2_block.content == "done"
    finally:
        await store.close()


async def test_multi_attempt_visible_fifo_matches_replay_without_op(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_retry_latest"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "retry_latest.db")), reg
    )
    try:
        # Attempt 0 streamed malformed JSON tool call and broke before dispatch;
        # attempt 1 in the same step retried with valid args and executed.
        evs = _seed_events([(1, [("call_0", "read", None, None)])])[:-1]
        evs[5].payload["message"]["tool_calls"][0]["arguments"] = (
            '{"path":"bad.txt"}'
        )
        evs.extend(
            [
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    2,
                    attempt=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": "call_0",
                                    "name": "read",
                                    "arguments": '{"path":"README.md"}',
                                }
                            ],
                        },
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "origin_turn": 1,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": "README content",
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {
                            "kind": "completed",
                            "content": "README content",
                        },
                    },
                ),
                NewEvent(
                    EventType.TURN_END, 1, 2, payload={"status": "completed"}
                ),
            ]
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=2)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 2
        att0, att1 = out[asst_pos[0]], out[asst_pos[1]]
        assert att0.tool_calls[0].arguments == '{"path":"bad.txt"}'
        assert att1.tool_calls[0].arguments == '{"path":"README.md"}'
        # Visible attempts consume in surface FIFO order (same as recovery).
        assert out[asst_pos[0] + 1].content == "README content"
        assert out[asst_pos[1] + 1].content == INTERRUPTED_TOOL_RESULT
        assert pair_with_provenance(sid, out, registry=reg) is out
        reg.evict(sid)
        replay_msgs = _project(sid, await store.load_surface(sid), turn=2)
        replay_out = pair_with_provenance(sid, replay_msgs, registry=reg)
        assert replay_out == out
    finally:
        await store.close()


def test_lru_eviction_also_drops_seed_tokens() -> None:
    reg = ToolProvenanceRegistry(max_sessions=2)
    for i in range(5):
        sid = f"s_{i}"
        guard = reg.begin_load(sid)
        reg.end_load(sid, guard)
        reg.apply_load(sid, guard, [], high_water=0)
    assert set(reg._seeded) <= {"s_3", "s_4"}


async def test_tool_call_dispatch_pins_owner_attempt_without_operation_id(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_dispatch_pin"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "dispatch_pin.db")), reg
    )
    try:
        # Attempt 0 dispatched call_0 (TOOL_CALL recorded), then attempt 1
        # emitted a text-only or unexecuted retry before the late result landed.
        evs = _seed_events([(1, [("call_0", "read", None, None)])])[:-1]
        evs.append(
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            )
        )
        evs.extend(
            [
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    2,
                    attempt=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": "call_0",
                                    "name": "read",
                                    "arguments": '{"retry":1}',
                                }
                            ],
                        },
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "origin_turn": 1,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": "dispatched body",
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {
                            "kind": "completed",
                            "content": "dispatched body",
                        },
                    },
                ),
            ]
        )
        attached = await store.attach_session_writer(
            sid, input_id="in_1", content="q1"
        )
        assert attached is not None
        await store.append(sid, attached.epoch, attached.last_seq + 1, evs)
        # Project from live surface events without reseeding via load_surface
        # (which only returns APPEND/EPOCH rows, not TOOL_CALL dispatches).
        surf = [
            e
            for e in await store.load_recovery(sid)
            if e.surface_op == SurfaceOp.APPEND
        ]
        msgs = _project(sid, surf, turn=2)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert out[asst_pos[0] + 1].content == "dispatched body"
        assert out[asst_pos[1] + 1].content == INTERRUPTED_TOOL_RESULT
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


# 10. Round-6 review: identical low-entropy outputs idempotency, dual dispatch,
# empty-index bootstrap guard, and whitespace-only call_id normalization.
async def test_identical_outputs_out_of_order_late_is_strictly_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    reg = ToolProvenanceRegistry()
    sid = "s_same_ok"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "same_ok.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("call_0", "read", "op_1", "ok")]),
                (2, [("call_0", "read", "op_2", None)]),
                (3, [("call_0", "read", "op_3", "ok")]),
                (4, []),
            ]
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.TOOL_RESULT,
                4,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_2",
                    "origin_turn": 2,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": "ok",
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "completed", "content": "ok"},
                },
            ),
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=5)
        caplog.set_level(logging.WARNING)
        m1 = pair_with_provenance(sid, msgs, registry=reg)
        assert m1 is not msgs
        caplog.clear()
        m2 = pair_with_provenance(sid, m1, registry=reg)
        m3 = pair_with_provenance(sid, m2, registry=reg)
        assert m2 is m1
        assert m3 is m1
        req = CandidateRequest(
            session_id=sid, turn=5, step=1, messages=m1, tools=()
        )
        with pytest.MonkeyPatch.context() as mp:
            import nika.core.tool_provenance as tp_mod

            mp.setattr(tp_mod, "TOOL_PROVENANCE", reg)
            adapted = models_mod._with_paired_tool_responses(req)
        assert adapted is req
        assert caplog.records == []
        # Object-level ownership: T1, T2, T3 keep their own Message instances.
        src_tools = {
            id(m): idx for idx, m in enumerate(msgs) if m.role == "tool"
        }
        asst_pos = [i for i, m in enumerate(m1) if m.tool_calls]
        assert [src_tools[id(m1[p + 1])] for p in asst_pos] == [3, 11, 8]
    finally:
        await store.close()


async def test_dual_dispatched_attempts_same_step_do_not_swallow_results(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_dual_dispatch"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "dual_dispatch.db")), reg
    )
    try:
        attached = await store.attach_session_writer(
            sid, input_id="in_1", content="q1"
        )
        assert attached is not None
        att0 = _seed_events([(1, [("call_0", "read", None, None)])])[:-1]
        att0[5].payload["message"]["tool_calls"][0]["arguments"] = '{"a":0}'
        tc0 = NewEvent(
            EventType.TOOL_CALL,
            1,
            2,
            payload={
                "call_id": "call_0",
                "name": "read",
                "arguments": '{"a":0}',
                "resources": [],
            },
        )
        att1 = NewEvent(
            EventType.ASSISTANT_MESSAGE,
            1,
            2,
            attempt=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": "call_0",
                            "name": "read",
                            "arguments": '{"a":1}',
                        }
                    ],
                },
            },
        )
        tc1 = NewEvent(
            EventType.TOOL_CALL,
            1,
            2,
            payload={
                "call_id": "call_0",
                "name": "read",
                "arguments": '{"a":1}',
                "resources": [],
            },
        )
        results = [
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "origin_turn": 1,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": body,
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "completed", "content": body},
                },
            )
            for body in ("body A", "body B")
        ]
        await store.append(
            sid,
            attached.epoch,
            attached.last_seq + 1,
            [*att0, tc0, att1, tc1, *results],
        )
        surf = [
            e
            for e in await store.load_recovery(sid)
            if e.surface_op == SurfaceOp.APPEND
        ]
        msgs = _project(sid, surf, turn=2)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 2
        assert out[asst_pos[0]].tool_calls[0].arguments == '{"a":0}'
        assert out[asst_pos[0] + 1].content == "body A"
        assert out[asst_pos[1]].tool_calls[0].arguments == '{"a":1}'
        assert out[asst_pos[1] + 1].content == "body B"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_empty_index_after_full_epoch_does_not_bind_into_bootstrap(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_empty_epoch_boot"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "empty_epoch_boot.db")), reg
    )
    try:
        attached = await store.attach_session_writer(
            sid, input_id="in_1", content="q1"
        )
        assert attached is not None
        ep, sq = attached.epoch, attached.last_seq
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events([(1, [("call_0", "read", "op_1", None)])]),
        )
        # Full compaction wipes attempts; then a pre-EPOCH orphan result
        # arrives (indexed in results, but attempts is still empty).
        tail = await store.load_recovery(sid)
        await store.append(
            sid,
            ep,
            tail[-1].seq + 1,
            [
                NewEvent(
                    EventType.COMPACTION,
                    2,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "wiped"},
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    3,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "operation_id": "op_1",
                        "origin_turn": 1,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": "ok",
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": "ok"},
                    },
                ),
            ],
        )
        boot = (
            Message(
                role="assistant",
                tool_calls=(ToolCall("call_0", "read", "{}"),),
            ),
            Message(
                role="tool",
                tool_call_id="call_0",
                name="read",
                content="ok",
            ),
        )
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=4,
        )
        proj.seed(await store.load_surface(sid))
        raw = proj.project(turn=4, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        # Bootstrap few-shot tool message must stay the exact original object.
        assert out[2] is raw[2]
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


def test_whitespace_only_call_id_normalized_to_deterministic_placeholder() -> (
    None
):
    reg = ToolProvenanceRegistry()
    msgs = (
        Message(role="user", content="hi"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("   ", "read", "{}"),),
        ),
        Message(role="tool", tool_call_id=" ", name="read", content="ok"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("\t", "read", "{}"),),
        ),
    )
    out = pair_with_provenance("", msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 2
    cid0 = out[asst_pos[0]].tool_calls[0].call_id
    cid1 = out[asst_pos[1]].tool_calls[0].call_id
    assert cid0.strip() and cid1.strip() and cid0 != cid1
    assert out[asst_pos[0] + 1].content == "ok"
    assert out[asst_pos[0] + 1].tool_call_id == cid0
    assert out[asst_pos[1] + 1].content == INTERRUPTED_TOOL_RESULT
    assert out[asst_pos[1] + 1].tool_call_id == cid1
    assert pair_with_provenance("", out, registry=reg) is out


# 11. Round-7 review: concurrent load/notify double-feed, live vs replay
# attempt-consumption equivalence, and nameless tool message coord: binding.
async def test_concurrent_load_surface_and_notify_never_double_feeds(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_race_dbl"
    committed = asyncio.Event()
    resume = asyncio.Event()

    class _PauseAfterCommit(EventStoreWrapper):
        pause_next = False

        async def append(
            self,
            session_id: str,
            writer_epoch: int,
            expected_seq: int,
            events: Any,
        ) -> Any:
            out = await super().append(
                session_id, writer_epoch, expected_seq, events
            )
            if self.pause_next:
                self.pause_next = False
                committed.set()
                await resume.wait()
            return out

    raw = _PauseAfterCommit(SQLiteEventStore(str(tmp_path / "race_dbl.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid, ep, sq + 1, _seed_events([(1, [("c1", "read", None, "r1")])])
        )
        await store.load_surface(sid)
        t2 = _seed_events([(2, [("c2", "read", None, "r2")])])
        last_seq = (await store.load_recovery(sid))[-1].seq
        raw.pause_next = True
        write_task = asyncio.create_task(
            store.append(sid, ep, last_seq + 1, t2)
        )
        await asyncio.wait_for(committed.wait(), timeout=5.0)
        # Snapshot already contains turn 2, but notify_committed has not run.
        await store.load_surface(sid)
        resume.set()
        await asyncio.wait_for(write_task, timeout=5.0)
        idx = reg.get(sid)
        assert idx is not None
        assert len(idx._attempts) == 2
        assert len({s.seq for s in idx._attempts}) == 2
        assert len(idx.results) == 2
        assert len({r.seq for r in idx.results}) == 2
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        assert idx.resolve(msgs) is not None
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
    finally:
        resume.set()
        await store.close()


async def test_incremental_and_replay_attempt_pairing_are_identical(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_live_vs_replay"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "live_vs_replay.db")), reg
    )
    try:
        attached = await store.attach_session_writer(
            sid, input_id="in_1", content="q1"
        )
        assert attached is not None
        evs: list[NewEvent] = _seed_events(
            [(1, [("call_0", "read", None, None)])]
        )[:-1]
        evs[5].payload["message"]["tool_calls"][0]["arguments"] = '{"a":0}'
        evs.append(
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "name": "read",
                    "arguments": '{"a":0}',
                    "resources": [],
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                attempt=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": '{"a":1}',
                            }
                        ],
                    },
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "name": "read",
                    "arguments": '{"a":1}',
                    "resources": [],
                },
            )
        )
        for body in ("body A", "body B"):
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "origin_turn": 1,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
        await store.append(sid, attached.epoch, attached.last_seq + 1, evs)
        surf = [
            e
            for e in await store.load_recovery(sid)
            if e.surface_op == SurfaceOp.APPEND
        ]
        live_msgs = _project(sid, surf, turn=2)
        live_out = pair_with_provenance(sid, live_msgs, registry=reg)
        reg.evict(sid)
        replay_msgs = _project(sid, await store.load_surface(sid), turn=2)
        replay_out = pair_with_provenance(sid, replay_msgs, registry=reg)
        assert live_out == replay_out
        assert pair_with_provenance(sid, replay_out, registry=reg) is replay_out
        _validate_all_protocols(replay_out)
        asst_pos = [i for i, m in enumerate(replay_out) if m.tool_calls]
        assert replay_out[asst_pos[0] + 1].content == "body A"
        assert replay_out[asst_pos[1] + 1].content == "body B"
    finally:
        await store.close()


async def test_nameless_tool_messages_keep_disambiguated_coord_ownership(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_nameless_coord"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "nameless_coord.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("call_0", "read", None, None)]),
                (2, [("call_0", "read", None, None)]),
            ]
        )
        evs.insert(
            len(evs) - 1,
            NewEvent(
                EventType.USER_MESSAGE,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": "in_3",
                    "message": {"role": "user", "content": "q3"},
                },
            ),
        )
        for origin_turn, body in ((2, "r2"), (1, "r1")):
            evs.insert(
                len(evs) - 1,
                NewEvent(
                    EventType.TOOL_RESULT,
                    3,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "origin_turn": origin_turn,
                        "origin_step": 2,
                        "message": {
                            "role": "tool",
                            "content": body,
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                ),
            )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 2
        assert out[asst_pos[0] + 1].content == "r1"
        assert out[asst_pos[1] + 1].content == "r2"
        assert pair_with_provenance(sid, out, registry=reg) is out
    finally:
        await store.close()


async def test_concurrent_partial_epoch_attach_checked_never_double_feeds(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_race_epoch"
    committed = asyncio.Event()
    resume = asyncio.Event()

    class _PauseChecked(EventStoreWrapper):
        pause_next = False

        async def attach_writer_checked(
            self,
            session_id: str,
            check: Any,
            *,
            force: bool = False,
            initial_events: Any = (),
        ) -> Any:
            out = await super().attach_writer_checked(
                session_id,
                check,
                force=force,
                initial_events=initial_events,
            )
            if self.pause_next:
                self.pause_next = False
                committed.set()
                await resume.wait()
            return out

    raw = _PauseChecked(SQLiteEventStore(str(tmp_path / "race_epoch.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [
                    (1, [("c1", "read", None, "old")]),
                    (2, [("call_0", "read", None, "r2")]),
                ]
            ),
        )
        pre = await store.load_surface(sid)
        retain_from = next(e.seq for e in pre if e.turn == 2)
        raw.pause_next = True
        task = asyncio.create_task(
            store.attach_writer_checked(
                sid,
                lambda h: None,
                initial_events=[
                    NewEvent(
                        EventType.COMPACTION,
                        3,
                        1,
                        surface_op=SurfaceOp.EPOCH,
                        payload={
                            "summary": "folded t1",
                            "retained_from_seq": retain_from,
                        },
                    )
                ],
            )
        )
        await asyncio.wait_for(committed.wait(), timeout=5.0)
        # Snapshot is [EPOCH(N), *retained]; notify_committed has not run yet.
        await store.load_surface(sid)
        resume.set()
        await asyncio.wait_for(task, timeout=5.0)
        idx = reg.get(sid)
        assert idx is not None
        assert len(idx._attempts) == 1
        assert len(idx.results) == 1 and idx.results[0].head == "r2"
        msgs = _project(sid, await store.load_surface(sid), turn=4)
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
    finally:
        resume.set()
        await store.close()


# 12. Round-8 review: cold-session EPOCH during load_surface, and non-surface
# TOOL_BATCH_REJECTED committed while a surface-only snapshot is in flight.
async def test_cold_session_load_surface_during_epoch_keeps_snapshot(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_cold_epoch"
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _PauseLoad(EventStoreWrapper):
        pause_next = True

        async def load_surface(self, session_id: str) -> Any:
            if self.pause_next:
                self.pause_next = False
                entered.set()
                await resume.wait()
            return await super().load_surface(session_id)

    raw = _PauseLoad(SQLiteEventStore(str(tmp_path / "cold_epoch.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            ep,
            sq + 1,
            _seed_events(
                [
                    (1, [("c1", "read", None, "old")]),
                    (2, [("call_0", "read", None, "retained r2")]),
                ]
            ),
        )
        all_evs = await store.load_recovery(sid)
        retain_from = next(
            e.seq
            for e in all_evs
            if e.turn == 2 and e.surface_op != SurfaceOp.NONE
        )
        # Session is cold (never loaded into the registry).
        assert reg.get(sid) is None
        load_task = asyncio.create_task(store.load_surface(sid))
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        await store.attach_writer_checked(
            sid,
            lambda h: None,
            initial_events=[
                NewEvent(
                    EventType.COMPACTION,
                    3,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={
                        "summary": "folded t1",
                        "retained_from_seq": retain_from,
                    },
                )
            ],
        )
        resume.set()
        await asyncio.wait_for(load_task, timeout=5.0)
        idx = reg.get(sid)
        assert idx is not None, "post-EPOCH snapshot was discarded"
        assert len(idx._attempts) == 1
        assert len(idx.results) == 1 and idx.results[0].head == "retained r2"
        msgs = _project(sid, await store.load_surface(sid), turn=4)
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
    finally:
        resume.set()
        await store.close()


async def test_inflight_snapshot_does_not_miss_committed_batch_rejection(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_inflight_reject"
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _AppendOnlySurfaceStore(EventStoreWrapper):
        pause_next = True

        async def load_surface(self, session_id: str) -> Any:
            if self.pause_next:
                self.pause_next = False
                entered.set()
                await resume.wait()
            evs = await super().load_surface(session_id)
            return tuple(e for e in evs if e.surface_op != SurfaceOp.NONE)

    raw = _AppendOnlySurfaceStore(SQLiteEventStore(str(tmp_path / "rej.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid, ep, sq + 1, _seed_events([(1, [("c1", "read", None, "r1")])])
        )
        load_task = asyncio.create_task(store.load_surface(sid))
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        t2 = _seed_events([(2, [("call_0", "read", None, None)])])[:-1]
        rejected = [
            NewEvent(
                EventType.TOOL_BATCH_REJECTED,
                2,
                2,
                surface_op=SurfaceOp.NONE,
                payload={"issues": [], "executed": False},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={"message": {"role": "user", "content": "corrected"}},
            ),
        ]
        last_seq = (await store.load_recovery(sid))[-1].seq
        await store.append(sid, ep, last_seq + 1, [*t2, *rejected])
        resume.set()
        await asyncio.wait_for(load_task, timeout=5.0)
        idx = reg.get(sid)
        assert idx is not None
        assert [s.origin for s in idx._attempts] == [(1, 2)]
        # Real ProjectionState (which sees TOOL_BATCH_REJECTED) strips the
        # rejected attempt's tool_calls; provenance resolve must stay aligned.
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=3,
        )
        proj.seed(
            [
                e
                for e in await store.load_recovery(sid)
                if e.surface_op != SurfaceOp.NONE
                or e.event_type == EventType.TOOL_BATCH_REJECTED
            ]
        )
        msgs = proj.project(turn=3, step=1).request.messages
        assert idx.resolve(msgs) is not None
        assert pair_with_provenance(sid, msgs, registry=reg) is msgs
    finally:
        resume.set()
        await store.close()


# 13. Round-10 final review: unowned orphan whose content is itself
# INTERRUPTED_TOOL_RESULT must not permanently break strict idempotency.
@pytest.mark.parametrize("op_mode", ["with_op", "raw_origin"])
async def test_compacted_orphan_interrupted_body_is_strictly_idempotent(
    tmp_path: Path, op_mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    reg = ToolProvenanceRegistry()
    sid = f"s_orphan_interrupt_{op_mode}"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / f"orphan_{op_mode}.db")), reg
    )
    try:
        orphan_meta: dict[str, Any] = (
            {"operation_id": "op_1_0"}
            if op_mode == "with_op"
            else {"origin_turn": 1, "origin_step": 2}
        )
        evs = [
            NewEvent(
                EventType.COMPACTION,
                1,
                1,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "turn 1 compacted"},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                2,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": "in_2",
                    "message": {"role": "user", "content": "q2"},
                },
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_2_0",
                            }
                        ],
                    },
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    **orphan_meta,
                    "message": {
                        "role": "tool",
                        "content": INTERRUPTED_TOOL_RESULT,
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "skipped", "reason": "late"},
                },
            ),
        ]
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        caplog.set_level(logging.WARNING)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        assert [m.content for m in out if m.role == "tool"] == [
            INTERRUPTED_TOOL_RESULT
        ]
        caplog.clear()
        out2 = pair_with_provenance(sid, out, registry=reg)
        assert out2 is out
        req = CandidateRequest(
            session_id=sid, turn=3, step=1, messages=out, tools=()
        )
        import nika.core.tool_provenance as tp_mod

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(tp_mod, "TOOL_PROVENANCE", reg)
            adapted = models_mod._with_paired_tool_responses(req)
        assert adapted is req
        assert caplog.records == []
    finally:
        await store.close()


# 14. Round-11 review: rejected-step surface rebuild resilience, duplicate-key
# interrupted placeholders, anchored non-stealing, name-tolerant local fallback.
async def test_rejected_step_surface_rebuild_keeps_global_op_pairing(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_rej_rebuild"

    class _PureSurfaceStore(EventStoreWrapper):
        async def load_surface(self, session_id: str) -> Any:
            evs = await super().load_surface(session_id)
            return tuple(e for e in evs if e.surface_op != SurfaceOp.NONE)

    raw = _PureSurfaceStore(SQLiteEventStore(str(tmp_path / "rej_rebuild.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        reg.reset(sid)
        t1 = [
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_1",
                            }
                        ],
                    },
                },
            ),
            NewEvent(
                EventType.TOOL_BATCH_REJECTED,
                1,
                2,
                surface_op=SurfaceOp.NONE,
                payload={"issues": [], "executed": False},
            ),
        ]
        await store.append(sid, ep, sq + 1, t1)
        # Surface-only rebuild must not clobber the richer live index.
        await store.load_surface(sid)
        idx = reg.get(sid)
        assert idx is not None and idx._attempts == []
        t2 = _seed_events([(2, [("call_0", "read", "op_2", None)])])
        ep, sq, _ = await store.attach_writer(sid)
        last_seq = (await store.load_recovery(sid))[-1].seq
        await store.append(sid, ep, last_seq + 1, t2)
        late = NewEvent(
            EventType.TOOL_RESULT,
            3,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": "call_0",
                "operation_id": "op_2",
                "origin_turn": 2,
                "origin_step": 2,
                "message": {
                    "role": "tool",
                    "content": "t2 real body",
                    "name": "read",
                    "tool_call_id": "call_0",
                },
                "outcome": {"kind": "completed", "content": "t2 real body"},
            },
        )
        await store.append(sid, ep, last_seq + len(t2) + 1, [late])

        async def _project_full() -> tuple[Message, ...]:
            proj = ProjectionState(
                session_id=sid,
                config=LoopConfig(system_prompt="sys"),
                tools=(),
                turn=4,
            )
            proj.seed(
                [
                    e
                    for e in await store.load_recovery(sid)
                    if e.surface_op != SurfaceOp.NONE
                    or e.event_type == EventType.TOOL_BATCH_REJECTED
                ]
            )
            return proj.project(turn=4, step=1).request.messages

        msgs = await _project_full()
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 1
        assert out[asst_pos[0] + 1].content == "t2 real body"

        # Cold start with only the lossy surface snapshot: rejected step is in
        # _attempts, but global op: pairing for T2 must still work.
        reg.evict(sid)
        await store.load_surface(sid)
        cold_idx = reg.get(sid)
        assert cold_idx is not None and len(cold_idx._attempts) == 2
        cold_msgs = await _project_full()
        resolved = cold_idx.resolve(cold_msgs)
        assert resolved is not None
        assert "op:op_2" in resolved.owners.values()
        cold_out = pair_with_provenance(sid, cold_msgs, registry=reg)
        _validate_all_protocols(cold_out)
        cold_pos = [i for i, m in enumerate(cold_out) if m.tool_calls]
        assert len(cold_pos) == 1
        assert cold_out[cold_pos[0] + 1].content == "t2 real body"
    finally:
        await store.close()


async def test_duplicate_op_empty_cid_interrupted_placeholder_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    reg = ToolProvenanceRegistry()
    sid = "s_dup_op_empty"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "dup_op_empty.db")), reg
    )
    try:
        evs = [
            _assistant(("c1", "read", "op_1")),
        ]
        del evs
        events = _seed_events(
            [
                (1, [("c1", "read", "op_1", "ok")]),
                (2, [("", "read", "op_2", None)]),
            ]
        )
        # Duplicate op_1 entry carrying INTERRUPTED_TOOL_RESULT with empty cid.
        events.insert(
            len(events) - 1,
            NewEvent(
                EventType.TOOL_RESULT,
                2,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "",
                    "operation_id": "op_1",
                    "origin_turn": 1,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": INTERRUPTED_TOOL_RESULT,
                        "name": "read",
                        "tool_call_id": "",
                    },
                    "outcome": {
                        "kind": "skipped",
                        "content": INTERRUPTED_TOOL_RESULT,
                    },
                },
            ),
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, events)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        caplog.set_level(logging.WARNING)
        out = pair_with_provenance(sid, msgs, registry=reg)
        _validate_all_protocols(out)
        caplog.clear()
        out2 = pair_with_provenance(sid, out, registry=reg)
        out3 = pair_with_provenance(sid, out2, registry=reg)
        assert out2 is out
        assert out3 is out
        assert caplog.records == []
        bodies = [m.content for m in out if m.role == "tool"]
        assert bodies == ["ok", INTERRUPTED_TOOL_RESULT]
    finally:
        await store.close()


async def test_anchored_placeholder_never_steals_later_same_text_entry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    reg = ToolProvenanceRegistry()
    sid = "s_anchor_steal"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "anchor_steal.db")), reg
    )
    try:
        evs = _seed_events(
            [
                (1, [("call_0", "read", "op_1", None)]),
                (2, [("call_0", "read", "op_2", INTERRUPTED_TOOL_RESULT)]),
            ]
        )
        ep, sq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, ep, sq + 1, evs)
        msgs = _project(sid, await store.load_surface(sid), turn=3)
        caplog.set_level(logging.WARNING)
        out = pair_with_provenance(sid, msgs, registry=reg)
        caplog.clear()
        out2 = pair_with_provenance(sid, out, registry=reg)
        assert out2 is out
        assert caplog.records == []
    finally:
        await store.close()


def test_local_fallback_tolerates_tool_name_mismatch_on_unique_call_id() -> (
    None
):
    reg = ToolProvenanceRegistry()
    msgs = (
        Message(role="user", content="q1"),
        _assistant(("call_0", "read", "op_1")),
        Message(role="user", content="q2"),
        _assistant(("call_1", "read", "op_2")),
        _tool("call_1", "read", "sync r2"),
        _tool("call_0", "ReadFile", "late r1"),
    )
    out = pair_with_provenance("", msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert out[asst_pos[0] + 1].content == "late r1"
    assert out[asst_pos[1] + 1].content == "sync r2"
    assert pair_with_provenance("", out, registry=reg) is out


# 15. Round-12 review: no-op rejected/bootstrap coord alignment, case-normalized
# tool names, and self-healing live index on richer snapshots.
@pytest.mark.parametrize("boot_mode", ["no_boot", "boot"])
async def test_noop_rejected_middle_turn_never_drops_healthy_results(
    tmp_path: Path, boot_mode: str
) -> None:
    reg = ToolProvenanceRegistry()
    sid = f"s_noop_rej_mid_{boot_mode}"
    mem_store = InMemoryEventStore()
    store = ProvenanceEventStore(mem_store, reg)
    evs: list[NewEvent] = []
    for t, body in ((1, "R1"), (2, ""), (3, "R3")):
        evs.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in_{t}",
                    "message": {"role": "user", "content": f"q{t}"},
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": f'{{"p":"f{t}"}}',
                            }
                        ],
                    },
                },
            )
        )
        if t == 2:
            evs.append(
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    t,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                )
            )
        else:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    # Seed from a surface snapshot lacking the non-surface rejection.
    reg.reset(sid).feed(
        [e for e in committed if e.surface_op != SurfaceOp.NONE]
    )
    boot: tuple[Message, ...] = ()
    if boot_mode == "boot":
        boot = (
            Message(
                role="assistant",
                tool_calls=(ToolCall("call_0", "read", '{"p":"f0"}'),),
            ),
            Message(
                role="tool",
                tool_call_id="call_0",
                name="read",
                content="few shot body",
            ),
        )
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=4,
    )
    proj.seed(committed)
    msgs = proj.project(turn=4, step=1).request.messages
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    bodies = [m.content for m in out if m.role == "tool"]
    want = (["few shot body"] if boot else []) + ["R1", "R3"]
    assert bodies == want
    assert pair_with_provenance(sid, out, registry=reg) is out


async def test_noop_case_normalized_tool_name_keeps_adjacent_result(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_case_name"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    for t, call_name, res_name, body in (
        (1, "Read", "read", "R1"),
        (2, "read", "read", None),
    ):
        evs.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in_{t}",
                    "message": {"role": "user", "content": f"q{t}"},
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": call_name,
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            )
        )
        if body is not None:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": res_name,
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    msgs = _project(sid, await store.load_surface(sid), turn=3)
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert out[asst_pos[0] + 1].content == "R1"
    assert out[asst_pos[1] + 1].content == INTERRUPTED_TOOL_RESULT
    assert pair_with_provenance(sid, out, registry=reg) is out


async def test_live_index_self_heals_when_richer_snapshot_arrives(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_self_heal"
    include_rejected = False

    class _ToggleSurfaceStore(EventStoreWrapper):
        async def load_surface(self, session_id: str) -> Any:
            evs = await super().load_surface(session_id)
            if include_rejected:
                return evs
            return tuple(e for e in evs if e.surface_op != SurfaceOp.NONE)

    raw = _ToggleSurfaceStore(SQLiteEventStore(str(tmp_path / "heal.db")))
    store = ProvenanceEventStore(raw, reg)
    try:
        ep, sq, _ = await store.attach_writer(sid, force=True)
        evs = _seed_events([(1, [("call_0", "read", "op_1", None)])])[:-1]
        evs.extend(
            [
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    1,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                ),
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    3,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {"role": "user", "content": "correct args"}
                    },
                ),
            ]
        )
        await store.append(sid, ep, sq + 1, evs)
        await store.load_surface(sid)
        idx = reg.get(sid)
        assert idx is not None and len(idx._attempts) == 1
        prev_seq = idx.last_seq
        include_rejected = True
        await store.load_surface(sid)
        idx_after = reg.get(sid)
        assert idx_after is not None and idx_after.last_seq == prev_seq
        assert idx_after._attempts == []
        assert (1, 2) in idx_after._rejected
    finally:
        await store.close()


async def test_extra_projected_attempt_block_never_skips_first_event_turn(
    tmp_path: Path,
) -> None:
    """blocks > attempts (unindexed attempt 0) must not treat T1 as bootstrap."""
    reg = ToolProvenanceRegistry()
    sid = "s_extra_block"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = _seed_events(
        [
            (1, [("call_0", "read", None, "R1")]),
            (2, [("call_0", "read", None, None)]),
        ]
    )[:-1]
    # Attempt 1 of T2 is a pure-text retry; T3 has its own result.
    evs.append(
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            2,
            2,
            attempt=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "plain reply"},
            },
        )
    )
    evs.extend(_seed_events([(3, [("call_0", "read", None, "R3")])]))
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    msgs = _project(sid, await store.load_surface(sid), turn=4)
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    bodies = [m.content for m in out if m.role == "tool"]
    assert bodies == ["R1", INTERRUPTED_TOOL_RESULT, "R3"]
    assert pair_with_provenance(sid, out, registry=reg) is out


# 16. Round-13 review: bootstrap sharing later output text, O(N*W) alignment
# budget on 2000 blocks, and casefold tool names in storeless fallback.
async def test_bootstrap_same_text_as_later_turn_never_steals_first_turn(
    tmp_path: Path,
) -> None:
    del tmp_path
    reg = ToolProvenanceRegistry()
    sid = "s_boot_late_ok"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    for t, body in ((1, "R1"), (2, None), (3, None), (4, "ok")):
        evs.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in_{t}",
                    "message": {"role": "user", "content": f"q{t}"},
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            )
        )
        if body is None:
            evs.append(
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    t,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                )
            )
        else:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    reg.reset(sid).feed(
        [e for e in committed if e.surface_op != SurfaceOp.NONE]
    )
    boot = (
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="tool", tool_call_id="call_0", name="read", content="ok"),
    )
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=5,
    )
    proj.seed(committed)
    msgs = proj.project(turn=5, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(msgs) is not None
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    assert out[2] is msgs[2], "bootstrap few-shot tool message was replaced"
    bodies = [m.content for m in out if m.role == "tool"]
    assert bodies == ["ok", "R1", "ok"]
    assert pair_with_provenance(sid, out, registry=reg) is out


async def test_pairing_2000_misaligned_blocks_bounded_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import nika.core.tool_provenance as tp_mod

    reg = ToolProvenanceRegistry()
    sid = "s_2000"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    msgs: list[Message] = [Message(role="system", content="sys")]
    evs: list[NewEvent] = []
    n_turns = 2000
    for t in range(1, n_turns + 1):
        rejected = t % 7 == 0
        body = f"res-{t}"
        msgs.append(Message(role="user", content=f"q{t}"))
        if not rejected:
            msgs.append(
                Message(
                    role="assistant",
                    tool_calls=(
                        ToolCall(
                            "call_0",
                            "read",
                            f'{{"t":{t}}}',
                            operation_id=f"op_{t}",
                        ),
                    ),
                )
            )
            msgs.append(
                Message(
                    role="tool",
                    tool_call_id="call_0",
                    name="read",
                    content=body,
                )
            )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": f'{{"t":{t}}}',
                                "operation_id": f"op_{t}",
                            }
                        ],
                    },
                },
            )
        )
        if not rejected:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "operation_id": f"op_{t}",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    await store.load_surface(sid)
    calls = {"matches": 0, "align": 0}
    orig_matches = tp_mod._SessionToolIndex._attempt_matches
    orig_align = tp_mod._SessionToolIndex._align

    def _count_matches(calls_tc: Any, step: Any) -> bool:
        calls["matches"] += 1
        return orig_matches(calls_tc, step)

    def _count_align(self: Any, m: Any, *args: Any, **kwargs: Any) -> Any:
        calls["align"] += 1
        return orig_align(self, m, *args, **kwargs)

    monkeypatch.setattr(
        tp_mod._SessionToolIndex,
        "_attempt_matches",
        staticmethod(_count_matches),
    )
    monkeypatch.setattr(tp_mod._SessionToolIndex, "_align", _count_align)
    wire = tuple(msgs)
    runs: list[float] = []
    first_align = first_matches = 0
    for i in range(3):
        calls["align"] = calls["matches"] = 0
        t0 = time.perf_counter()
        out = pair_with_provenance(sid, wire, registry=reg)
        runs.append(time.perf_counter() - t0)
        if i == 0:
            first_align, first_matches = calls["align"], calls["matches"]
    # Best-of-3: the call is pure/idempotent (~10ms local). A quadratic
    # re-match regression costs 100ms+, so the 50ms bound keeps its teeth.
    assert out is wire
    assert first_align == 1
    assert first_matches <= n_turns * 40
    assert min(runs) < 0.05, f"took {min(runs):.3f}s, matches={first_matches}"


def test_storeless_casefold_tool_name_keeps_adjacent_result() -> None:
    reg = ToolProvenanceRegistry()
    msgs = (
        Message(role="user", content="q1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "Read", "{}"),),
        ),
        Message(role="tool", tool_call_id="call_0", name="read", content="R1"),
        Message(role="user", content="q2"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
    )
    out = pair_with_provenance("", msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert out[asst_pos[0] + 1].content == "R1"
    assert out[asst_pos[1] + 1].content == INTERRUPTED_TOOL_RESULT
    assert pair_with_provenance("", out, registry=reg) is out


# 17. Round-14 review: prefix must not swallow real turns, _fast_align only on
# exact prefix length, local resync past >W rejected steps, O(1) coord buckets.
async def test_bootstrap_then_out_of_order_late_results_resolve_indexed() -> (
    None
):
    reg = ToolProvenanceRegistry()
    sid = "s_boot_ooo"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    for t, body in ((1, "R1"), (2, None), (3, None)):
        evs.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in_{t}",
                    "message": {"role": "user", "content": f"q{t}"},
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            )
        )
        if body is not None:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    evs.append(
        NewEvent(
            EventType.USER_MESSAGE,
            4,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": "in_4",
                "message": {"role": "user", "content": "q4"},
            },
        )
    )
    for origin_turn, body in ((3, "R3"), (2, "R2")):
        evs.append(
            NewEvent(
                EventType.TOOL_RESULT,
                4,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    "origin_turn": origin_turn,
                    "origin_step": 2,
                    "message": {
                        "role": "tool",
                        "content": body,
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "completed", "content": body},
                },
            )
        )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    boot = (
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(
            role="tool", tool_call_id="call_0", name="read", content="boot"
        ),
    )
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=5,
    )
    proj.seed(await store.load_surface(sid))
    msgs = proj.project(turn=5, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(msgs) is not None
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert [out[p + 1].content for p in asst_pos] == ["boot", "R1", "R2", "R3"]
    assert pair_with_provenance(sid, out, registry=reg) is out


async def test_fast_align_never_skips_middle_rejected_block() -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_mid_rej"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    for t in (1, 2, 3):
        evs.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in_{t}",
                    "message": {"role": "user", "content": f"q{t}"},
                },
            )
        )
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            )
        )
    evs.insert(
        6,
        NewEvent(
            EventType.TOOL_BATCH_REJECTED,
            2,
            2,
            surface_op=SurfaceOp.NONE,
            payload={"issues": [], "executed": False},
        ),
    )
    evs.append(
        NewEvent(
            EventType.TOOL_RESULT,
            3,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": "call_0",
                "message": {
                    "role": "tool",
                    "content": "R3",
                    "name": "read",
                    "tool_call_id": "call_0",
                },
                "outcome": {"kind": "completed", "content": "R3"},
            },
        )
    )
    evs.append(
        NewEvent(
            EventType.TOOL_RESULT,
            4,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": "call_0",
                "origin_turn": 1,
                "origin_step": 2,
                "message": {
                    "role": "tool",
                    "content": "R1",
                    "name": "read",
                    "tool_call_id": "call_0",
                },
                "outcome": {"kind": "completed", "content": "R1"},
            },
        )
    )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    reg.reset(sid)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    # Live index saw the rejection (attempts=[T1,T3]); surface-only projection
    # kept T2's tool_calls (blocks=[T1,T2,T3]).
    live = reg.get(sid)
    assert live is not None and len(live._attempts) == 2
    proj = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=(), turn=5
    )
    proj.seed([e for e in committed if e.surface_op != SurfaceOp.NONE])
    msgs = proj.project(turn=5, step=1).request.messages
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 3
    assert [out[p + 1].content for p in asst_pos] == [
        "R1",
        INTERRUPTED_TOOL_RESULT,
        "R3",
    ]


async def test_seventeen_leading_rejected_coord_steps_resynchronize() -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_17_rej"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    for t in range(1, 20):
        name = "bash" if t <= 17 else "read"
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": name,
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            )
        )
        if t <= 17:
            evs.append(
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    t,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                )
            )
        else:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": f"R{t}",
                            "name": name,
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": f"R{t}"},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    reg.reset(sid).feed(
        [e for e in committed if e.surface_op != SurfaceOp.NONE]
    )
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys"),
        tools=(),
        turn=20,
    )
    proj.seed(committed)
    msgs = proj.project(turn=20, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(msgs) is not None
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert [out[p + 1].content for p in asst_pos] == ["R18", "R19"]
    assert pair_with_provenance(sid, out, registry=reg) is out


async def test_pairing_2000_noop_half_interrupted_bounded_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import nika.core.tool_provenance as tp_mod

    reg = ToolProvenanceRegistry()
    sid = "s_2000_noop"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs: list[NewEvent] = []
    n_turns = 2000
    for t in range(1, n_turns + 1):
        rejected = t % 3 == 0
        sync = t % 2 == 0 and not rejected
        body = f"res-{t}"
        evs.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                t,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": f'{{"t":{t}}}',
                            }
                        ],
                    },
                },
            )
        )
        if sync:
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    t,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "call_0",
                        "message": {
                            "role": "tool",
                            "content": body,
                            "name": "read",
                            "tool_call_id": "call_0",
                        },
                        "outcome": {"kind": "completed", "content": body},
                    },
                )
            )
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    reg.reset(sid).feed(
        [e for e in committed if e.surface_op != SurfaceOp.NONE]
    )
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys"),
        tools=(),
        turn=2001,
    )
    proj.seed(committed)
    raw = proj.project(turn=2001, step=1).request.messages
    first = pair_with_provenance(sid, raw, registry=reg)
    calls = {"matches": 0}
    orig_matches = tp_mod._matches_event

    def _count_matches(m: Any, p: Any) -> bool:
        calls["matches"] += 1
        return orig_matches(m, p)

    monkeypatch.setattr(tp_mod, "_matches_event", _count_matches)
    runs: list[float] = []
    first_matches = 0
    for i in range(3):
        calls["matches"] = 0
        t0 = time.perf_counter()
        second = pair_with_provenance(sid, first, registry=reg)
        runs.append(time.perf_counter() - t0)
        if i == 0:
            first_matches = calls["matches"]
    # Best-of-3 (~9ms local); the structural match budget above already pins
    # the algorithm, the timing bound catches anything 5x slower.
    assert second is first
    assert first_matches <= n_turns * 20
    assert min(runs) < 0.05, f"took {min(runs):.3f}s, matches={first_matches}"


# ---------------------------------------------------------------------------
# 18. Round-15 review: conversational bootstrap (with user), prefix_end base,
# and leading rejected block vs non-adjacent late result.
# ---------------------------------------------------------------------------


def _r15_user(t: int, text: str) -> NewEvent:
    return NewEvent(
        EventType.USER_MESSAGE,
        t,
        1,
        surface_op=SurfaceOp.APPEND,
        payload={
            "input_id": f"in_{t}",
            "message": {"role": "user", "content": text},
        },
    )


def _r15_asst(t: int, cid: str = "call_0", op: str = "") -> NewEvent:
    call: dict[str, str] = {"call_id": cid, "name": "read", "arguments": "{}"}
    if op:
        call["operation_id"] = op
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        t,
        2,
        surface_op=SurfaceOp.APPEND,
        payload={
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [call],
            },
        },
    )


def _r15_res(
    t: int,
    body: str,
    *,
    ot: int | None = None,
    cid: str = "call_0",
    op: str = "",
) -> NewEvent:
    payload: dict[str, Any] = {
        "call_id": cid,
        "message": {
            "role": "tool",
            "content": body,
            "name": "read",
            "tool_call_id": cid,
        },
        "outcome": {"kind": "completed", "content": body},
    }
    if op:
        payload["operation_id"] = op
    if ot is not None:
        payload["origin_turn"] = ot
        payload["origin_step"] = 2
    return NewEvent(
        EventType.TOOL_RESULT,
        t,
        2,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
    )


@pytest.mark.parametrize("op_mode", ["no_op", "with_op"])
@pytest.mark.parametrize("boot_mode", ["unregistered", "registered"])
async def test_conversational_bootstrap_same_text_keeps_first_turn_result(
    op_mode: str, boot_mode: str
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_r15_conv_ok"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    op1, op2 = ("op_1", "op_2") if op_mode == "with_op" else ("", "")
    boot = (
        Message(role="user", content="demo"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="tool", tool_call_id="call_0", name="read", content="ok"),
    )
    evs = [
        _r15_user(1, "q1"),
        _r15_asst(1, op=op1),
        _r15_res(1, "ok", op=op1),
        _r15_user(2, "q2"),
        _r15_asst(2, op=op2),
        _r15_res(2, "R2", op=op2),
    ]
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    await store.load_surface(sid)
    if boot_mode == "registered":
        reg.set_bootstrap(sid, boot)
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=3,
    )
    proj.seed(await store.load_recovery(sid))
    raw = proj.project(turn=3, step=1).request.messages
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    assert out[3] is raw[3], "bootstrap 'ok' tool must stay untouched"
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 3
    assert [out[p + 1].content for p in asst_pos] == ["ok", "ok", "R2"]


async def test_conv_bootstrap_late_prefix_end_matches_skipped_base() -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_r15_conv_late"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    boot = (
        Message(role="user", content="demo"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_demo", "read", "{}"),),
        ),
        Message(
            role="tool", tool_call_id="call_demo", name="read", content="ok"
        ),
    )
    evs = [
        _r15_user(1, "q1"),
        _r15_asst(1, cid="call_1"),
        _r15_user(2, "q2"),
        _r15_asst(2, cid="call_2"),
        _r15_res(2, "done", cid="call_2"),
        _r15_res(3, "ok", ot=1, cid="call_1"),
    ]
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    await store.load_surface(sid)
    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=4,
    )
    proj.seed(await store.load_recovery(sid))
    raw = proj.project(turn=4, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None
    resolved = idx.resolve(raw)
    assert resolved is not None and resolved.prefix_end == 4
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    assert out[3] is raw[3]
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert [out[p + 1].content for p in asst_pos] == ["ok", "ok", "done"]


async def test_late_result_never_binds_to_leading_rejected_block() -> None:
    reg = ToolProvenanceRegistry()
    sid = "s_r15_lead_rej_late"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    evs = [
        _r15_user(1, "q1"),
        _r15_asst(1),
        NewEvent(
            EventType.TOOL_BATCH_REJECTED,
            1,
            2,
            surface_op=SurfaceOp.NONE,
            payload={"issues": [], "executed": False},
        ),
        _r15_user(2, "q2"),
        _r15_asst(2),
        _r15_user(3, "q3"),
        _r15_asst(3),
        _r15_res(3, "R3"),
        _r15_res(4, "R2", ot=2),
    ]
    ep, sq, _ = await store.attach_writer(sid, force=True)
    await store.append(sid, ep, sq + 1, evs)
    committed = await store.load_recovery(sid)
    await store.load_surface(sid)
    live = reg.get(sid)
    assert live is not None and len(live._attempts) == 2
    # Surface projection missed the non-surface rejection and kept T1's block.
    proj = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=(), turn=5
    )
    proj.seed([e for e in committed if e.surface_op != SurfaceOp.NONE])
    raw = proj.project(turn=5, step=1).request.messages
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 3
    assert [out[p + 1].content for p in asst_pos] == [
        INTERRUPTED_TOOL_RESULT,
        "R2",
        "R3",
    ]


# ---------------------------------------------------------------------------
# 19. Round-16 review: Ledger mid-turn compaction + pending INPUT_ACCEPTED
# sharing text with committed user messages.
# ---------------------------------------------------------------------------


class _R16Writer:
    def __init__(
        self, store: ProvenanceEventStore, sid: str, ep: int, seq: int
    ) -> None:
        self.store = store
        self.sid = sid
        self.ep = ep
        self.seq = seq

    async def commit(self, evs: Sequence[NewEvent | Event]) -> None:
        drafts = [
            e
            if isinstance(e, NewEvent)
            else NewEvent(
                e.event_type,
                e.turn,
                e.step,
                surface_op=e.surface_op,
                payload=e.payload,
            )
            for e in evs
        ]
        committed = await self.store.append(self.sid, self.ep, self.seq, drafts)
        self.seq += len(committed)


async def test_midturn_ledger_compaction_keeps_step_results_aligned() -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.project import compaction_events
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = "s_r16_ledger_compact"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    commit = writer.commit

    def asst_step(step: int) -> NewEvent:
        op = f"op_1_{step}"
        args = f'{{"step":{step}}}'
        return NewEvent(
            EventType.ASSISTANT_MESSAGE,
            1,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": "call_0",
                            "name": "read",
                            "arguments": args,
                            "operation_id": op,
                        }
                    ],
                },
            },
        )

    await commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "in1"}),
            _r15_user(1, "do a long task"),
        ]
    )
    for s in range(1, 9):
        tc = ToolCall(
            "call_0", "read", f'{{"step":{s}}}', operation_id=f"op_1_{s}"
        )
        await commit(
            [
                NewEvent(EventType.STEP_START, 1, s),
                asst_step(s),
                outcome_event(
                    tc, Completed(f"result of step {s}"), turn=1, step=s
                ),
            ]
        )
    surface = list(await store.load_surface(sid))
    cut_seq = next(
        e.seq
        for e in surface
        if e.event_type == EventType.ASSISTANT_MESSAGE and e.step == 5
    )
    await commit(
        list(
            compaction_events(
                "Progress on long task",
                surface,
                turn=1,
                step=9,
                retained_from_seq=cut_seq,
                ledger="Goal: finish long task",
            )
        )
    )
    await commit(
        [
            NewEvent(EventType.STEP_START, 1, 9),
            asst_step(9),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                9,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1_9",
                    "name": "read",
                    "arguments": '{"step":9}',
                    "resources": [],
                },
            ),
            NewEvent(EventType.STEP_START, 1, 10),
            asst_step(10),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await commit(list(rep.events))
    ps = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=()
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=2, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(raw) is not None
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    by_args = {
        out[b].tool_calls[0].arguments: out[b + 1].content or ""
        for b, m in enumerate(out)
        if m.tool_calls
    }
    assert by_args['{"step":9}'].startswith("[UNCERTAIN_EFFECT_HANGING]")
    assert by_args['{"step":10}'].startswith("[skipped]")


@pytest.mark.parametrize("op_mode", ["with_op", "no_op"])
@pytest.mark.parametrize("t3_text", ["continue", "ok"])
async def test_pending_steer_same_text_as_history_keeps_turn_anchors(
    op_mode: str, t3_text: str
) -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = f"s_r16_steer_{op_mode}_{t3_text}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    commit = writer.commit

    def calls_spec(calls: list[tuple[str, str]]) -> list[dict[str, str]]:
        return [
            {
                "call_id": cid,
                "name": "read",
                "arguments": "{}",
                **({"operation_id": op} if op_mode == "with_op" else {}),
            }
            for cid, op in calls
        ]

    tc_b = ToolCall(
        "call_1",
        "read",
        "{}",
        operation_id="op_1b" if op_mode == "with_op" else None,
    )
    await commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "ok"),
            NewEvent(EventType.STEP_START, 1, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": calls_spec(
                            [("call_0", "op_1a"), ("call_1", "op_1b")]
                        ),
                    },
                },
            ),
            outcome_event(tc_b, Completed("sync r1b"), turn=1, step=2),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    await commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "ok"),
            NewEvent(EventType.STEP_START, 2, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": calls_spec([("call_0", "op_2")]),
                    },
                },
            ),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await commit(list(rep.events))
    await commit(
        [
            NewEvent(EventType.TURN_START, 3, 0, payload={"input_id": "u3"}),
            _r15_user(3, t3_text),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                4,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "steer1", "content": "ok"},
            ),
        ]
    )
    ps = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=(), turn=3
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=3, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(raw) is not None
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    for i, m in enumerate(out):
        if not m.tool_calls:
            continue
        if len(m.tool_calls) == 2:
            assert out[i + 1].tool_call_id == "call_0"
            assert out[i + 1].content.startswith("[UNCERTAIN_EFFECT_HANGING]")
            assert out[i + 2].tool_call_id == "call_1"
            assert out[i + 2].content == "sync r1b"
        else:
            assert out[i + 1].tool_call_id == "call_0"
            assert out[i + 1].content.startswith("[skipped]")


# ---------------------------------------------------------------------------
# 20. Round-17 review: I6 anchor+result_idx emission and deterministic
# approval-slot pending steer injection.
# ---------------------------------------------------------------------------


async def test_multiple_late_results_preserve_commit_order_lcs() -> None:
    from nextloop import Completed, UncertainSettled
    from nextloop.events.outcome import outcome_event

    from tests.test_tool_provenance_formal import _exact_min_indel_dp, _indel

    reg = ToolProvenanceRegistry()
    sid = "s_r17_i6"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    calls = [
        ToolCall(f"c{k}", "read", "{}", operation_id=f"op_{k}")
        for k in range(4)
    ]
    call_dicts = [
        {
            "call_id": c.call_id,
            "name": c.name,
            "arguments": c.arguments,
            "operation_id": c.operation_id,
        }
        for c in calls
    ]
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "q1"),
            NewEvent(EventType.STEP_START, 1, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": call_dicts,
                    },
                },
            ),
            outcome_event(calls[3], Completed("sync_r3"), turn=1, step=2),
            NewEvent(EventType.TURN_END, 1, 2, payload={"status": "succeeded"}),
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "q2"),
            NewEvent(EventType.TURN_END, 2, 1, payload={"status": "succeeded"}),
        ]
    )
    for k in (1, 0, 2):
        await writer.commit(
            [
                outcome_event(
                    calls[k], UncertainSettled(f"late_r{k}", ()), turn=1, step=2
                )
            ]
        )
    ps = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=(), turn=3
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=3, step=1).request.messages
    out = pair_with_provenance(sid, raw, registry=reg)
    assert pair_with_provenance(sid, out, registry=reg) is out
    _validate_all_protocols(out)
    block_ids = [out[j].tool_call_id for j in range(3, 7)]
    assert block_ids == ["c3", "c1", "c0", "c2"]
    idx = reg.get(sid)
    assert idx is not None
    tool_idxs = [j for j, m in enumerate(raw) if m.role == "tool"]
    owners_a = {
        j: 2 for j, e in zip(tool_idxs, idx.results, strict=True) if e.owner_key
    }
    assert _indel(raw, out) == _exact_min_indel_dp(raw, owners_a) == 2


async def test_pending_steer_injected_at_approval_slot_is_not_mislocated() -> (
    None
):
    from nextloop import Completed, Skipped, UncertainSettled
    from nextloop.events.codec import with_origin
    from nextloop.events.outcome import outcome_event

    reg = ToolProvenanceRegistry()
    sid = "s_r17_pending_approval"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)

    def asst_ops(turn: int, step: int, ops: list[tuple[str, str]]) -> NewEvent:
        return NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": cid,
                            "name": "read",
                            "arguments": "{}",
                            "operation_id": op,
                        }
                        for cid, op in ops
                    ],
                },
            },
        )

    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "start"),
            NewEvent(EventType.STEP_START, 1, 2),
            asst_ops(1, 2, [("call_0", "op_1a"), ("call_1", "op_1b")]),
            outcome_event(
                ToolCall("call_1", "read", "{}", operation_id="op_1b"),
                Completed("sync_1b"),
                turn=1,
                step=2,
            ),
            NewEvent(EventType.STEP_START, 1, 3),
            asst_ops(1, 3, [("call_0", "op_1c")]),
            NewEvent(
                EventType.TOOL_BATCH_REJECTED,
                1,
                3,
                surface_op=SurfaceOp.NONE,
                payload={"issues": [], "executed": False},
            ),
            NewEvent(
                EventType.TURN_END, 1, 3, payload={"status": "approval_pending"}
            ),
        ]
    )
    appr = outcome_event(
        ToolCall("call_0", "read", "{}", operation_id="op_1c"),
        Completed("approved_1c"),
        turn=2,
        step=1,
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={}),
            with_origin(appr, 1, 3, "approval"),
            NewEvent(EventType.STEP_START, 2, 2),
            asst_ops(2, 2, [("call_0", "op_2")]),
            NewEvent(EventType.TURN_END, 2, 2, payload={"status": "failed"}),
        ]
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 3, 0, payload={"input_id": "u3"}),
            _r15_user(3, "mid"),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "ack",
                        "tool_calls": [],
                    },
                },
            ),
            NewEvent(EventType.TURN_END, 3, 1, payload={"status": "succeeded"}),
        ]
    )
    await writer.commit(
        [
            outcome_event(
                ToolCall("call_0", "read", "{}", operation_id="op_1a"),
                UncertainSettled("settled_1a", ()),
                turn=1,
                step=2,
            ),
            outcome_event(
                ToolCall("call_0", "read", "{}", operation_id="op_2"),
                Skipped("Interrupted before Runtime dispatch"),
                turn=2,
                step=2,
            ),
            NewEvent(EventType.TURN_START, 4, 0, payload={"input_id": "u4"}),
            _r15_user(4, "start"),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                5,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "start"},
            ),
        ]
    )
    cfg = LoopConfig(
        system_prompt="sys",
        bootstrap_messages=(Message(role="user", content="demo"),),
    )
    ps = ProjectionState(session_id=sid, config=cfg, tools=(), turn=4)
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=4, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None and idx.resolve(raw) is not None
    out = pair_with_provenance(sid, raw, registry=reg, turn=4)
    assert pair_with_provenance(sid, out, registry=reg, turn=4) is out
    _validate_all_protocols(out)
    for i, m in enumerate(out):
        ops = [c.operation_id for c in m.tool_calls]
        if ops == ["op_1a", "op_1b"]:
            tools = {
                out[j].tool_call_id: out[j].content or ""
                for j in (i + 1, i + 2)
            }
            assert "settled_1a" in tools["call_0"]
            assert tools["call_1"] == "sync_1b"
        elif ops == ["op_2"]:
            assert out[i + 1].content.startswith("[skipped]")


# ---------------------------------------------------------------------------
# 21. Round-18 review: pending steer before current turn's USER_MESSAGE when
# projecting step>=2 (empty and conversational bootstrap).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("boot_mode", ["no_boot", "conv_boot"])
@pytest.mark.parametrize("register_mode", ["unregistered", "registered"])
async def test_pending_steer_step2_multiturn_keeps_turn_anchors(
    boot_mode: str, register_mode: str
) -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = f"s_r18_step2_{boot_mode}_{register_mode}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "ok"),
            NewEvent(EventType.STEP_START, 1, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_1a",
                            },
                            {
                                "call_id": "call_1",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_1b",
                            },
                        ],
                    },
                },
            ),
            outcome_event(
                ToolCall("call_1", "read", "{}", operation_id="op_1b"),
                Completed("sync_1b"),
                turn=1,
                step=2,
            ),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "ok"),
            NewEvent(EventType.STEP_START, 2, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                2,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_2",
                            }
                        ],
                    },
                },
            ),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await writer.commit(list(rep.events))
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 3, 0, payload={"input_id": "u3"}),
            _r15_user(3, "continue"),
            NewEvent(EventType.STEP_START, 3, 1),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_0",
                                "name": "read",
                                "arguments": "{}",
                                "operation_id": "op_3",
                            }
                        ],
                    },
                },
            ),
            outcome_event(
                ToolCall("call_0", "read", "{}", operation_id="op_3"),
                Completed("r3"),
                turn=3,
                step=1,
            ),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                4,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "ok"},
            ),
        ]
    )
    boot: tuple[Message, ...] = ()
    if boot_mode == "conv_boot":
        boot = (
            Message(role="user", content="ok"),
            Message(
                role="assistant",
                tool_calls=(ToolCall("call_0", "read", "{}"),),
            ),
            Message(
                role="tool", tool_call_id="call_0", name="read", content="ok"
            ),
        )
    if register_mode == "registered":
        reg.set_bootstrap(sid, boot)
    ps = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=3,
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=3, step=2).request.messages
    idx = reg.get(sid)
    assert idx is not None
    assert idx.resolve(raw) is not None
    out = pair_with_provenance(sid, raw, registry=reg, turn=3)
    assert pair_with_provenance(sid, out, registry=reg, turn=3) is out
    _validate_all_protocols(out)
    for b_i in range(1, 1 + len(boot)):
        assert out[b_i] is raw[b_i]
    base = sum(1 for m in boot if m.tool_calls)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls][base:]
    assert len(asst_pos) == 3
    assert out[asst_pos[0] + 1].content.startswith("[UNCERTAIN_EFFECT_HANGING]")
    assert out[asst_pos[0] + 2].content == "sync_1b"
    assert out[asst_pos[1] + 1].content.startswith("[skipped]")
    assert out[asst_pos[2] + 1].content == "r3"


# ---------------------------------------------------------------------------
# 22. Round-19 review: same-turn working_context / protocol-correction user
# messages after the turn's initial USER_MESSAGE with a queued pending steer.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "user_kind", ["working_context", "protocol_correction"]
)
@pytest.mark.parametrize("op_mode", ["with_op", "no_op"])
async def test_pending_steer_with_midturn_extra_user_keeps_anchors(
    user_kind: str, op_mode: str
) -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.project import make_working_context_message
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = f"s_r19_wc_{user_kind}_{op_mode}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    with_op = op_mode == "with_op"

    def asst_calls(
        turn: int, step: int, ops: list[tuple[str, str]]
    ) -> NewEvent:
        return NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": cid,
                            "name": "read",
                            "arguments": "{}",
                            **({"operation_id": op} if with_op else {}),
                        }
                        for cid, op in ops
                    ],
                },
            },
        )

    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "ok"),
            NewEvent(EventType.STEP_START, 1, 2),
            asst_calls(1, 2, [("call_0", "op_1a"), ("call_1", "op_1b")]),
            outcome_event(
                ToolCall(
                    "call_1",
                    "read",
                    "{}",
                    operation_id="op_1b" if with_op else None,
                ),
                Completed("sync_1b"),
                turn=1,
                step=2,
            ),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "ok"),
            NewEvent(EventType.STEP_START, 2, 2),
            asst_calls(2, 2, [("call_0", "op_2")]),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await writer.commit(list(rep.events))
    if user_kind == "working_context":
        wc = make_working_context_message("Remember: use uv", scope="session")
        extra_payload: dict[str, Any] = {
            "input_id": "wc_3",
            "message": {"role": "user", "content": wc.content},
            "working_context": {"action": "set", "scope": "session"},
        }
    else:
        extra_payload = {
            "input_id": "pc_3",
            "message": {
                "role": "user",
                "content": "[Protocol correction] respond with tool_calls",
            },
        }
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 3, 0, payload={"input_id": "u3"}),
            _r15_user(3, "continue"),
            NewEvent(EventType.STEP_START, 3, 1),
            asst_calls(3, 1, [("call_0", "op_3")]),
            outcome_event(
                ToolCall(
                    "call_0",
                    "read",
                    "{}",
                    operation_id="op_3" if with_op else None,
                ),
                Completed("r3"),
                turn=3,
                step=1,
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload=extra_payload,
            ),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                4,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "ok"},
            ),
        ]
    )
    ps = ProjectionState(
        session_id=sid, config=LoopConfig(system_prompt="sys"), tools=(), turn=3
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=3, step=2).request.messages
    idx = reg.get(sid)
    assert idx is not None
    assert (
        idx.resolve(raw, align=idx._resolve_alignment(raw, None, 3)) is not None
    )
    out = pair_with_provenance(sid, raw, registry=reg, turn=3)
    assert pair_with_provenance(sid, out, registry=reg, turn=3) is out
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 3
    assert out[asst_pos[0] + 1].content.startswith("[UNCERTAIN_EFFECT_HANGING]")
    assert out[asst_pos[0] + 2].content == "sync_1b"
    assert out[asst_pos[1] + 1].content.startswith("[skipped]")
    assert out[asst_pos[2] + 1].content == "r3"


# ---------------------------------------------------------------------------
# 23. Round-20 review: consecutive identical user messages + pending steer.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op_mode", ["no_op", "with_op"])
@pytest.mark.parametrize("variant", ["plain", "working_context", "tail_seed"])
async def test_consecutive_identical_users_pending_steer_latest_turn(
    op_mode: str, variant: str
) -> None:
    from nextloop import Completed
    from nextloop.events.codec import message_to_data
    from nextloop.events.outcome import outcome_event

    reg = ToolProvenanceRegistry()
    sid = f"s_r20_consec_{op_mode}_{variant}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    with_op = op_mode == "with_op"

    def asst(turn: int, step: int, label: str) -> NewEvent:
        op = f"op_{turn}_{step}" if with_op else None
        tc = ToolCall("call_0", "read", "{}", operation_id=op)
        return NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": message_to_data(
                    Message(role="assistant", content=label, tool_calls=(tc,))
                ),
            },
        )

    def tool(turn: int, step: int, text: str) -> NewEvent:
        op = f"op_{turn}_{step}" if with_op else None
        tc = ToolCall("call_0", "read", "{}", operation_id=op)
        ev = outcome_event(tc, Completed(text), turn=turn, step=step)
        return NewEvent(
            EventType.TOOL_RESULT,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload=ev.payload,
        )

    await writer.commit([_r15_user(1, "ok")])
    await writer.commit([_r15_user(2, "ok"), asst(2, 1, "A_T2")])
    t3_events: list[NewEvent] = [
        _r15_user(3, "ok"),
        asst(3, 1, "A_T3"),
        tool(3, 1, "SYNC_T3"),
    ]
    if variant == "working_context":
        t3_events.append(
            NewEvent(
                EventType.USER_MESSAGE,
                3,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": "wc_3",
                    "message": {"role": "user", "content": "ok"},
                    "working_context": {"action": "set", "scope": "session"},
                },
            )
        )
    t3_events.extend(
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                4,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "ok"},
            ),
            tool(2, 1, "LATE_T2"),
        ]
    )
    await writer.commit(t3_events)
    # tail_seed omits turn= at construction so _first_user_slot stays None and
    # ProjectionState injects the pending steer at the log tail.
    ps = (
        ProjectionState(
            session_id=sid, config=LoopConfig(system_prompt="sys"), tools=()
        )
        if variant == "tail_seed"
        else ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=3,
        )
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=3, step=2).request.messages
    idx = reg.get(sid)
    assert idx is not None
    assert (
        idx.resolve(raw, align=idx._resolve_alignment(raw, None, 3)) is not None
    )
    out = pair_with_provenance(sid, raw, registry=reg, turn=3)
    assert pair_with_provenance(sid, out, registry=reg, turn=3) is out
    _validate_all_protocols(out)
    owner: dict[str, str] = {}
    cur = ""
    for m in out:
        if m.role == "assistant" and m.tool_calls:
            cur = m.content or ""
        elif m.role == "tool":
            owner[m.content or ""] = cur
    assert owner["LATE_T2"] == "A_T2"
    assert owner["SYNC_T3"] == "A_T3"


def _op_asst(turn: int, step: int, ops: list[tuple[str, str]]) -> NewEvent:
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        turn,
        step,
        surface_op=SurfaceOp.APPEND,
        payload={
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "call_id": cid,
                        "name": "read",
                        "arguments": "{}",
                        "operation_id": op,
                    }
                    for cid, op in ops
                ],
            },
        },
    )


@pytest.mark.parametrize("probe", ["early_slot", "inbox"])
async def test_pending_steer_historical_pair_and_inbox_probes(
    probe: str,
) -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = f"s_r20_{probe}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)

    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "ok" if probe == "inbox" else "q1"),
            NewEvent(EventType.STEP_START, 1, 2),
            _op_asst(1, 2, [("call_0", "op_1a"), ("call_1", "op_1b")]),
            outcome_event(
                ToolCall("call_1", "read", "{}", operation_id="op_1b"),
                Completed("sync_1b"),
                turn=1,
                step=2,
            ),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    if probe == "early_slot":
        # Trailing T1 user "ok" adjacent to T2's "ok" forms a historical pair.
        await writer.commit(
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "wc1",
                        "message": {"role": "user", "content": "ok"},
                    },
                )
            ]
        )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "ok"),
            NewEvent(EventType.STEP_START, 2, 2),
            _op_asst(2, 2, [("call_0", "op_2")]),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await writer.commit(list(rep.events))
    if probe == "early_slot":
        await writer.commit(
            [
                NewEvent(
                    EventType.TURN_START, 3, 0, payload={"input_id": "u3"}
                ),
                _r15_user(3, "mid"),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    3,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "ack",
                            "tool_calls": [],
                        },
                    },
                ),
            ]
        )
    cur_turn = 4 if probe == "early_slot" else 3
    await writer.commit(
        [
            NewEvent(
                EventType.TURN_START,
                cur_turn,
                0,
                payload={"input_id": f"u{cur_turn}"},
            ),
            _r15_user(cur_turn, "ok" if probe == "early_slot" else "continue"),
            NewEvent(EventType.STEP_START, cur_turn, 1),
            _op_asst(cur_turn, 1, [("call_0", "op_cur")]),
            outcome_event(
                ToolCall("call_0", "read", "{}", operation_id="op_cur"),
                Completed("r_cur"),
                turn=cur_turn,
                step=1,
            ),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                cur_turn if probe == "inbox" else cur_turn + 1,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "ok"},
            ),
        ]
    )
    boot = (
        (Message(role="user", content="demo"),) if probe == "early_slot" else ()
    )
    ps = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=cur_turn,
    )
    ps.seed(await store.load_surface(sid))
    extra = (Message(role="user", content="ok"),) if probe == "inbox" else ()
    raw = ps.project(
        turn=cur_turn, step=2, extra_messages=extra
    ).request.messages
    idx = reg.get(sid)
    assert idx is not None
    aligned = idx._resolve_alignment(raw, None, cur_turn)
    assert idx.resolve(raw, align=aligned) is not None
    out = pair_with_provenance(sid, raw, registry=reg, turn=cur_turn)
    assert pair_with_provenance(sid, out, registry=reg, turn=cur_turn) is out
    _validate_all_protocols(out)
    for i, m in enumerate(out):
        ops = [c.operation_id for c in m.tool_calls]
        if ops == ["op_1a", "op_1b"]:
            assert out[i + 1].content.startswith("[UNCERTAIN_EFFECT_HANGING]")
            assert out[i + 2].content == "sync_1b"
        elif ops == ["op_2"]:
            assert out[i + 1].content.startswith("[skipped]")


# ---------------------------------------------------------------------------
# 24. Round-21 review: trailing uncommitted user messages (actor.inbox copies
# and make_compaction_request's prompt trailer).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tail_kind", ["inbox_same", "compaction_req", "inbox_extra_noop"]
)
async def test_trailing_inbox_or_compaction_prompt_keeps_turn_anchors(
    tail_kind: str,
) -> None:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event
    from nextloop.events.project import make_compaction_request
    from nextloop.events.repair import repair_events

    reg = ToolProvenanceRegistry()
    sid = f"s_r21_{tail_kind}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    with_op = tail_kind != "inbox_extra_noop"

    def asst(turn: int, step: int, ops: list[tuple[str, str]]) -> NewEvent:
        return NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": cid,
                            "name": "read",
                            "arguments": "{}",
                            **({"operation_id": op} if with_op else {}),
                        }
                        for cid, op in ops
                    ],
                },
            },
        )

    def sync_tool(
        turn: int, step: int, cid: str, op: str, text: str
    ) -> NewEvent:
        tc = ToolCall(cid, "read", "{}", operation_id=op if with_op else None)
        ev = outcome_event(tc, Completed(text), turn=turn, step=step)
        return NewEvent(
            EventType.TOOL_RESULT,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload=ev.payload,
        )

    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "ok"),
            NewEvent(EventType.STEP_START, 1, 2),
            asst(1, 2, [("call_0", "op_1a"), ("call_1", "op_1b")]),
            sync_tool(1, 2, "call_1", "op_1b", "sync_1b"),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={"input_id": "u2"}),
            _r15_user(2, "ok"),
            NewEvent(EventType.STEP_START, 2, 2),
            asst(2, 2, [("call_0", "op_2")]),
        ]
    )
    rep = repair_events(await store.load_recovery(sid))
    await writer.commit(list(rep.events))
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 3, 0, payload={"input_id": "u3"}),
            _r15_user(3, "ok"),
            NewEvent(EventType.STEP_START, 3, 1),
            asst(3, 1, [("call_0", "op_3")]),
            sync_tool(3, 1, "call_0", "op_3", "r3"),
            NewEvent(
                EventType.INPUT_ACCEPTED,
                3 if tail_kind != "compaction_req" else 4,
                0,
                surface_op=SurfaceOp.NONE,
                payload={"input_id": "st1", "content": "ok"},
            ),
        ]
    )
    cfg = LoopConfig(
        system_prompt="sys",
        compaction_prompt="Please summarize the conversation.",
    )
    ps = ProjectionState(session_id=sid, config=cfg, tools=(), turn=3)
    ps.seed(await store.load_surface(sid))
    if tail_kind == "compaction_req":
        raw = make_compaction_request(ps.project(turn=3, step=2), cfg).messages
    else:
        raw = ps.project(
            turn=3,
            step=2,
            extra_messages=(Message(role="user", content="ok"),),
        ).request.messages
    idx = reg.get(sid)
    assert idx is not None
    assert (
        idx.resolve(raw, align=idx._resolve_alignment(raw, None, 3)) is not None
    )
    out = pair_with_provenance(sid, raw, registry=reg, turn=3)
    assert pair_with_provenance(sid, out, registry=reg, turn=3) is out
    _validate_all_protocols(out)
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == 3
    first_tools = [
        out[asst_pos[0] + 1].content or "",
        out[asst_pos[0] + 2].content or "",
    ]
    assert any(t.startswith("[UNCERTAIN_EFFECT_HANGING]") for t in first_tools)
    assert "sync_1b" in first_tools
    assert out[asst_pos[1] + 1].content.startswith("[skipped]")
    assert out[asst_pos[2] + 1].content == "r3"


# ---------------------------------------------------------------------------
# 25. Round-22 review: unregistered conversational bootstrap must not inflate
# the trailing inbox-copy bound when actor.inbox is empty.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["plain", "approval_resume"])
async def test_unregistered_bootstrap_never_strips_trailing_real_user(
    mode: str,
) -> None:
    from nextloop import Completed, Skipped, UncertainSettled
    from nextloop.events.codec import with_origin
    from nextloop.events.outcome import outcome_event

    reg = ToolProvenanceRegistry()
    sid = f"s_r22_boot_excess_{mode}"
    store = ProvenanceEventStore(InMemoryEventStore(), reg)
    ep, sq, _ = await store.attach_writer(sid, force=True)
    writer = _R16Writer(store, sid, ep, sq + 1)
    boot = (
        Message(role="user", content="demo1"),
        Message(role="assistant", content="demo-a1"),
        Message(role="user", content="demo2"),
        Message(role="assistant", content="demo-a2"),
    )
    await writer.commit(
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "u1"}),
            _r15_user(1, "q1"),
            NewEvent(EventType.STEP_START, 1, 2),
            _op_asst(1, 2, [("call_0", "op_1a"), ("call_1", "op_1b")]),
            outcome_event(
                ToolCall("call_1", "read", "{}", operation_id="op_1b"),
                Completed("sync_1b"),
                turn=1,
                step=2,
            ),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                2,
                payload={
                    "call_id": "call_0",
                    "operation_id": "op_1a",
                    "name": "read",
                    "arguments": "{}",
                    "resources": [],
                },
            ),
        ]
    )
    cur_turn = 3
    skip_turn = 2
    if mode == "approval_resume":
        cur_turn = 5
        skip_turn = 3
        await writer.commit(
            [
                NewEvent(
                    EventType.TURN_START, 2, 0, payload={"input_id": "u2"}
                ),
                _r15_user(2, "approve?"),
                NewEvent(EventType.STEP_START, 2, 2),
                _op_asst(2, 2, [("call_0", "op_2g")]),
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    2,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                ),
            ]
        )
        appr = outcome_event(
            ToolCall("call_0", "read", "{}", operation_id="op_2g"),
            Completed("approved_2g"),
            turn=3,
            step=1,
        )
        await writer.commit(
            [
                NewEvent(EventType.TURN_START, 3, 0, payload={}),
                with_origin(appr, 2, 2, "approval"),
                NewEvent(EventType.STEP_START, 3, 2),
                _op_asst(3, 2, [("call_0", "op_3")]),
            ]
        )
        await writer.commit(
            [
                outcome_event(
                    ToolCall("call_0", "read", "{}", operation_id="op_1a"),
                    UncertainSettled("settled_1a", ()),
                    turn=1,
                    step=2,
                ),
                outcome_event(
                    ToolCall("call_0", "read", "{}", operation_id="op_3"),
                    Skipped("Interrupted before Runtime dispatch"),
                    turn=3,
                    step=2,
                ),
                NewEvent(
                    EventType.TURN_START, 4, 0, payload={"input_id": "u4"}
                ),
                _r15_user(4, "ok"),
                NewEvent(EventType.STEP_START, 4, 1),
                _op_asst(4, 1, [("call_0", "op_4")]),
                outcome_event(
                    ToolCall("call_0", "read", "{}", operation_id="op_4"),
                    Completed("r4"),
                    turn=4,
                    step=1,
                ),
                NewEvent(
                    EventType.TURN_START, 5, 0, payload={"input_id": "u5"}
                ),
                _r15_user(5, "ok"),
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    6,
                    0,
                    surface_op=SurfaceOp.NONE,
                    payload={"input_id": "st1", "content": "ok"},
                ),
            ]
        )
    else:
        from nextloop.events.repair import repair_events

        await writer.commit(
            [
                NewEvent(
                    EventType.TURN_START, 2, 0, payload={"input_id": "u2"}
                ),
                _r15_user(2, "ok"),
                NewEvent(EventType.STEP_START, 2, 2),
                _op_asst(2, 2, [("call_0", "op_2")]),
            ]
        )
        rep = repair_events(await store.load_recovery(sid))
        await writer.commit(list(rep.events))
        await writer.commit(
            [
                NewEvent(
                    EventType.TURN_START, 3, 0, payload={"input_id": "u3"}
                ),
                _r15_user(3, "ok"),
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    4,
                    0,
                    surface_op=SurfaceOp.NONE,
                    payload={"input_id": "st1", "content": "ok"},
                ),
            ]
        )
    ps = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
        tools=(),
        turn=cur_turn,
    )
    ps.seed(await store.load_surface(sid))
    raw = ps.project(turn=cur_turn, step=1).request.messages
    idx = reg.get(sid)
    assert idx is not None
    assert (
        idx.resolve(raw, align=idx._resolve_alignment(raw, None, cur_turn))
        is not None
    )
    out = pair_with_provenance(sid, raw, registry=reg, turn=cur_turn)
    assert pair_with_provenance(sid, out, registry=reg, turn=cur_turn) is out
    _validate_all_protocols(out)
    for i, m in enumerate(out):
        ops = [c.operation_id for c in m.tool_calls]
        if ops == ["op_1a", "op_1b"]:
            first_two = {out[i + 1].content or "", out[i + 2].content or ""}
            assert "sync_1b" in first_two
            assert any(
                "settled_1a" in t or "UNCERTAIN_EFFECT_HANGING" in t
                for t in first_two
            )
        elif ops == [f"op_{skip_turn}"]:
            assert out[i + 1].content.startswith("[skipped]")
