"""End-to-end provenance pairing (F*) + differential optimality verification.

Drives real ProvenanceEventStore(SQLiteEventStore), AgentLoop.recover(), and
ProjectionState, then checks invariants I1-I6 of production pair_with_provenance
against an exact DP minimum-indel oracle, plus a zero-extra-SQL trace check.
"""

from __future__ import annotations

import asyncio
import itertools
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    CandidateRequest,
    Event,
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
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)
from nextloop.events.project import ProjectionState
from nextloop.events.repair import repair_events

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.core.tool_provenance import (
    INTERRUPTED_TOOL_RESULT,
    TOOL_PROVENANCE,
    ProvenanceEventStore,
    ToolProvenanceRegistry,
    pair_with_provenance,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.scheduler import NikaScheduler
from tests.support import build_ledger_store, make_scheduler_deps
from tests.test_tool_pairing_order import _validate_all_protocols


class _Owner:
    async def deliver(self, message: Any) -> None:
        return None


@dataclass(frozen=True)
class _Call:
    op: str
    cid: str
    name: str


def _turn_events(
    turn: int, calls: list[_Call], fates: tuple[str, ...], texts: Sequence[str]
) -> list[NewEvent]:
    evs: list[NewEvent] = [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn,
            0,
            payload={"input_id": f"in_{turn}", "content": f"u{turn}"},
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
                "message": {"role": "user", "content": f"u{turn}"},
            },
        ),
    ]
    if calls:
        call_dicts = [
            {
                "call_id": c.cid,
                "name": c.name,
                "arguments": "{}",
                "operation_id": c.op,
            }
            for c in calls
        ]
        evs.append(NewEvent(EventType.STEP_START, turn, 2, payload={}))
        evs.append(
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
                        "tool_calls": call_dicts,
                    },
                },
            )
        )
        for c in calls:
            evs.append(
                NewEvent(
                    EventType.TOOL_CALL,
                    turn,
                    2,
                    payload={
                        "call_id": c.cid,
                        "name": c.name,
                        "arguments": "{}",
                        "operation_id": c.op,
                        "resources": [],
                    },
                )
            )
        si = 0
        for c, fate in zip(calls, fates, strict=True):
            if fate == "sync":
                evs.append(_sync_result(turn, c, f"{texts[si]}::s{turn}_{si}"))
                si += 1
    unclosed = "late" in fates
    if not unclosed:
        evs.append(
            NewEvent(
                EventType.TURN_END,
                turn,
                2,
                payload={
                    "status": (
                        "completed"
                        if all(f == "sync" for f in fates)
                        else "failed"
                    )
                },
            )
        )
    return evs


def _sync_result(turn: int, c: _Call, content: str) -> NewEvent:
    return NewEvent(
        EventType.TOOL_RESULT,
        turn,
        2,
        surface_op=SurfaceOp.APPEND,
        payload={
            "call_id": c.cid,
            "operation_id": c.op,
            "message": {
                "role": "tool",
                "content": content,
                "name": c.name,
                "tool_call_id": c.cid,
            },
            "outcome": {"kind": "completed", "content": content},
        },
    )


_TurnSpec = tuple[
    Sequence[tuple[str, str, str]], tuple[str, ...], Sequence[str]
]


def _build_case(
    turn_specs: Sequence[_TurnSpec],
) -> tuple[list[NewEvent], dict[str, tuple[int, str]]]:
    """Return (events, op -> (turn, content_or_EMPTY))."""
    evs: list[NewEvent] = []
    truth: dict[str, tuple[int, str]] = {}
    for t_idx, (raw_calls, fates, texts) in enumerate(turn_specs, start=1):
        calls = [
            _Call(op=f"op_{t_idx}_{k}", cid=cid, name=name)
            for k, (cid, name, _) in enumerate(raw_calls)
        ]
        evs.extend(_turn_events(t_idx, calls, fates, texts))
        si = 0
        for c, fate in zip(calls, fates, strict=True):
            if fate == "sync":
                truth[c.op] = (t_idx, f"{texts[si]}::s{t_idx}_{si}")
                si += 1
            elif fate == "late" or (fate == "lost" and "late" in fates):
                truth[c.op] = (t_idx, "__HANGING__")
            else:
                truth[c.op] = (t_idx, "__MISSING__")
    return evs, truth


async def _run_logged(
    db_path: Path,
    sid: str,
    turn_specs: Sequence[_TurnSpec],
    reg: ToolProvenanceRegistry,
    *,
    epoch_cut: bool = False,
) -> tuple[tuple[Message, ...], dict[str, tuple[int, str]]]:
    store = ProvenanceEventStore(SQLiteEventStore(str(db_path)), reg)
    try:
        evs, truth = _build_case(turn_specs)
        if epoch_cut:
            # Simulate an EPOCH compaction cutting history before the last turn.
            evs = [
                NewEvent(
                    EventType.COMPACTION,
                    1,
                    3,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "earlier history folded"},
                ),
                *[e for e in evs if e.turn >= 2],
            ]
            truth = {op: v for op, v in truth.items() if v[0] >= 2}
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        if evs:
            await store.append(sid, epoch, seq + 1, evs)
        history = await store.load_recovery(sid)
        repaired = repair_events(history)
        if repaired.events:
            epoch, seq, _ = await store.attach_writer(sid, force=True)
            await store.append(sid, epoch, seq + 1, repaired.events)
        last_turn = len(turn_specs) + 1
        surface = await store.load_surface(sid)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=last_turn,
        )
        proj.seed(surface)
        return proj.project(turn=last_turn, step=1).request.messages, truth
    finally:
        await store.close()


def _truth_result_ops(
    truth: dict[str, tuple[int, str]],
) -> list[str]:
    """Ground truth: TOOL_RESULT commit order (sync turns, then repair)."""
    sync_ops = [
        op
        for op, (_, k) in truth.items()
        if k not in ("__HANGING__", "__MISSING__")
    ]
    late_ops = [op for op, (_, k) in truth.items() if k == "__HANGING__"]
    return sync_ops + late_ops


def _verify_owner_attribution(
    msgs: tuple[Message, ...],
    out: tuple[Message, ...],
    truth: dict[str, tuple[int, str]],
) -> None:
    in_tool_indices = [j for j, m in enumerate(msgs) if m.role == "tool"]
    ordered_ops = _truth_result_ops(truth)
    assert len(in_tool_indices) == len(ordered_ops)
    op_of_tool = dict(zip(in_tool_indices, ordered_ops, strict=True))
    used_in: dict[int, str] = {}
    missing_calls = 0
    i = 0
    while i < len(out):
        m = out[i]
        if m.role != "assistant" or not m.tool_calls:
            i += 1
            continue
        k = len(m.tool_calls)
        block = out[i + 1 : i + 1 + k]
        assert len(block) == k and all(t.role == "tool" for t in block)
        assistant_ops = {c.operation_id for c in m.tool_calls}
        for t in block:
            if t.content == INTERRUPTED_TOOL_RESULT:
                missing_calls += 1
                continue
            cand = _find_unmatched_input_tool(msgs, in_tool_indices, used_in, t)
            true_op = op_of_tool[cand]
            assert true_op in assistant_ops, (
                f"result {t.content[:40]!r} (owner {true_op}) "
                f"emitted under {assistant_ops}"
            )
            used_in[cand] = true_op
        i += 1 + k
    assert len(used_in) == len(in_tool_indices)
    assert missing_calls == sum(
        1 for v in truth.values() if v[1] == "__MISSING__"
    )


def _find_unmatched_input_tool(
    msgs: tuple[Message, ...],
    indices: list[int],
    used: dict[int, str],
    t: Message,
) -> int:
    cand = next(
        (
            j
            for j in indices
            if j not in used
            and msgs[j].content == t.content
            and msgs[j].name == t.name
        ),
        None,
    )
    assert cand is not None, (
        f"fabricated or duplicate output: {t.content[:40]!r}"
    )
    return cand


def _check_i2_i5_i6(
    sid: str,
    msgs: tuple[Message, ...],
    truth: dict[str, tuple[int, str]],
    reg: ToolProvenanceRegistry,
    *,
    check_indel: bool = True,
) -> None:
    out = pair_with_provenance(sid, msgs, registry=reg)
    _validate_all_protocols(out)
    # I5: object-identity idempotence on repaired transcript.
    assert pair_with_provenance(sid, out, registry=reg) is out
    _verify_owner_attribution(msgs, out, truth)
    if not check_indel:
        return
    in_tool_indices = [j for j, m in enumerate(msgs) if m.role == "tool"]
    ordered = _truth_result_ops(truth)
    op_of_tool = dict(zip(in_tool_indices, ordered, strict=True))
    owners_a = {
        j: next(
            a_idx
            for a_idx, am in enumerate(msgs)
            if am.role == "assistant"
            and any(c.operation_id == op for c in am.tool_calls)
        )
        for j, op in op_of_tool.items()
    }
    assert _indel(msgs, out) == _exact_min_indel_dp(msgs, owners_a)


def _wire(m: Message) -> tuple[str, str, str, tuple[str, ...]]:
    return (
        m.role,
        m.content,
        m.tool_call_id or "",
        tuple(c.call_id for c in m.tool_calls),
    )


def _indel(a: tuple[Message, ...], b: tuple[Message, ...]) -> int:
    wa = [_wire(m) for m in a]
    wb = [_wire(m) for m in b]
    dp = [0] * (len(wb) + 1)
    for x in wa:
        ndp = [0] * (len(wb) + 1)
        for j, y in enumerate(wb, start=1):
            ndp[j] = dp[j - 1] + 1 if x == y else max(dp[j], ndp[j - 1])
        dp = ndp
    return len(wa) + len(wb) - 2 * dp[-1]


def _reachable_cutoffs(p_idx: int, cand: list[int]) -> list[tuple[int, int]]:
    """Yield (last_index_after_match, gain) for reachable cutoffs >= p_idx."""
    out: list[tuple[int, int]] = []
    gain = 0
    for s_idx in cand:
        if s_idx >= p_idx:
            gain += 1
            out.append((s_idx + 1, gain))
    return out


def _advance_block_dp(ndp: list[int], cand: list[int], neg: int) -> list[int]:
    ndp2 = [neg] * len(ndp)
    for p_idx, val in enumerate(ndp):
        if val <= neg // 2:
            continue
        ndp2[p_idx] = max(ndp2[p_idx], val)
        for last, gain in _reachable_cutoffs(p_idx, cand):
            ndp2[last] = max(ndp2[last], val + gain)
    return ndp2


def _can_match_unchanged(m: Message) -> bool:
    return not (
        m.role == "assistant" and any(not c.call_id for c in m.tool_calls)
    )


def _exact_min_indel_dp(
    msgs: tuple[Message, ...], owners: dict[int, int]
) -> int:
    """Exact O(N*K) DP for min wire-indel over all owner-valid I1/I2 outputs."""
    n = len(msgs)
    owned_by_a: dict[int, list[int]] = {}
    for t_idx, a_idx in owners.items():
        if msgs[t_idx].tool_call_id:
            owned_by_a.setdefault(a_idx, []).append(t_idx)
    neg = -(10**9)
    dp = [neg] * (n + 1)
    dp[0] = 0
    out_len = sum(1 for m in msgs if m.role != "tool") + sum(
        len(m.tool_calls) for m in msgs if m.role == "assistant"
    )
    for i, m in enumerate(msgs):
        if m.role == "tool":
            continue
        ndp = dp[:]
        if _can_match_unchanged(m):
            ndp[i + 1] = max(ndp[i + 1], max(dp[: i + 1], default=neg) + 1)
        if m.role == "assistant" and m.tool_calls:
            dp = _advance_block_dp(ndp, owned_by_a.get(i, []), neg)
        else:
            dp = ndp
    return n + out_len - 2 * max(dp)


# ---------------------------------------------------------------------------
# Named counterexamples CE1..CE5 + 2-world collision through real SQLite store
# ---------------------------------------------------------------------------


async def test_ce1_and_ce4_reused_call_id_local_turn_keeps_real_output(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "sess_ce1"
    specs: list[_TurnSpec] = [
        ([("call_0", "read", "")], ("lost",), []),
        ([("call_0", "read", "")], ("sync",), ["t2 real output"]),
    ]
    raw, truth = await _run_logged(tmp_path / "ce1.db", sid, specs, reg)
    _check_i2_i5_i6(sid, raw, truth, reg)
    out = pair_with_provenance(sid, raw, registry=reg)
    tools = [m.content for m in out if m.role == "tool"]
    assert tools[0] == INTERRUPTED_TOOL_RESULT
    assert tools[1].startswith("t2 real output")


async def test_ce2_two_interrupted_turns_recovered_in_turn_order(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "sess_ce2"
    specs: list[_TurnSpec] = [
        ([("call_0", "read", "")], ("late",), []),
        ([("call_0", "bash", "")], ("late",), []),
    ]
    raw, truth = await _run_logged(tmp_path / "ce2.db", sid, specs, reg)
    _check_i2_i5_i6(sid, raw, truth, reg)
    out = pair_with_provenance(sid, raw, registry=reg)
    tools = [m for m in out if m.role == "tool"]
    assert [t.name for t in tools] == ["read", "bash"]
    assert all(
        t.content.startswith("[UNCERTAIN_EFFECT_HANGING]\n") for t in tools
    )


async def test_ce3_real_file_mentioning_hanging_marker_never_stolen(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "sess_ce3"
    source = '_HANGING_MARKER = "UNCERTAIN_EFFECT_HANGING"\nprint(1)\n'
    specs: list[_TurnSpec] = [
        ([("call_0", "read", "")], ("lost",), []),
        ([("call_0", "read", "")], ("sync",), [source]),
    ]
    raw, truth = await _run_logged(tmp_path / "ce3.db", sid, specs, reg)
    _check_i2_i5_i6(sid, raw, truth, reg)
    out = pair_with_provenance(sid, raw, registry=reg)
    contents = [m.content for m in out if m.role == "tool"]
    assert contents[0] == INTERRUPTED_TOOL_RESULT
    assert contents[1].startswith(source)


async def test_ce5_empty_call_id_real_output_preserved_via_operation_id(
    tmp_path: Path,
) -> None:
    reg = ToolProvenanceRegistry()
    sid = "sess_ce5"
    specs: list[_TurnSpec] = [
        ([("", "bash", "")], ("sync",), ["real empty-id output"]),
    ]
    raw, truth = await _run_logged(tmp_path / "ce5.db", sid, specs, reg)
    _check_i2_i5_i6(sid, raw, truth, reg, check_indel=False)
    out = pair_with_provenance(sid, raw, registry=reg)
    tool = next(m for m in out if m.role == "tool")
    call = next(c for m in out for c in m.tool_calls)
    assert tool.content.startswith("real empty-id output")
    assert call.call_id == "call_op_1_0"
    assert tool.tool_call_id == "call_op_1_0"


async def test_two_world_indistinguishable_messages_resolved_by_provenance(
    tmp_path: Path,
) -> None:
    """W1 (T1 recovered, T2 lost) vs W2 (T1 lost, T2 real file): same M."""
    reg1, reg2 = ToolProvenanceRegistry(), ToolProvenanceRegistry()
    # First learn the exact recovered placeholder body from a real recover().
    probe_reg = ToolProvenanceRegistry()
    m_probe, _ = await _run_logged(
        tmp_path / "probe.db",
        "sess_probe",
        [([("call_0", "read", "")], ("late",), [])],
        probe_reg,
    )
    hanging_body = next(m.content for m in m_probe if m.role == "tool")
    assert hanging_body.startswith("[UNCERTAIN_EFFECT_HANGING]\n")

    c1 = [_Call("op_1_0", "call_0", "read")]
    c2 = [_Call("op_2_0", "call_0", "read")]
    # W2: Turn 1 closed without result; Turn 2 wrote a real log file whose
    # bytes are identical to W1's recovered placeholder.
    store2b = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "w2b.db")), reg2
    )
    evs_exact = _turn_events(1, c1, ("lost",), []) + _turn_events(
        2, c2, ("lost",), []
    )
    evs_exact = [
        e
        for e in evs_exact
        if e.event_type != EventType.TURN_END or e.turn == 1
    ]
    evs_exact.append(
        NewEvent(
            EventType.TOOL_RESULT,
            2,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": "call_0",
                "operation_id": "op_2_0",
                "message": {
                    "role": "tool",
                    "content": hanging_body,
                    "name": "read",
                    "tool_call_id": "call_0",
                },
            },
        )
    )
    evs_exact.append(
        NewEvent(EventType.TURN_END, 2, 2, payload={"status": "completed"})
    )
    ep, sq, _ = await store2b.attach_writer("sess_w2b", force=True)
    await store2b.append("sess_w2b", ep, sq + 1, evs_exact)
    surf2 = await store2b.load_surface("sess_w2b")
    p2 = ProjectionState(
        session_id="sess_w2b",
        config=LoopConfig(system_prompt="sys"),
        tools=(),
        turn=3,
    )
    p2.seed(surf2)
    m2 = p2.project(turn=3, step=1).request.messages
    await store2b.close()

    # W1: Turn 1 interrupted (recovered), Turn 2 closed without result.
    store1 = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "w1.db")), reg1
    )
    ep, sq, _ = await store1.attach_writer("sess_w1", force=True)
    evs1 = _turn_events(1, c1, ("late",), []) + _turn_events(
        2, c2, ("lost",), []
    )
    await store1.append("sess_w1", ep, sq + 1, evs1)
    ep, sq, _ = await store1.attach_writer("sess_w1", force=True)
    repaired = repair_events(await store1.load_recovery("sess_w1")).events
    await store1.append("sess_w1", ep, sq + 1, repaired)
    surf1 = await store1.load_surface("sess_w1")
    p1 = ProjectionState(
        session_id="sess_w1",
        config=LoopConfig(system_prompt="sys"),
        tools=(),
        turn=3,
    )
    p1.seed(surf1)
    m1 = p1.project(turn=3, step=1).request.messages
    await store1.close()

    # Identical Message sequence (ignoring operation_id on assistant calls).
    assert [_wire(m) for m in m1] == [_wire(m) for m in m2]
    o1 = pair_with_provenance("sess_w1", m1, registry=reg1)
    o2 = pair_with_provenance("sess_w2b", m2, registry=reg2)
    # W1: real result belongs to Turn 1; W2: real result belongs to Turn 2!
    t1_out = [m for m in o1 if m.role == "tool"]
    t2_out = [m for m in o2 if m.role == "tool"]
    is_stub1 = [m.content == INTERRUPTED_TOOL_RESULT for m in t1_out]
    is_stub2 = [m.content == INTERRUPTED_TOOL_RESULT for m in t2_out]
    assert is_stub1 == [False, True]
    assert is_stub2 == [True, False]


async def test_rewind_and_epoch_evict_provenance_index(tmp_path: Path) -> None:
    reg = ToolProvenanceRegistry()
    store = ProvenanceEventStore(SQLiteEventStore(str(tmp_path / "rw.db")), reg)
    sid = "sess_rw"
    try:
        specs: list[_TurnSpec] = [
            ([("c1", "read", "")], ("sync",), ["old epoch result"])
        ]
        evs, _ = _build_case(specs)
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(sid, epoch, seq + 1, evs)
        await store.load_surface(sid)
        assert len(reg.get(sid).results) == 1  # type: ignore[union-attr]
        # Epoch compaction clears prior results from the index.
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.COMPACTION,
                    2,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "folded"},
                )
            ],
        )
        assert reg.get(sid).results == []  # type: ignore[union-attr]
        TOOL_PROVENANCE.reset(sid)
        TOOL_PROVENANCE.evict(sid)
        assert TOOL_PROVENANCE.get(sid) is None
    finally:
        await store.close()


async def test_zero_extra_sql_queries_with_provenance_wrapper(
    tmp_path: Path,
) -> None:
    """Trace every SQLite statement: wrapped store executes ZERO extra SQL."""

    async def _run_session(wrap_store: Any, db_name: str) -> list[str]:
        storage = build_ledger_store(tmp_path / db_name)
        raw_sqlite = storage.raw_store
        assert raw_sqlite is not None
        statements: list[str] = []
        raw_sqlite._connection.set_trace_callback(
            lambda sql: statements.append(" ".join(sql.split()))
        )
        store = wrap_store(raw_sqlite)
        runtime = NikaToolRuntime()
        entered = asyncio.Event()

        async def _blocking(*args: Any, **kwargs: Any) -> Any:
            from nextloop import Completed

            entered.set()
            await asyncio.Event().wait()
            return Completed(content="unreachable")

        runtime.register(
            ToolSpec(
                name="read",
                description="read",
                parameters={"type": "object", "properties": {}},
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.READ_ONLY,
            ),
            _blocking,
        )
        captured: list[CandidateRequest] = []

        class _Provider:
            def __init__(self) -> None:
                self.calls = 0

            async def complete(
                self,
                request: CandidateRequest,
                *,
                attempt: int,
                cancel: asyncio.Event,
            ) -> ModelResponse:
                self.calls += 1
                captured.append(request)
                # Exercise production pairing path on the live request.
                pair_with_provenance(request.session_id, request.messages)
                if self.calls == 1:
                    return ModelResponse(
                        content="",
                        finish_reason=FinishReason.TOOL_CALLS,
                        tool_calls=(ToolCall("call_0", "read", "{}"),),
                    )
                return ModelResponse(
                    content="done", finish_reason=FinishReason.STOP
                )

        from nika.contracts import SpecialistId
        from nika.skills.packs import SpecialistPack

        packs = {
            s: SpecialistPack(
                specialist=s,
                tools=frozenset({"read"}),
                skills=(),
                loop_config=LoopConfig(system_prompt=str(s)),
            )
            for s in (SpecialistId.MAIN, SpecialistId.CODER)
        }
        provider = _Provider()
        deps = make_scheduler_deps(storage, provider, runtime, packs=packs)
        deps.store = store
        sched = NikaScheduler(deps)
        tk = "web:sql_trace"
        statements.clear()
        try:
            await sched.ingest(
                IngressEnvelope(
                    "ev_sql_1",
                    "web",
                    tk,
                    "run tool",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await sched.close()
            deps2 = make_scheduler_deps(storage, provider, runtime, packs=packs)
            deps2.store = store
            sched2 = NikaScheduler(deps2)
            try:
                await sched2.recover()
                await sched2.ingest(
                    IngressEnvelope(
                        "ev_sql_2",
                        "web",
                        tk,
                        "next",
                        ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched2.drain()
            finally:
                await sched2.close()
        finally:
            raw_sqlite._connection.set_trace_callback(None)
            await storage.close()
        return statements

    import re

    def _shape(stmts: list[str]) -> list[str]:
        return [re.sub(r"'[^']*'", "?", s) for s in stmts]

    plain_sql = _shape(await _run_session(lambda s: s, "plain.db"))
    wrapped_sql = _shape(await _run_session(ProvenanceEventStore, "wrapped.db"))
    # Wrapped store never runs more SQL on the live scheduler path.
    counts = (len(plain_sql), len(wrapped_sql))
    assert len(wrapped_sql) <= len(plain_sql), counts

    # Deterministic hot-path trace: identical SQL statements, zero extras.
    async def _store_ops_trace(wrap_store: Any, name: str) -> list[str]:
        raw = SQLiteEventStore(str(tmp_path / name))
        st: Any = wrap_store(raw)
        trace: list[str] = []
        raw._connection.set_trace_callback(
            lambda q: trace.append(" ".join(q.split()))
        )
        try:
            evs, _ = _build_case(
                [
                    ([("call_0", "read", "")], ("late",), []),
                    ([("call_0", "read", "")], ("sync",), ["ok"]),
                ],
            )
            trace.clear()
            ep, sq, _ = await st.attach_writer("s_hot", force=True)
            await st.append("s_hot", ep, sq + 1, evs)
            await st.load_surface("s_hot")
            ep, sq, _ = await st.attach_writer("s_hot", force=True)
            rep = repair_events(await st.load_recovery("s_hot")).events
            await st.append("s_hot", ep, sq + 1, rep)
            surf = await st.load_surface("s_hot")
            proj = ProjectionState(
                session_id="s_hot",
                config=LoopConfig(system_prompt="s"),
                tools=(),
                turn=3,
            )
            proj.seed(surf)
            pair_with_provenance(
                "s_hot",
                proj.project(turn=3, step=1).request.messages,
                registry=TOOL_PROVENANCE,
            )
            return _shape(trace)
        finally:
            raw._connection.set_trace_callback(None)
            TOOL_PROVENANCE.evict("s_hot")
            res = st.close()
            if hasattr(res, "__await__"):
                await res

    t_plain = await _store_ops_trace(lambda s: s, "hot_plain.db")
    t_wrapped = await _store_ops_trace(ProvenanceEventStore, "hot_wrapped.db")
    assert t_plain == t_wrapped
    # Direct probe: pair_with_provenance itself issues zero SQL statements.
    raw_sqlite = SQLiteEventStore(str(tmp_path / "direct.db"))
    store = ProvenanceEventStore(raw_sqlite)
    hits: list[str] = []
    raw_sqlite._connection.set_trace_callback(hits.append)
    try:
        reg = TOOL_PROVENANCE
        evs, _ = _build_case([([("c0", "read", "")], ("sync",), ["hello"])])
        ep, sq, _ = await store.attach_writer("s0", force=True)
        await store.append("s0", ep, sq + 1, evs)
        surf = await store.load_surface("s0")
        hits.clear()
        pair_with_provenance(
            "s0",
            (
                Message(
                    role="assistant",
                    tool_calls=(
                        ToolCall("c0", "read", "{}", operation_id="op_1_0"),
                    ),
                ),
                Message(
                    role="tool",
                    tool_call_id="c0",
                    name="read",
                    content="hello::s1_0",
                ),
            ),
            registry=reg,
        )
        assert hits == []
        assert len(surf) > 0
    finally:
        raw_sqlite._connection.set_trace_callback(None)
        TOOL_PROVENANCE.evict("s0")
        await store.close()


# ---------------------------------------------------------------------------
# Exhaustive bounded + randomized differential check against exact DP oracle
# ---------------------------------------------------------------------------


def _cid_for(cid_mode: str, i: int) -> str:
    if cid_mode == "reuse":
        return f"call_{i}"
    if cid_mode == "empty":
        return ""
    return f"c{i}"


def _one_turn_specs() -> list[list[_TurnSpec]]:
    out: list[list[_TurnSpec]] = []
    for k in (1, 2, 3):
        for fates in itertools.product(("sync", "late", "lost"), repeat=k):
            for cid_mode in ("reuse", "unique", "empty"):
                eff_k = 1 if cid_mode == "empty" else k
                f = fates[:eff_k]
                calls = [
                    (_cid_for(cid_mode, i), "read", "") for i in range(eff_k)
                ]
                texts = [f"t1_out_{i}" for i in range(f.count("sync"))]
                out.append([(calls, f, texts)])
    return out


def _turn_calls(
    cid_mode: str, prefix: str, k: int
) -> list[tuple[str, str, str]]:
    return [
        (
            f"call_{i}" if cid_mode == "reuse" else f"{prefix}{i}",
            "read" if i % 2 == 0 else "bash",
            "",
        )
        for i in range(k)
    ]


def _two_turn_fate_pair(
    k1: int, k2: int, cid_mode: str
) -> list[list[_TurnSpec]]:
    out: list[list[_TurnSpec]] = []
    c1 = _turn_calls(cid_mode, "a", k1)
    c2 = _turn_calls(cid_mode, "b", k2)
    for f1 in itertools.product(("sync", "late", "lost"), repeat=k1):
        for f2 in itertools.product(("sync", "late", "lost"), repeat=k2):
            t1 = [f"t1_{i}" for i in range(f1.count("sync"))]
            t2 = [f"t2_{i}" for i in range(f2.count("sync"))]
            out.append([(c1, f1, t1), (c2, f2, t2)])
    return out


def _two_turn_specs() -> list[list[_TurnSpec]]:
    return [
        spec
        for k1, k2 in itertools.product((1, 2), repeat=2)
        for cid_mode in ("reuse", "unique")
        for spec in _two_turn_fate_pair(k1, k2, cid_mode)
    ]


def _random_specs(count: int = 200) -> list[list[_TurnSpec]]:
    rng = random.Random(42)
    out: list[list[_TurnSpec]] = []
    for _ in range(count):
        turns: list[_TurnSpec] = []
        for t in range(rng.randint(1, 4)):
            k = rng.randint(1, 3)
            fates = tuple(
                rng.choice(("sync", "late", "lost")) for _ in range(k)
            )
            calls = [
                (f"call_{i}", rng.choice(("read", "bash")), "")
                for i in range(k)
            ]
            texts = [
                "[UNCERTAIN_EFFECT_HANGING]\nreal log"
                if rng.random() < 0.2
                else f"sync_{t}_{i}"
                for i in range(fates.count("sync"))
            ]
            turns.append((calls, fates, texts))
        out.append(turns)
    return out


def _check_retained_turn_blocks(
    out: tuple[Message, ...], truth: dict[str, tuple[int, str]]
) -> None:
    t2_assistants = [
        m
        for m in out
        if m.role == "assistant"
        and any(str(c.operation_id).startswith("op_2_") for c in m.tool_calls)
    ]
    for am in t2_assistants:
        a_pos = out.index(am)
        block = {
            t.tool_call_id: t
            for t in out[a_pos + 1 : a_pos + 1 + len(am.tool_calls)]
        }
        for call in am.tool_calls:
            emitted = block[call.call_id]
            expected = truth[call.operation_id or ""][1]
            if expected == "__MISSING__":
                assert emitted.content == INTERRUPTED_TOOL_RESULT
            elif expected != "__HANGING__":
                assert emitted.content == expected
            else:
                assert emitted.content != INTERRUPTED_TOOL_RESULT
                assert emitted.tool_call_id == call.call_id


async def test_epoch_cut_orphan_late_results_differential(
    tmp_path: Path,
) -> None:
    """Post-EPOCH surfaces retaining turn-2 calls alongside turn-1 late orphans."""
    reg = ToolProvenanceRegistry()
    specs_list = [
        spec
        for k1, k2 in ((1, 1), (1, 2), (2, 1))
        for spec in _two_turn_fate_pair(k1, k2, "reuse")
    ]
    for idx, spec in enumerate(specs_list):
        sid = f"sess_epoch_diff_{idx}"
        raw, truth = await _run_logged(
            tmp_path / "epoch_diff.db", sid, spec, reg, epoch_cut=True
        )
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        assert pair_with_provenance(sid, out, registry=reg) is out
        _check_retained_turn_blocks(out, truth)
        reg.evict(sid)
    assert len(specs_list) >= 30


async def test_bounded_and_random_differential_against_exact_dp(
    tmp_path: Path,
) -> None:
    specs_list = _one_turn_specs() + _two_turn_specs() + _random_specs(200)
    reg = ToolProvenanceRegistry()
    healthy_hits = 0
    t0 = time.perf_counter()
    for idx, spec in enumerate(specs_list):
        sid = f"sess_diff_{idx}"
        raw, truth = await _run_logged(tmp_path / "diff.db", sid, spec, reg)
        if pair_with_provenance(sid, raw, registry=reg) is raw:
            healthy_hits += 1
        has_empty = any(c[0] == "" for turns in spec for c in turns[0])
        _check_i2_i5_i6(sid, raw, truth, reg, check_indel=not has_empty)
        reg.evict(sid)
    elapsed = time.perf_counter() - t0
    assert len(specs_list) >= 500
    assert healthy_hits > 0
    print(
        f"\nDifferential check: {len(specs_list)} states "
        f"({healthy_hits} healthy identity hits) in {elapsed:.2f}s"
    )


def _ab_user(turn: int, text: str) -> NewEvent:
    return NewEvent(
        EventType.USER_MESSAGE,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload={
            "input_id": f"in_{turn}",
            "message": {"role": "user", "content": text},
        },
    )


def _ab_asst(
    turn: int, attempt: int, tag: str | None, op: str | None
) -> NewEvent:
    calls = (
        [
            {
                "call_id": "call_0",
                "name": "read",
                "arguments": f'{{"p":"{tag}"}}',
                "operation_id": op,
            }
        ]
        if tag is not None
        else []
    )
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        turn,
        2,
        attempt=attempt,
        surface_op=SurfaceOp.APPEND,
        payload={
            "finish_reason": "tool_calls" if calls else "stop",
            "message": {
                "role": "assistant",
                "content": "" if calls else "plain retry",
                "tool_calls": calls,
            },
        },
    )


def _ab_result(
    commit_turn: int, origin_turn: int, tag: str, op: str | None
) -> NewEvent:
    body = f"out_{tag}"
    return NewEvent(
        EventType.TOOL_RESULT,
        commit_turn,
        3,
        surface_op=SurfaceOp.APPEND,
        payload={
            "call_id": "call_0",
            "operation_id": op,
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


def _ab_op(tag: str, op_mode: str) -> str | None:
    return f"op_{tag}" if op_mode == "with_op" else None


def _ab_retry(
    retry_kind: str, op_mode: str, want: list[tuple[str, str]]
) -> list[NewEvent]:
    if retry_kind == "text":
        return [_ab_asst(1, 1, None, None)]
    if retry_kind != "tool_call":
        return []
    op_retry = _ab_op("retry", op_mode)
    if op_retry is not None:
        want.append(("att1", "out_att1"))
    else:
        # Visible attempts consume unannotated slots in surface FIFO order,
        # matching repair_events and load_surface replay identically.
        want[0] = ("att0", "out_att1")
        want.append(("att1", "lost"))
    return [
        _ab_asst(1, 1, "att1", op_retry),
        _ab_result(1, 1, "att1", op_retry),
    ]


def _ab_scenario(
    op_mode: str, retry_kind: str, f_att: str, f_t2: str
) -> tuple[list[NewEvent], list[tuple[str, str]]]:
    op_att = _ab_op("att", op_mode)
    op_t2 = _ab_op("t2", op_mode)
    want = [("att0", "lost" if f_att == "lost" else "out_att0")]
    evs = [_ab_user(1, "q1"), _ab_asst(1, 0, "att0", op_att)]
    if f_att == "sync":
        evs.append(_ab_result(1, 1, "att0", op_att))
    evs.extend(_ab_retry(retry_kind, op_mode, want))
    evs.extend([_ab_user(2, "q2"), _ab_asst(2, 1, "t2", op_t2)])
    want.append(("t2", "lost" if f_t2 == "lost" else "out_t2"))
    if f_t2 == "sync":
        evs.append(_ab_result(2, 2, "t2", op_t2))
    if f_att == "late":
        evs.append(_ab_result(3, 1, "att0", op_att))
    if f_t2 == "late":
        evs.append(_ab_result(3, 2, "t2", op_t2))
    return evs, want


def _ab_check(
    out: tuple[Message, ...],
    boot_want: list[tuple[str, str]],
    want: list[tuple[str, str]],
) -> None:
    _validate_all_protocols(out)
    expected = boot_want + [
        (tag, INTERRUPTED_TOOL_RESULT if body == "lost" else body)
        for tag, body in want
    ]
    asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
    assert len(asst_pos) == len(expected)
    for pos, (tag, body) in zip(asst_pos, expected, strict=True):
        am, tm = out[pos], out[pos + 1]
        assert am.tool_calls[0].arguments == f'{{"p":"{tag}"}}'
        assert tm.role == "tool"
        assert tm.tool_call_id == am.tool_calls[0].call_id
        assert tm.content == body


async def test_multi_attempt_and_bootstrap_reused_call_id_differential(
    tmp_path: Path,
) -> None:
    """Index attempt order and bootstrap offset must match ProjectionState 1:1."""
    reg = ToolProvenanceRegistry()
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "attempt_boot.db")), reg
    )
    boot = (
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"boot"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content="out_boot",
        ),
    )
    cases = 0
    try:
        for op_mode, boot_want, retry_kind in itertools.product(
            ("no_op", "with_op"),
            ([], [("boot", "out_boot")]),
            ("none", "text", "tool_call"),
        ):
            for f_att, f_t2 in itertools.product(
                ("sync", "late", "lost"), repeat=2
            ):
                if retry_kind == "tool_call" and f_att != "lost":
                    continue  # attempt 0 never dispatched tools
                cases += 1
                sid = f"s_ab_{cases}"
                evs, want = _ab_scenario(op_mode, retry_kind, f_att, f_t2)
                ep, sq, _ = await store.attach_writer(sid, force=True)
                await store.append(sid, ep, sq + 1, evs)
                proj = ProjectionState(
                    session_id=sid,
                    config=LoopConfig(
                        system_prompt="sys",
                        bootstrap_messages=boot if boot_want else (),
                    ),
                    tools=(),
                    turn=3,
                )
                proj.seed(await store.load_surface(sid))
                raw = proj.project(turn=3, step=1).request.messages
                out = pair_with_provenance(sid, raw, registry=reg)
                _ab_check(out, boot_want, want)
                assert pair_with_provenance(sid, out, registry=reg) is out
                reg.evict(sid)
                proj.seed(await store.load_surface(sid))
                replay_raw = proj.project(turn=3, step=1).request.messages
                replay_out = pair_with_provenance(sid, replay_raw, registry=reg)
                assert replay_out == out, f"{sid} replay diverged from live"
                reg.evict(sid)
    finally:
        await store.close()
    assert cases == 84


async def test_bootstrap_identical_few_shot_idempotency_differential(
    tmp_path: Path,
) -> None:
    """Few-shot tool bodies equal to real results must stay pinned and f=f∘f."""
    reg = ToolProvenanceRegistry()
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "boot_idem.db")), reg
    )
    cases = 0
    try:
        for op_mode, n_boot, f_t1, f_t2 in itertools.product(
            ("no_op", "with_op"),
            (1, 2),
            ("sync", "late", "lost"),
            ("sync", "late", "lost"),
        ):
            cases += 1
            sid = f"s_bid_{cases}"
            op_1, op_2 = _ab_op("1", op_mode), _ab_op("2", op_mode)
            evs = [
                _ab_user(1, "q1"),
                _ab_asst(1, 0, "t1", op_1),
            ]
            if f_t1 == "sync":
                evs.append(_ab_result(1, 1, "t1", op_1))
            evs.extend([_ab_user(2, "q2"), _ab_asst(2, 0, "t2", op_2)])
            if f_t2 == "sync":
                evs.append(_ab_result(2, 2, "t2", op_2))
            evs.append(_ab_user(3, "q3"))
            if f_t1 == "late":
                evs.append(_ab_result(3, 1, "t1", op_1))
            if f_t2 == "late":
                evs.append(_ab_result(3, 2, "t2", op_2))
            ep, sq, _ = await store.attach_writer(sid, force=True)
            await store.append(sid, ep, sq + 1, evs)
            boot: list[Message] = []
            for _ in range(n_boot):
                boot.extend(
                    [
                        Message(
                            role="assistant",
                            tool_calls=(ToolCall("call_0", "read", "{}"),),
                        ),
                        Message(
                            role="tool",
                            tool_call_id="call_0",
                            name="read",
                            content="out_t1",  # identical to real T1 output
                        ),
                    ]
                )
            proj = ProjectionState(
                session_id=sid,
                config=LoopConfig(
                    system_prompt="sys", bootstrap_messages=tuple(boot)
                ),
                tools=(),
                turn=4,
            )
            proj.seed(await store.load_surface(sid))
            raw = proj.project(turn=4, step=1).request.messages
            out = pair_with_provenance(sid, raw, registry=reg)
            assert pair_with_provenance(sid, out, registry=reg) is out, sid
            _validate_all_protocols(out)
            # Bootstrap messages at the head must be untouched objects.
            for idx in range(1, 1 + len(boot)):
                assert out[idx] is raw[idx], sid
            asst_pos = [i for i, m in enumerate(out) if m.tool_calls][n_boot:]
            assert len(asst_pos) == 2
            for pos, fate, tag in (
                (asst_pos[0], f_t1, "out_t1"),
                (asst_pos[1], f_t2, "out_t2"),
            ):
                want = INTERRUPTED_TOOL_RESULT if fate == "lost" else tag
                assert out[pos + 1].content == want, sid
            reg.evict(sid)
    finally:
        await store.close()
    assert cases == 36


_LOW_ENTROPY_BODIES = ("", "ok", "done", "{}", INTERRUPTED_TOOL_RESULT)


def _le_cid(turn: int, k: int, idx: int, cid_mode: str) -> str:
    if cid_mode == "reuse":
        return f"call_{idx % 2}"
    if cid_mode == "blank" and idx == 0:
        return " "
    return f"c_{turn}_{k}_{idx}"


def _le_call(
    turn: int, k: int, idx: int, op_mode: str, cid_mode: str
) -> dict[str, Any]:
    op = _ab_op(f"{turn}_{k}_{idx}", op_mode)
    return {
        "call_id": _le_cid(turn, k, idx, cid_mode),
        "name": "read" if idx % 2 == 0 else "bash",
        "arguments": "{}",
        **({"operation_id": op} if op else {}),
    }


def _le_result_event(
    commit_turn: int, origin_turn: int, call: dict[str, Any], body: str
) -> NewEvent:
    return NewEvent(
        EventType.TOOL_RESULT,
        commit_turn,
        2,
        surface_op=SurfaceOp.APPEND,
        payload={
            "call_id": call["call_id"],
            **(
                {"operation_id": call["operation_id"]}
                if "operation_id" in call
                else {}
            ),
            "origin_turn": origin_turn,
            "origin_step": 2,
            "message": {
                "role": "tool",
                "content": body,
                "name": call["name"],
                "tool_call_id": call["call_id"],
            },
            "outcome": {"kind": "completed", "content": body},
        },
    )


def _le_turn_events(
    turn: int,
    calls: list[dict[str, Any]],
    fates: tuple[str, ...],
    bodies: list[str],
    perm: tuple[int, ...],
) -> list[NewEvent]:
    evs: list[NewEvent] = [
        _ab_user(turn, f"u{turn}"),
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
                    "tool_calls": calls,
                },
            },
        ),
    ]
    sync_idxs = [i for i, f in enumerate(fates) if f == "sync"]
    for pos, dst in enumerate(perm):
        i = sync_idxs[dst]
        evs.append(_le_result_event(turn, turn, calls[i], bodies[pos]))
    if "late" not in fates:
        evs.append(
            NewEvent(
                EventType.TURN_END, turn, 2, payload={"status": "completed"}
            )
        )
    return evs


def _le_boot(boot_mode: str) -> tuple[Message, ...]:
    if boot_mode == "no_boot":
        return ()
    demo_asst = Message(
        role="assistant",
        tool_calls=(ToolCall("call_0", "read", "{}"),),
    )
    demo_tool = Message(
        role="tool", tool_call_id="call_0", name="read", content="ok"
    )
    if boot_mode == "conv_boot":
        return (Message(role="user", content="demo"), demo_asst, demo_tool)
    return (demo_asst, demo_tool)


def _le_random_case(
    rng: random.Random, op_mode: str, cid_mode: str
) -> tuple[list[NewEvent], int]:
    n_turns = rng.randint(2, 3)
    evs: list[NewEvent] = []
    late: list[tuple[int, dict[str, Any], str]] = []
    total_calls = 0
    for t in range(1, n_turns + 1):
        k = rng.randint(1, 2)
        calls = [_le_call(t, k, i, op_mode, cid_mode) for i in range(k)]
        fates = tuple(rng.choice(("sync", "late", "lost")) for _ in range(k))
        n_sync = fates.count("sync")
        bodies = [rng.choice(_LOW_ENTROPY_BODIES) for _ in range(n_sync)]
        perm = tuple(rng.sample(range(n_sync), n_sync))
        evs.extend(_le_turn_events(t, calls, fates, bodies, perm))
        for i, fate in enumerate(fates):
            if fate == "late":
                late.append((t, calls[i], rng.choice(_LOW_ENTROPY_BODIES)))
        total_calls += k
    evs.append(_ab_user(n_turns + 1, "tail"))
    for t, call, body in late:
        evs.append(_le_result_event(n_turns + 1, t, call, body))
    return evs, total_calls


def _le_check_dp(
    sid: str,
    raw: tuple[Message, ...],
    out: tuple[Message, ...],
    evs: list[NewEvent],
    op_mode: str,
    boot_mode: str,
) -> None:
    if op_mode != "with_op" or boot_mode != "no_boot":
        return
    committed_ops = [
        str(e.payload["operation_id"])
        for e in evs
        if e.event_type == EventType.TOOL_RESULT
    ]
    tool_indices = [j for j, m in enumerate(raw) if m.role == "tool"]
    owners_a = {
        j: next(
            a_idx
            for a_idx, am in enumerate(raw)
            if am.role == "assistant"
            and any(c.operation_id == op for c in am.tool_calls)
        )
        for j, op in zip(tool_indices, committed_ops, strict=True)
    }
    assert _indel(raw, out) == _exact_min_indel_dp(raw, owners_a), sid


def _le_verify(
    sid: str,
    raw: tuple[Message, ...],
    out: tuple[Message, ...],
    boot: tuple[Message, ...],
    total_calls: int,
) -> None:
    _validate_all_protocols(out)
    boot_end = 1 + len(boot)
    for b_i in range(1, boot_end):
        assert out[b_i] is raw[b_i], f"{sid} bootstrap mutated"
    raw_tool_ids = {id(m) for m in raw[boot_end:] if m.role == "tool"}
    in_real = sorted(
        (m.name or "", m.content or "")
        for m in raw[boot_end:]
        if m.role == "tool"
    )
    out_real = sorted(
        (m.name or "", m.content or "")
        for m in out[boot_end:]
        if m.role == "tool" and id(m) in raw_tool_ids
    )
    assert in_real == out_real, f"{sid} real results altered"
    synthetic = sum(
        1
        for m in out[boot_end:]
        if m.role == "tool" and id(m) not in raw_tool_ids
    )
    assert all(
        m.content == INTERRUPTED_TOOL_RESULT
        for m in out[boot_end:]
        if m.role == "tool" and id(m) not in raw_tool_ids
    ), f"{sid} unexpected rewritten tool message"
    assert synthetic >= 0
    n_slots = sum(
        len(m.tool_calls) for m in out[boot_end:] if m.role == "assistant"
    )
    assert n_slots == total_calls


async def test_low_entropy_outputs_differential_idempotency_and_dp(
    tmp_path: Path, caplog: Any
) -> None:
    """Low-entropy repeated outputs ('', 'ok', 'done', '{}') preserve I1-I6."""
    import logging

    reg = ToolProvenanceRegistry(max_sessions=2048)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    sql = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / "low_entropy.db")), reg
    )
    rng = random.Random(2026)
    caplog.set_level(logging.WARNING)
    configs = itertools.product(
        ("with_op", "no_op"),
        ("no_boot", "boot", "conv_boot"),
        ("reuse", "unique"),
    )
    cases = 0
    try:
        for op_mode, boot_mode, cid_mode in configs:
            for _trial in range(80):
                cases += 1
                sid = f"s_le_{cases}"
                st = sql if cases % 15 == 0 else mem
                evs, total_calls = _le_random_case(rng, op_mode, cid_mode)
                ep, sq, _ = await st.attach_writer(sid, force=True)
                await st.append(sid, ep, sq + 1, evs)
                boot = _le_boot(boot_mode)
                if boot and cases % 2 == 0:
                    reg.set_bootstrap(sid, boot)
                proj = ProjectionState(
                    session_id=sid,
                    config=LoopConfig(
                        system_prompt="sys", bootstrap_messages=boot
                    ),
                    tools=(),
                    turn=99,
                )
                proj.seed(await st.load_surface(sid))
                raw = proj.project(turn=99, step=1).request.messages
                out = pair_with_provenance(sid, raw, registry=reg)
                caplog.clear()
                out2 = pair_with_provenance(sid, out, registry=reg)
                out3 = pair_with_provenance(sid, out2, registry=reg)
                assert out2 is out, f"{sid} pass2 not identity"
                assert out3 is out, f"{sid} pass3 not identity"
                assert not caplog.records, f"{sid} unexpected warnings"
                _le_verify(sid, raw, out, boot, total_calls)
                _le_check_dp(sid, raw, out, evs, op_mode, boot_mode)
                reg.evict(sid)
    finally:
        await sql.close()
    assert cases == 960


def _all_ok_events(op_mode: str, fates: tuple[str, ...]) -> list[NewEvent]:
    evs: list[NewEvent] = []
    late: list[tuple[int, dict[str, Any]]] = []
    for t, fate in enumerate(fates, start=1):
        call = _le_call(t, 1, 0, op_mode, "reuse")
        bodies = ["ok"] if fate == "sync" else []
        perm = (0,) if fate == "sync" else ()
        evs.extend(_le_turn_events(t, [call], (fate,), bodies, perm))
        if fate == "late":
            late.append((t, call))
    evs.append(_ab_user(4, "u4"))
    for t, call in late:
        evs.append(_le_result_event(4, t, call, "ok"))
    return evs


async def test_all_identical_ok_three_turn_exhaustive(tmp_path: Path) -> None:
    """All 3-turn sync/late combinations where every tool returns 'ok'."""
    del tmp_path
    reg = ToolProvenanceRegistry(max_sessions=256)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    cases = 0
    combos = itertools.product(
        ("with_op", "no_op"),
        ("no_boot", "boot", "conv_boot"),
        itertools.product(("sync", "late"), repeat=3),
    )
    for op_mode, boot_mode, fates in combos:
        if "late" not in fates:
            continue
        cases += 1
        sid = f"s_allok_{cases}"
        ep, sq, _ = await mem.attach_writer(sid, force=True)
        await mem.append(sid, ep, sq + 1, _all_ok_events(op_mode, fates))
        boot = _le_boot(boot_mode)
        if boot and cases % 2 == 0:
            reg.set_bootstrap(sid, boot)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=5,
        )
        proj.seed(await mem.load_surface(sid))
        raw = proj.project(turn=5, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        assert pair_with_provenance(sid, out, registry=reg) is out, sid
        _validate_all_protocols(out)
        for b_i in range(1, 1 + len(boot)):
            assert out[b_i] is raw[b_i], f"{sid} bootstrap mutated"
        boot_blocks = sum(1 for m in boot if m.tool_calls)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 3 + boot_blocks
        assert all(out[pos + 1].content == "ok" for pos in asst_pos), sid
        reg.evict(sid)
    assert cases == 42


async def test_post_epoch_orphan_placeholder_low_entropy_differential(
    tmp_path: Path,
) -> None:
    """Pre-EPOCH orphan recovery markers vs retained turn sharing call_0."""
    reg = ToolProvenanceRegistry(max_sessions=256)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    hanging = (
        "[UNCERTAIN_EFFECT_HANGING]\nProcess recovery found a Tool Call "
        "without a committed result; effects are unknown"
    )
    combos = itertools.product(
        (hanging, INTERRUPTED_TOOL_RESULT, "[skipped]\nInterrupted"),
        ("with_op", "raw_origin"),
        ("missing", "sync_ok", "late_ok"),
    )
    cases = 0
    for orphan_body, op_mode, t2_fate in combos:
        cases += 1
        sid = f"s_pe_orphan_{cases}"
        orphan_meta: dict[str, Any] = (
            {"operation_id": "op_1_0"}
            if op_mode == "with_op"
            else {"origin_turn": 1, "origin_step": 2}
        )
        evs: list[NewEvent] = [
            NewEvent(
                EventType.COMPACTION,
                1,
                1,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "folded t1"},
            ),
            _ab_user(2, "q2"),
            _ab_asst(2, 0, "t2", _ab_op("2", "with_op")),
            _ab_user(3, "q3"),
            NewEvent(
                EventType.TOOL_RESULT,
                3,
                2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "call_0",
                    **orphan_meta,
                    "message": {
                        "role": "tool",
                        "content": orphan_body,
                        "name": "read",
                        "tool_call_id": "call_0",
                    },
                    "outcome": {"kind": "skipped", "content": orphan_body},
                },
            ),
        ]
        if t2_fate != "missing":
            commit_turn = 2 if t2_fate == "sync_ok" else 3
            evs.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    commit_turn,
                    3,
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
                )
            )
        ep, sq, _ = await mem.attach_writer(sid, force=True)
        await mem.append(sid, ep, sq + 1, evs)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=4,
        )
        proj.seed(await mem.load_surface(sid))
        raw = proj.project(turn=4, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        assert pair_with_provenance(sid, out, registry=reg) is out, sid
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == 1
        want = INTERRUPTED_TOOL_RESULT if t2_fate == "missing" else "ok"
        assert out[asst_pos[0] + 1].content == want, sid
        reg.evict(sid)
    assert cases == 18


def _rej_align_events(
    op_mode: str, t2_fate: str, rej_turn: int
) -> tuple[list[NewEvent], list[NewEvent]]:
    full_evs: list[NewEvent] = []
    late_evs: list[NewEvent] = []
    for t in (1, 2, 3):
        call = _le_call(t, 1, 0, op_mode, "reuse")
        full_evs.append(_ab_user(t, f"q{t}"))
        full_evs.append(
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
                        "tool_calls": [call],
                    },
                },
            )
        )
        if t == rej_turn:
            full_evs.append(
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    t,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                )
            )
        elif t == 2 and t2_fate == "late":
            late_evs.append(_le_result_event(4, t, call, "ok"))
        elif not (t == 2 and t2_fate == "lost"):
            body = "done" if t != 2 else "ok"
            full_evs.append(_le_result_event(t, t, call, body))
    return full_evs, late_evs


async def test_rejected_steps_cold_surface_partial_alignment_differential(
    tmp_path: Path,
) -> None:
    """Cold surface lacking TOOL_BATCH_REJECTED must still align healthy op:."""
    del tmp_path
    reg = ToolProvenanceRegistry(max_sessions=256)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    combos = itertools.product(
        ("with_op", "no_op"),
        ("no_boot", "boot"),
        ("sync", "late", "lost"),
        (0, 1, 2),
    )
    cases = 0
    for op_mode, boot_mode, t2_fate, rej_turn in combos:
        cases += 1
        sid = f"s_rej_align_{cases}"
        full_evs, late_evs = _rej_align_events(op_mode, t2_fate, rej_turn)
        ep, sq, _ = await mem.attach_writer(sid, force=True)
        await mem.append(sid, ep, sq + 1, full_evs)
        committed = await mem.load_recovery(sid)
        surface_only = [e for e in committed if e.surface_op != SurfaceOp.NONE]
        reg.reset(sid).feed(surface_only)
        if late_evs:
            await mem.append(sid, ep, committed[-1].seq + 1, late_evs)
        boot = _le_boot(boot_mode)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=5,
        )
        proj.seed(await mem.load_recovery(sid))
        raw = proj.project(turn=5, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        expected_blocks = 3 - int(rej_turn > 0) + len(boot) // 2
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        assert len(asst_pos) == expected_blocks, sid
        event_pos = asst_pos[len(boot) // 2 :]
        t2_want = "ok" if t2_fate != "lost" else INTERRUPTED_TOOL_RESULT
        want_by_rej = {
            0: ["done", t2_want, "done"],
            1: [t2_want, "done"],
            2: ["done", "done"],
            3: ["done", t2_want],
        }
        assert [out[pos + 1].content for pos in event_pos] == want_by_rej[
            rej_turn
        ], sid
        reg.evict(sid)
    assert cases == 36


def _rej_fuzz_events(
    rng: random.Random, op_mode: str
) -> tuple[
    list[NewEvent], list[tuple[int, dict[str, Any], str]], list[str], int
]:
    evs: list[NewEvent] = []
    late: list[tuple[int, dict[str, Any], str]] = []
    expected: list[str] = []
    n_turns = rng.randint(2, 5)
    for t in range(1, n_turns + 1):
        fate = rng.choice(("sync", "sync", "late", "lost", "rejected"))
        body = rng.choice(_LOW_ENTROPY_BODIES)
        call = _le_call(t, 1, 0, op_mode, "reuse")
        evs.append(_ab_user(t, f"q{t}"))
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
                        "tool_calls": [call],
                    },
                },
            )
        )
        if fate == "rejected":
            evs.append(
                NewEvent(
                    EventType.TOOL_BATCH_REJECTED,
                    t,
                    2,
                    surface_op=SurfaceOp.NONE,
                    payload={"issues": [], "executed": False},
                )
            )
            continue
        if fate == "sync":
            evs.append(_le_result_event(t, t, call, body))
        elif fate == "late":
            late.append((t, call, body))
        expected.append(INTERRUPTED_TOOL_RESULT if fate == "lost" else body)
    return evs, late, expected, n_turns


async def test_noop_rejected_bootstrap_low_entropy_fuzz() -> None:
    """Bootstrap 'ok' + rejected steps + repeated outputs must never steal."""
    reg = ToolProvenanceRegistry(max_sessions=512)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    rng = random.Random(1313)
    for case in range(160):
        op_mode = "with_op" if case % 2 == 0 else "no_op"
        boot = _le_boot(("no_boot", "boot", "conv_boot")[case % 3])
        sid = f"s_rej_fuzz_{case}"
        evs, late, expected, n_turns = _rej_fuzz_events(rng, op_mode)
        ep, sq, _ = await mem.attach_writer(sid, force=True)
        await mem.append(sid, ep, sq + 1, evs)
        committed = await mem.load_recovery(sid)
        reg.reset(sid).feed(
            [e for e in committed if e.surface_op != SurfaceOp.NONE]
        )
        for t, call, body in late:
            last = (await mem.load_recovery(sid))[-1].seq
            await mem.append(
                sid,
                ep,
                last + 1,
                [_le_result_event(n_turns + 1, t, call, body)],
            )
        if boot and case % 2 == 0:
            reg.set_bootstrap(sid, boot)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=n_turns + 2,
        )
        proj.seed(await mem.load_recovery(sid))
        raw = proj.project(turn=n_turns + 2, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        _validate_all_protocols(out)
        assert pair_with_provenance(sid, out, registry=reg) is out, sid
        for b_i in range(1, 1 + len(boot)):
            assert out[b_i] is raw[b_i], f"{sid} bootstrap example mutated"
        boot_blocks = sum(1 for m in boot if m.tool_calls)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        event_pos = asst_pos[boot_blocks:]
        assert [out[p + 1].content for p in event_pos] == expected, sid
        reg.evict(sid)


def _conv_demo_asst(turn: int, op: str) -> NewEvent:
    call: dict[str, str] = {
        "call_id": "call_0",
        "name": "read",
        "arguments": "{}",
    }
    if op:
        call["operation_id"] = op
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        turn,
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


def _conv_demo_events(op_mode: str, f1: str, f2: str) -> list[NewEvent]:
    op1, op2 = ("op_1", "op_2") if op_mode == "with_op" else ("", "")
    c1: dict[str, Any] = {"call_id": "call_0", "name": "read"}
    c2: dict[str, Any] = {"call_id": "call_0", "name": "read"}
    if op1:
        c1["operation_id"] = op1
        c2["operation_id"] = op2
    evs = [_ab_user(1, "q1"), _conv_demo_asst(1, op1)]
    if f1 == "sync":
        evs.append(_le_result_event(1, 1, c1, "ok"))
    elif f1 == "rejected":
        evs.append(
            NewEvent(
                EventType.TOOL_BATCH_REJECTED,
                1,
                2,
                surface_op=SurfaceOp.NONE,
                payload={"issues": [], "executed": False},
            )
        )
    evs.extend([_ab_user(2, "q2"), _conv_demo_asst(2, op2)])
    if f2.startswith("sync"):
        evs.append(
            _le_result_event(2, 2, c2, "ok" if f2 == "sync_ok" else "R2")
        )
    if f1 == "late":
        evs.append(_le_result_event(3, 1, c1, "ok"))
    if f2 == "late":
        evs.append(_le_result_event(3, 2, c2, "R2"))
    return evs


async def test_conversational_bootstrap_multi_demo_exhaustive() -> None:
    """Multi-turn conversational bootstrap (user+asst+tool 'ok') vs real turns."""
    reg = ToolProvenanceRegistry(max_sessions=512)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    demo_pair = (
        Message(role="user", content="q1"),  # identical to real turn 1 user!
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="tool", tool_call_id="call_0", name="read", content="ok"),
    )
    boot = (*demo_pair, *demo_pair)
    cases = 0
    for op_mode, boot_mode, f1, f2 in itertools.product(
        ("no_op", "with_op"),
        ("unregistered", "registered"),
        ("sync", "late", "rejected"),
        ("sync_ok", "sync_r2", "late"),
    ):
        cases += 1
        sid = f"s_conv_ex_{cases}"
        evs = _conv_demo_events(op_mode, f1, f2)
        ep, sq, _ = await mem.attach_writer(sid, force=True)
        await mem.append(sid, ep, sq + 1, evs)
        committed = await mem.load_recovery(sid)
        await mem.load_surface(sid)
        if boot_mode == "registered":
            reg.set_bootstrap(sid, boot)
        proj = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys", bootstrap_messages=boot),
            tools=(),
            turn=4,
        )
        # Surface-only projection keeps rejected T1's assistant block.
        proj.seed([e for e in committed if e.surface_op != SurfaceOp.NONE])
        raw = proj.project(turn=4, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        assert pair_with_provenance(sid, out, registry=reg) is out, sid
        _validate_all_protocols(out)
        for b_i in range(1, 1 + len(boot)):
            assert out[b_i] is raw[b_i], f"{sid} bootstrap demo mutated"
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        event_pos = asst_pos[2:]
        want1 = "ok" if f1 in ("sync", "late") else INTERRUPTED_TOOL_RESULT
        want2 = {"sync_ok": "ok", "sync_r2": "R2", "late": "R2"}[f2]
        assert [out[p + 1].content for p in event_pos] == [want1, want2], sid
        reg.evict(sid)
    assert cases == 36


def _pend_led_call(turn: int, op_mode: str) -> dict[str, Any]:
    c: dict[str, Any] = {
        "call_id": "call_0",
        "name": "read",
        "arguments": "{}",
    }
    if op_mode == "with_op":
        c["operation_id"] = f"op_{turn}"
    return c


async def _pend_led_turns(
    commit: Any,
    op_mode: str,
    ledger_mode: str,
    fates: tuple[str, ...],
    bodies: tuple[str, ...],
) -> tuple[list[str], list[NewEvent]]:
    from nextloop import Completed
    from nextloop.events.outcome import outcome_event

    want: list[str] = []
    late_evs: list[NewEvent] = []
    await commit([_ab_user(1, "ok")])
    for t, fate in enumerate(fates, start=1):
        if t > 1:
            await commit([_ab_user(t, "ok")])
        c = _pend_led_call(t, op_mode)
        await commit([_conv_demo_asst(t, c.get("operation_id", ""))])
        body = bodies[t] if fate != "lost" else INTERRUPTED_TOOL_RESULT
        want.append(body)
        if fate == "sync":
            tc = ToolCall(
                "call_0", "read", "{}", operation_id=c.get("operation_id")
            )
            await commit([outcome_event(tc, Completed(body), turn=t, step=2)])
        elif ledger_mode == "ledger":
            await commit([_le_result_event(t, t, c, body)])
        elif fate == "late":
            late_evs.append(_le_result_event(4, t, c, body))
    return want, late_evs


async def _run_pend_led_case(
    mem: ProvenanceEventStore,
    reg: ToolProvenanceRegistry,
    sid: str,
    op_mode: str,
    ledger_mode: str,
    n_steers: int,
    fates: tuple[str, ...],
) -> None:
    from nextloop.events.project import compaction_events

    bodies = ("ok", "done", "R1", "R2")
    ep, sq, _ = await mem.attach_writer(sid, force=True)
    cursor = [sq + 1]

    async def commit(evs: Sequence[NewEvent]) -> None:
        committed = await mem.append(sid, ep, cursor[0], evs)
        cursor[0] += len(committed)

    want, late_evs = await _pend_led_turns(
        commit, op_mode, ledger_mode, fates, bodies
    )
    if ledger_mode == "ledger":
        surface: Sequence[Event] = list(await mem.load_surface(sid))
        cut = next(
            e.seq
            for e in surface
            if e.event_type == EventType.ASSISTANT_MESSAGE and e.turn == 2
        )
        comp_evs: Sequence[NewEvent] = compaction_events(
            "Midway summary",
            surface,
            turn=3,
            step=3,
            retained_from_seq=cut,
            ledger="Keep going",
        )
        await commit(comp_evs)
    else:
        await commit(late_evs)
    for s_idx in range(n_steers):
        await commit(
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    5 + s_idx,
                    0,
                    surface_op=SurfaceOp.NONE,
                    payload={"input_id": f"st_{s_idx}", "content": "ok"},
                )
            ]
        )
    surface = await mem.load_surface(sid)
    expected = want[1:] if ledger_mode == "ledger" else want
    for proj_turn in (3, 4):
        ps = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=proj_turn,
        )
        ps.seed(surface)
        raw = ps.project(turn=proj_turn, step=1).request.messages
        out = pair_with_provenance(sid, raw, registry=reg)
        assert pair_with_provenance(sid, out, registry=reg) is out, sid
        _validate_all_protocols(out)
        asst_pos = [i for i, m in enumerate(out) if m.tool_calls]
        got = [out[p + 1].content for p in asst_pos]
        assert got == expected, f"{sid} turn={proj_turn}: {got} != {expected}"


async def test_pending_inputs_and_ledger_compaction_differential() -> None:
    """Pending INPUT_ACCEPTED steers + Ledger mid-turn compaction vs real turns."""
    reg = ToolProvenanceRegistry(max_sessions=512)
    mem = ProvenanceEventStore(InMemoryEventStore(), reg)
    cases = 0
    for op_mode, ledger_mode, n_steers, fates in itertools.product(
        ("with_op", "no_op"),
        ("plain", "ledger"),
        (0, 1, 2),
        itertools.product(("sync", "late", "lost"), repeat=3),
    ):
        cases += 1
        sid = f"s_pend_led_{cases}"
        await _run_pend_led_case(
            mem, reg, sid, op_mode, ledger_mode, n_steers, fates
        )
        reg.evict(sid)
    assert cases == 324
