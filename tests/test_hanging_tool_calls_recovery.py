"""Regression tests for unclosed turns / dangling tool_calls after restart.

Reproduces the production incident where a session issued parallel tool calls
(2 consult_peer + 1 message_peer), the daemon restarted before tool/result or
turn/end was committed, the task was marked FAILED, and every subsequent turn
was rejected by OpenAI HTTP 400 because historical tool_calls had no responses.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    Completed,
    EventType,
    FinishReason,
    LoopConfig,
    Message,
    SQLiteEventStore,
    ToolCall,
    ToolSpec,
)
from nextloop.adapters.openai import OpenAIProvider
from nextloop.adapters.openai_responses import OpenAIResponsesProvider

from nika.config import ModelEntry
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.models.models import RoutingModelProvider
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import _extract_turns
from nika.skills.packs import SpecialistPack
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _validate_chat_messages(messages: list[dict[str, Any]]) -> None:
    """Fail with OpenAI's exact 400 error if tool_calls lack tool responses."""
    expected: list[str] = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            if expected:
                raise AssertionError(
                    f"unanswered before next assistant: {expected}"
                )
            expected = [str(tc["id"]) for tc in msg["tool_calls"]]
        elif role == "tool":
            cid = str(msg.get("tool_call_id", ""))
            if cid in expected:
                expected.remove(cid)
        elif expected:
            missing = ", ".join(expected)
            raise ValueError(
                "Invalid request: an assistant message with 'tool_calls' "
                "must be followed by tool messages responding to each "
                "'tool_call_id'. The following tool_call_ids did not have "
                f"response messages: {missing}"
            )
    if expected:
        missing = ", ".join(expected)
        raise ValueError(
            "Invalid request: an assistant message with 'tool_calls' "
            "must be followed by tool messages responding to each "
            "'tool_call_id'. The following tool_call_ids did not have "
            f"response messages: {missing}"
        )


def _validate_responses_input(items: list[dict[str, Any]]) -> None:
    pending: set[str] = set()
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            pending.add(str(item.get("call_id", "")))
        elif kind == "function_call_output":
            cid = str(item.get("call_id", ""))
            if cid not in pending:
                raise ValueError(
                    "Invalid request: function_call_output without "
                    f"function_call: {cid}"
                )
            pending.remove(cid)
    if pending:
        raise ValueError(
            "Invalid request: an assistant message with 'function_call' "
            "must be followed by 'function_call_output': "
            + ", ".join(sorted(pending))
        )


def _chat_tool_calls_sse(calls: list[tuple[str, str, str]]) -> bytes:
    deltas = [
        {
            "index": i,
            "id": cid,
            "type": "function",
            "function": {"name": name, "arguments": args},
        }
        for i, (cid, name, args) in enumerate(calls)
    ]
    chunk = {
        "choices": [
            {
                "delta": {"tool_calls": deltas},
                "finish_reason": "tool_calls",
            }
        ]
    }
    return (f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n").encode()


def _chat_text_sse(text: str) -> bytes:
    chunk = {
        "choices": [{"delta": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return (f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n").encode()


def _open_turns(db_path: Path, session_id: str) -> list[int]:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT summary_json FROM session_meta WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return []
        return list(json.loads(row[0]).get("open_turns") or [])
    finally:
        conn.close()


def _packs(*tool_names: str) -> dict[SpecialistId, SpecialistPack]:
    tools = frozenset(tool_names)
    return {
        spec: SpecialistPack(
            specialist=spec,
            tools=tools,
            skills=(),
            loop_config=LoopConfig(system_prompt=str(spec)),
        )
        for spec in (SpecialistId.MAIN, SpecialistId.CODER)
    }



async def _seed_killed_tool_turn(
    store: SQLiteEventStore,
    sid: str,
    *,
    turn: int = 1,
    input_id: str = "ev_turn42",
    prompt: str = "refactor turn 42",
    calls: tuple[tuple[str, str], ...] = (
        ("consult_peer:178", "consult_peer"),
        ("consult_peer:179", "consult_peer"),
        ("message_peer:180", "message_peer"),
    ),
) -> None:
    """Commit Turn N up to tool/call, then stop as if SIGKILLed mid-batch."""
    from nextloop import NewEvent, SurfaceOp

    epoch, last_seq, _ = await store.attach_writer(sid, force=True)
    drafts = [
        NewEvent(
            event_type=EventType.INPUT_ACCEPTED,
            turn=turn,
            step=0,
            payload={"input_id": input_id, "content": prompt},
        ),
        NewEvent(
            event_type=EventType.TURN_START, turn=turn, step=0, payload={}
        ),
        NewEvent(
            event_type=EventType.STEP_START, turn=turn, step=1, payload={}
        ),
        NewEvent(
            event_type=EventType.USER_MESSAGE,
            turn=turn,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": input_id,
                "message": {"role": "user", "content": prompt},
            },
        ),
        NewEvent(
            event_type=EventType.ASSISTANT_MESSAGE,
            turn=turn,
            step=1,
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
                            "operation_id": f"op_{i}",
                        }
                        for i, (cid, name) in enumerate(calls)
                    ],
                },
            },
        ),
        *[
            NewEvent(
                event_type=EventType.TOOL_CALL,
                turn=turn,
                step=1,
                payload={
                    "call_id": cid,
                    "name": name,
                    "arguments": "{}",
                    "operation_id": f"op_{i}",
                    "resources": [],
                },
            )
            for i, (cid, name) in enumerate(calls)
        ],
    ]
    await store.append(sid, epoch, last_seq + 1, drafts)

async def test_killed_tool_turn_failed_task_recovers_before_next_turn_400(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "restart.db"
    storage = build_ledger_store(db_path)
    runtime = NikaToolRuntime()
    call_ids = ["consult_peer:178", "consult_peer:179", "message_peer:180"]
    request_bodies: list[dict[str, Any]] = []

    def _openai_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        request_bodies.append(body)
        try:
            _validate_chat_messages(body["messages"])
        except ValueError as exc:
            return httpx.Response(400, json={"error": {"message": str(exc)}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_text_sse("recovered cleanly"),
        )

    backend = OpenAIProvider(
        model_id="gpt-test",
        base_url="https://api.test/v1",
        api_key="test-key",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler))
    backend._clients._external = client
    provider = RoutingModelProvider(
        models={"gpt-test": ModelEntry("gpt-test", "openai", "gpt-test")},
        backends={"gpt-test": backend},
        model_alias="gpt-test",
    )
    tk = "web:restart_hang"
    try:
        # Turn 42: task accepted, tool calls committed, then SIGKILL; daemon
        # shutdown handler marked the task FAILED without closing the turn.
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_turn42",
                "web",
                tk,
                "refactor turn 42",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await _seed_killed_tool_turn(storage.store, sid)
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.FAILED
        )

        events = await storage.store.load_recovery(sid)
        assert not any(e.event_type == EventType.TURN_END for e in events)
        assert not any(e.event_type == EventType.TOOL_RESULT for e in events)
        assert _open_turns(db_path, sid) == [1]

        # Turn 43: user clicks retry / sends a new message on this session.
        sched = NikaScheduler(
            make_scheduler_deps(storage, provider, runtime, packs=_packs())
        )
        try:
            next_task_id = await sched.ingest(
                IngressEnvelope(
                    "ev_turn43",
                    "web",
                    tk,
                    "continue",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
            settled = await storage.ledger.get_task(next_task_id)
            assert settled is not None
            assert settled.status == TaskStatus.DONE, settled.summary
        finally:
            await sched.close()

        assert _open_turns(db_path, sid) == []
        events = await storage.store.load_recovery(sid)
        turn1_results = [
            e
            for e in events
            if e.turn == 1 and e.event_type == EventType.TOOL_RESULT
        ]
        assert len(turn1_results) == 3
        assert any(
            e.turn == 1 and e.event_type == EventType.TURN_END for e in events
        )

        assert request_bodies
        tool_ids = {
            m["tool_call_id"]
            for m in request_bodies[0]["messages"]
            if m["role"] == "tool"
        }
        assert set(call_ids).issubset(tool_ids)
    finally:
        await provider.close()
        await client.aclose()
        await storage.close()


async def test_startup_recover_closes_open_turns_of_failed_tasks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup_sweep.db"
    storage = build_ledger_store(db_path)
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_orphan_1",
                "web",
                "web:orphan",
                "start",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        sid = task.session_id
        await _seed_killed_tool_turn(
            storage.store,
            sid,
            input_id="ev_orphan_1",
            prompt="start",
            calls=(("call_hang_1", "consult_peer"),),
        )
        await storage.ledger.set_task_status(task.task_id, TaskStatus.FAILED)
        assert _open_turns(db_path, sid) == [1]

        sched = NikaScheduler(
            make_scheduler_deps(
                storage, StaticModelProvider(), NikaToolRuntime()
            )
        )
        try:
            await sched.recover_offline()
        finally:
            await sched.close()

        assert _open_turns(db_path, sid) == []
        events = await storage.store.load_recovery(sid)
        assert any(
            e.event_type == EventType.TOOL_RESULT
            and e.payload.get("call_id") == "call_hang_1"
            for e in events
        )
        assert any(e.event_type == EventType.TURN_END for e in events)
    finally:
        await storage.close()

async def test_model_layer_pairs_dangling_tool_calls_chat_and_responses(
) -> None:
    from nika.models.models import _ensure_tool_response_pairing

    seen_chat: list[list[dict[str, Any]]] = []
    seen_resp: list[list[dict[str, Any]]] = []

    def _chat_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        _validate_chat_messages(body["messages"])
        seen_chat.append(body["messages"])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_text_sse("chat ok"),
        )

    def _resp_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        _validate_responses_input(body["input"])
        seen_resp.append(body["input"])
        events = [
            ("response.output_text.delta", {"delta": "resp ok"}),
            (
                "response.completed",
                {
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "content": [
                                    {"type": "output_text", "text": "resp ok"}
                                ],
                            }
                        ],
                    }
                },
            ),
        ]
        payload = "".join(
            f"event: {name}\ndata: {json.dumps(data)}\n\n"
            for name, data in events
        ).encode()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=payload,
        )

    chat_backend = OpenAIProvider(
        model_id="gpt-test",
        base_url="https://api.test/v1",
        api_key="test-key",
    )
    resp_backend = OpenAIResponsesProvider(
        model_id="gpt-resp",
        base_url="https://api.test/v1",
        api_key="test-key",
    )
    chat_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_chat_handler)
    )
    resp_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_resp_handler)
    )
    chat_backend._clients._external = chat_client
    resp_backend._clients._external = resp_client
    entry = ModelEntry("gpt-test", "openai", "gpt-test")
    chat_router = RoutingModelProvider(
        models={"gpt-test": entry},
        backends={"gpt-test": chat_backend},
        model_alias="gpt-test",
    )
    resp_router = RoutingModelProvider(
        models={"gpt-resp": ModelEntry("gpt-resp", "openai", "gpt-resp")},
        backends={"gpt-resp": resp_backend},
        model_alias="gpt-resp",
    )
    try:
        # Partial parallel results: consult_peer:178 answered, the other two
        # vanished when the process was killed mid-flight.
        broken_messages = (
            Message(role="system", content="sys"),
            Message(role="user", content="turn 42 prompt"),
            Message(
                role="assistant",
                content="",
                tool_calls=(
                    ToolCall("consult_peer:178", "consult_peer", "{}"),
                    ToolCall("consult_peer:179", "consult_peer", "{}"),
                    ToolCall("message_peer:180", "message_peer", "{}"),
                ),
            ),
            Message(
                role="tool",
                tool_call_id="consult_peer:178",
                name="consult_peer",
                content="first verdict",
            ),
            Message(role="user", content="turn 43 prompt"),
        )
        req = CandidateRequest(
            session_id="sess_broken",
            turn=43,
            step=1,
            messages=broken_messages,
            tools=(),
        )
        r1 = await chat_router.complete(req, attempt=1, cancel=asyncio.Event())
        r2 = await resp_router.complete(req, attempt=1, cancel=asyncio.Event())
        assert r1.content == "chat ok"
        assert r2.content == "resp ok"

        # Existing messages before the dangling calls are untouched (KV prefix).
        assert seen_chat[0][0] == {"role": "system", "content": "sys"}
        assert seen_chat[0][1] == {"role": "user", "content": "turn 42 prompt"}
        tool_msgs = [m for m in seen_chat[0] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == [
            "consult_peer:178",
            "consult_peer:179",
            "message_peer:180",
        ]
        assert tool_msgs[0]["content"] == "first verdict"
        for synthesized in tool_msgs[1:]:
            assert (
                synthesized["content"]
                == "[interrupted: tool result was not recorded "
                "before process restart]"
            )
        # Synthesized tool outputs precede the next user turn.
        assert seen_chat[0][-2]["role"] == "tool"
        assert seen_chat[0][-1] == {"role": "user", "content": "turn 43 prompt"}

        outputs = [
            item
            for item in seen_resp[0]
            if item.get("type") == "function_call_output"
        ]
        assert [o["call_id"] for o in outputs] == [
            "consult_peer:178",
            "consult_peer:179",
            "message_peer:180",
        ]

        # Healthy parallel tool calls are returned unchanged (same tuple).
        healthy = (
            broken_messages[0],
            broken_messages[1],
            broken_messages[2],
            broken_messages[3],
            Message(
                role="tool",
                tool_call_id="consult_peer:179",
                name="consult_peer",
                content="second verdict",
            ),
            Message(
                role="tool",
                tool_call_id="message_peer:180",
                name="message_peer",
                content="queued",
            ),
            broken_messages[4],
        )
        assert _ensure_tool_response_pairing(healthy) is healthy
    finally:
        await chat_router.close()
        await resp_router.close()
        await chat_client.aclose()
        await resp_client.aclose()
        await asyncio.sleep(0)


async def test_extract_turns_annotates_interrupted_and_failed_turns() -> None:
    from nextloop import Event, SurfaceOp

    def _ev(
        seq: int,
        turn: int,
        step: int,
        kind: EventType,
        payload: dict[str, Any],
        surface: SurfaceOp = SurfaceOp.NONE,
    ) -> Event:
        return Event(
            session_id="sess_inspect",
            seq=seq,
            turn=turn,
            step=step,
            attempt=0,
            writer_epoch=1,
            event_id=f"evt_{seq}",
            event_type=kind,
            surface_op=surface,
            payload=payload,
            occurred_at="2026-12-16T10:00:00+00:00",
        )

    events = [
        _ev(1, 1, 0, EventType.TURN_START, {}),
        _ev(
            2,
            1,
            1,
            EventType.USER_MESSAGE,
            {"message": {"role": "user", "content": "do refactor"}},
            SurfaceOp.APPEND,
        ),
        _ev(
            3,
            1,
            2,
            EventType.TURN_END,
            {"status": "interrupted", "recovered": True},
        ),
        _ev(4, 2, 0, EventType.TURN_START, {}),
        _ev(
            5,
            2,
            1,
            EventType.USER_MESSAGE,
            {"message": {"role": "user", "content": "retry"}},
            SurfaceOp.APPEND,
        ),
        _ev(
            6,
            2,
            1,
            EventType.TURN_END,
            {"status": "failed", "error": "OpenAI HTTP 400: bad"},
        ),
    ]
    turns = _extract_turns(events)
    assert len(turns) == 2
    assert turns[0][1] == "do refactor"
    assert "interrupted" in turns[0][2]
    assert turns[1][1] == "retry"
    assert "OpenAI HTTP 400" in turns[1][2]


async def test_model_backstop_pairs_closed_turn_missing_tool_results(
    tmp_path: Path,
) -> None:
    """Even if a closed turn lacks tool results, the request must not 400."""
    db_path = tmp_path / "backstop.db"
    storage = build_ledger_store(db_path)
    request_bodies: list[dict[str, Any]] = []

    def _openai_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        request_bodies.append(body)
        try:
            _validate_chat_messages(body["messages"])
        except ValueError as exc:
            return httpx.Response(400, json={"error": {"message": str(exc)}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_text_sse("backstop ok"),
        )

    backend = OpenAIProvider(
        model_id="gpt-test",
        base_url="https://api.test/v1",
        api_key="test-key",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler))
    backend._clients._external = client
    provider = RoutingModelProvider(
        models={"gpt-test": ModelEntry("gpt-test", "openai", "gpt-test")},
        backends={"gpt-test": backend},
        model_alias="gpt-test",
    )
    tk = "web:backstop"
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_b1",
                "web",
                tk,
                "legacy turn",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await _seed_killed_tool_turn(
            storage.store, sid, input_id="ev_b1", prompt="legacy turn"
        )
        from nextloop import NewEvent

        epoch, last_seq, _ = await storage.store.attach_writer(sid, force=True)
        await storage.store.append(
            sid,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    event_type=EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={"status": "failed", "error": "killed"},
                )
            ],
        )
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.FAILED
        )
        assert _open_turns(db_path, sid) == []

        sched = NikaScheduler(
            make_scheduler_deps(
                storage, provider, NikaToolRuntime(), packs=_packs()
            )
        )
        try:
            next_id = await sched.ingest(
                IngressEnvelope(
                    "ev_b2",
                    "web",
                    tk,
                    "next turn",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
            settled = await storage.ledger.get_task(next_id)
            assert settled is not None and settled.status == TaskStatus.DONE
        finally:
            await sched.close()

        tool_msgs = [
            m for m in request_bodies[0]["messages"] if m["role"] == "tool"
        ]
        assert len(tool_msgs) == 3
        assert all(
            m["content"]
            == "[interrupted: tool result was not recorded "
            "before process restart]"
            for m in tool_msgs
        )
    finally:
        await provider.close()
        await client.aclose()
        await storage.close()


async def test_graceful_close_keeps_inflight_task_recoverable_on_next_boot(
    tmp_path: Path,
) -> None:
    from nextloop import ModelResponse, ToolExecutionMode

    db_path = tmp_path / "graceful.db"
    storage = build_ledger_store(db_path)
    runtime = NikaToolRuntime()
    entered = asyncio.Event()

    async def _blocking(*args: Any, **kwargs: Any) -> Completed:
        entered.set()
        await asyncio.Event().wait()
        return Completed(content="unreachable")

    runtime.register(
        ToolSpec(
            name="consult_peer",
            description="peer",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.PARALLEL,
        ),
        _blocking,
    )
    provider = StaticModelProvider(
        ModelResponse(
            content="",
            finish_reason=FinishReason.TOOL_CALLS,
            tool_calls=(ToolCall("call_grace_1", "consult_peer", "{}"),),
        ),
        ModelResponse(
            content="after recovery", finish_reason=FinishReason.STOP
        ),
    )
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, provider, runtime, packs=_packs("consult_peer")
        )
    )
    tk = "web:graceful"
    try:
        task_id = await sched.ingest(
            IngressEnvelope(
                "ev_g1",
                "web",
                tk,
                "run tool",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        await sched.close()

        task = await storage.ledger.get_task(task_id)
        assert task is not None
        assert task.status == TaskStatus.RUNNING

        sched2 = NikaScheduler(
            make_scheduler_deps(storage, provider, runtime, packs=_packs())
        )
        try:
            await sched2.recover()
            await sched2.drain()
        finally:
            await sched2.close()

        settled = await storage.ledger.get_task(task_id)
        assert settled is not None
        assert settled.status == TaskStatus.INTERRUPTED
        assert _open_turns(db_path, task.session_id) == []
    finally:
        await sched.close()
        await storage.close()


async def test_pre_turn_repair_never_delivers_old_final_as_new_task_reply(
    tmp_path: Path,
) -> None:
    """Historical pending FinalMessage must not settle the new RUNNING task."""
    from nextloop import ModelResponse, NewEvent, SurfaceOp

    db_path = tmp_path / "old_final.db"
    storage = build_ledger_store(db_path)
    tk = "feishu:dm:oc_old_final"
    target = ReplyTarget(ReplyKind.FEISHU_CARD, "oc_old_final")
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_old_1",
                "feishu",
                tk,
                "turn 1 prompt",
                target,
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await _seed_killed_tool_turn(
            storage.store,
            sid,
            input_id="ev_old_1",
            prompt="turn 1 prompt",
            calls=(("call_old_1", "consult_peer"),),
        )
        epoch, last_seq, _ = await storage.store.attach_writer(sid, force=True)
        await storage.store.append(
            sid,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    event_type=EventType.FINAL_MESSAGE,
                    turn=1,
                    step=2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "final_message_id": "fm_old_turn1",
                        "content": "old reply from turn 1",
                    },
                )
            ],
        )
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.FAILED
        )
        assert _open_turns(db_path, sid) == [1]

        provider = StaticModelProvider(
            ModelResponse(
                content="new reply from turn 2",
                finish_reason=FinishReason.STOP,
            )
        )
        sched = NikaScheduler(
            make_scheduler_deps(
                storage, provider, NikaToolRuntime(), packs=_packs()
            )
        )
        try:
            next_id = await sched.ingest(
                IngressEnvelope(
                    "ev_new_2",
                    "feishu",
                    tk,
                    "turn 2 prompt",
                    target,
                )
            )
            await sched.drain()
            settled = await storage.ledger.get_task(next_id)
            assert settled is not None
            assert settled.status == TaskStatus.DONE
            assert settled.final_message_id != "fm_old_turn1"
            assert settled.summary == "new reply from turn 2"
        finally:
            await sched.close()

        _, rows = await storage.ledger.read_snapshot(
            lambda conn, _seq: conn.execute(
                "SELECT task_id, text FROM delivery_outbox "
                "WHERE thread_key = ?",
                (tk,),
            ).fetchall()
        )
        texts = [str(r[1]) for r in rows]
        assert any("new reply from turn 2" in t for t in texts)
        assert not any("old reply from turn 1" in t for t in texts)
        assert all(r[0] == next_id for r in rows)
    finally:
        await storage.close()


async def test_pre_turn_repair_failure_still_runs_new_turn_with_model_guard(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """If pre-turn recover() raises on corrupt history, new turn still runs."""
    db_path = tmp_path / "repair_raises.db"
    storage = build_ledger_store(db_path)
    request_bodies: list[dict[str, Any]] = []

    def _openai_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        request_bodies.append(body)
        try:
            _validate_chat_messages(body["messages"])
        except ValueError as exc:
            return httpx.Response(400, json={"error": {"message": str(exc)}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_text_sse("survived corrupt recovery"),
        )

    backend = OpenAIProvider(
        model_id="gpt-test",
        base_url="https://api.test/v1",
        api_key="test-key",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler))
    backend._clients._external = client
    provider = RoutingModelProvider(
        models={"gpt-test": ModelEntry("gpt-test", "openai", "gpt-test")},
        backends={"gpt-test": backend},
        model_alias="gpt-test",
    )
    tk = "web:repair_raises"
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_c1",
                "web",
                tk,
                "legacy turn",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await _seed_killed_tool_turn(
            storage.store, sid, input_id="ev_c1", prompt="legacy turn"
        )
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.FAILED
        )

        sched = NikaScheduler(
            make_scheduler_deps(
                storage, provider, NikaToolRuntime(), packs=_packs()
            )
        )

        async def _broken_recover(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("corrupt legacy history")

        monkeypatch.setattr(sched._loop, "recover", _broken_recover)
        try:
            next_id = await sched.ingest(
                IngressEnvelope(
                    "ev_c2",
                    "web",
                    tk,
                    "next turn",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
            settled = await storage.ledger.get_task(next_id)
            assert settled is not None
            assert settled.status == TaskStatus.DONE
            assert settled.summary == "survived corrupt recovery"
        finally:
            await sched.close()
        assert request_bodies
    finally:
        await provider.close()
        await client.aclose()
        await storage.close()


async def _assert_vision_image_placement(
    protocol: str, req: CandidateRequest, b64: str
) -> None:

    from nika.models.models import VisionModelProvider

    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if protocol == "openai":
            _validate_chat_messages(body["messages"])
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "vision ok"},
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        _validate_responses_input(body["input"])
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "vision ok"}
                        ],
                    }
                ],
            },
        )

    inner = (
        OpenAIProvider(
            model_id="gpt-vis",
            base_url="https://api.test/v1",
            api_key="k",
        )
        if protocol == "openai"
        else OpenAIResponsesProvider(
            model_id="gpt-vis",
            base_url="https://api.test/v1",
            api_key="k",
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    ) as http_client:
        vis = VisionModelProvider(
            inner,
            vision=True,
            protocol=protocol,
            base_url="https://api.test/v1",
            api_key="k",
            model_id="gpt-vis",
            http=http_client,
        )
        resp = await vis.complete(req, attempt=1, cancel=asyncio.Event())
        assert resp.content == "vision ok"
        await asyncio.sleep(0)

    body = captured[0]
    if protocol == "openai":
        image_msgs = [
            m
            for m in body["messages"]
            if isinstance(m.get("content"), list)
            and any(p.get("type") == "image_url" for p in m["content"])
        ]
        assert len(image_msgs) == 1
        assert image_msgs[0]["role"] == "user"
        text_parts = [
            p["text"] for p in image_msgs[0]["content"] if p["type"] == "text"
        ]
        assert "Describe this screenshot" in text_parts[0]
        assert b64 in json.dumps(image_msgs[0])
        return
    image_items = [
        item
        for item in body["input"]
        if isinstance(item.get("content"), list)
        and any(p.get("type") == "input_image" for p in item["content"])
    ]
    assert len(image_items) == 1
    assert image_items[0]["role"] == "user"
    assert b64 in json.dumps(image_items[0])


async def test_vision_pairs_tool_calls_before_locating_image_message(
    tmp_path: Path,
) -> None:
    """Synthesized tool messages must not shift the image message index."""
    img = tmp_path / "shot.png"
    import base64

    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    b64 = base64.b64encode(img.read_bytes()).decode()
    prompt = (
        "Describe this screenshot\n\n[Attachments]\n"
        f"- image:att_1 (shot.png, image/png, path={img})"
    )
    messages = (
        Message(role="system", content="sys"),
        Message(role="user", content="check files first"),
        Message(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall("consult_peer:178", "consult_peer", "{}"),
                ToolCall("consult_peer:179", "consult_peer", "{}"),
            ),
        ),
        Message(role="user", content=prompt),
    )
    req = CandidateRequest(
        session_id="sess_vis",
        turn=2,
        step=1,
        messages=messages,
        tools=(),
    )
    for protocol in ("openai", "openai-responses"):
        await _assert_vision_image_placement(protocol, req, b64)


async def test_session_ctl_inspect_reads_outcomes_from_real_sqlite_store(
    tmp_path: Path,
) -> None:
    """inspect on a real SQLiteEventStore must show interrupted/failed notes."""
    from nextloop import AgentLoop

    from nika.core.tools import NikaToolRuntime as Runtime
    from nika.runtime.sessions import register_session_tools

    db_path = tmp_path / "inspect_sqlite.db"
    storage = build_ledger_store(db_path)
    runtime = Runtime()
    register_session_tools(runtime, storage.store, storage.ledger)
    sid = "sess_real_inspect"
    try:
        await _seed_killed_tool_turn(
            storage.store,
            sid,
            turn=1,
            input_id="ev_i1",
            prompt="refactor turn",
            calls=(("call_i1", "consult_peer"),),
        )
        loop = AgentLoop()

        class _Owner:
            async def deliver(self, message: Any) -> None:
                return None

        await loop.recover(sid, storage.store, _Owner(), force=True)

        # Second turn fails before any assistant reply (e.g. OpenAI 400).
        from nextloop import NewEvent, SurfaceOp

        epoch, last_seq, _ = await storage.store.attach_writer(sid, force=True)
        await storage.store.append(
            sid,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    event_type=EventType.INPUT_ACCEPTED,
                    turn=2,
                    step=0,
                    payload={"input_id": "ev_i2", "content": "retry"},
                ),
                NewEvent(
                    event_type=EventType.TURN_START,
                    turn=2,
                    step=0,
                    payload={},
                ),
                NewEvent(
                    event_type=EventType.USER_MESSAGE,
                    turn=2,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "ev_i2",
                        "message": {"role": "user", "content": "retry"},
                    },
                ),
                NewEvent(
                    event_type=EventType.TURN_END,
                    turn=2,
                    step=1,
                    payload={
                        "status": "failed",
                        "error": "OpenAI HTTP 400: invalid",
                    },
                ),
            ],
        )

        out = await runtime.execute(
            ToolCall(call_id="c_inspect", name="session_ctl", arguments="{}"),
            {"action": "inspect", "session_id": sid, "last_turns": 2},
            session_id="sess_caller",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed)
        assert not out.is_error
        assert "[interrupted" in out.content
        assert "[failed: OpenAI HTTP 400: invalid]" in out.content
    finally:
        await storage.close()


async def test_session_ctl_reads_surface_first_and_only_fetches_silent_tail(
    tmp_path: Path,
) -> None:
    """Healthy sessions skip load_recovery; crashed tails stay annotated."""
    from nextloop import AgentLoop, NewEvent, SurfaceOp

    from nika.runtime.sessions import register_session_tools

    db_path = tmp_path / "inspect_perf.db"
    storage = build_ledger_store(db_path)
    runtime = NikaToolRuntime()
    register_session_tools(runtime, storage.store, storage.ledger)
    calls = {"surface": 0, "recovery": 0}
    orig_surface = storage.store.load_surface
    orig_recovery = storage.store.load_recovery

    async def _surface(sid: str) -> Any:
        calls["surface"] += 1
        return await orig_surface(sid)

    async def _recovery(sid: str) -> Any:
        calls["recovery"] += 1
        return await orig_recovery(sid)

    storage.store.load_surface = _surface  # type: ignore[assignment]
    storage.store.load_recovery = _recovery  # type: ignore[assignment]

    async def _inspect(sid: str) -> str:
        out = await runtime.execute(
            ToolCall(call_id="c_i", name="session_ctl", arguments="{}"),
            {"action": "inspect", "session_id": sid, "last_turns": 3},
            session_id="sess_caller",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed) and not out.is_error
        return out.content

    try:
        # Healthy session: user + assistant reply in surface events.
        dec_ok = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_ok_1",
                "web",
                "web:healthy_tail",
                "healthy question",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec_ok.task is not None
        sid_ok = dec_ok.task.session_id
        epoch, seq, _ = await storage.store.attach_writer(sid_ok, force=True)
        await storage.store.append(
            sid_ok,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "user",
                            "content": "healthy question",
                        }
                    },
                ),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "assistant",
                            "content": "healthy reply",
                        }
                    },
                ),
                NewEvent(
                    EventType.TURN_END, 1, 1, payload={"status": "completed"}
                ),
            ],
        )
        await storage.ledger.settle_delivered(
            dec_ok.task.task_id, "fm_ok", "healthy reply"
        )

        # Crashed session: tool call interrupted by restart, then recovered.
        dec_bad = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_bad_1",
                "web",
                "web:crashed_tail",
                "refactor",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec_bad.task is not None
        sid_bad = dec_bad.task.session_id
        await _seed_killed_tool_turn(
            storage.store,
            sid_bad,
            input_id="ev_bad_1",
            prompt="refactor",
            calls=(("call_b1", "consult_peer"),),
        )
        class _Owner:
            async def deliver(self, message: Any) -> None:
                return None

        await AgentLoop().recover(sid_bad, storage.store, _Owner(), force=True)
        # Startup recovery settles crashed RUNNING tasks as INTERRUPTED,
        # which binds last_session_id on the thread.
        await storage.ledger.mark_task_running(dec_bad.task.task_id)
        await storage.ledger.set_task_status(
            dec_bad.task.task_id, TaskStatus.INTERRUPTED
        )

        calls["surface"] = calls["recovery"] = 0
        healthy_text = await _inspect(sid_ok)
        assert "healthy reply" in healthy_text
        assert calls["surface"] == 1
        assert calls["recovery"] == 0

        crashed_text = await _inspect(sid_bad)
        assert "[interrupted" in crashed_text
        assert calls["recovery"] == 0

        recent = await runtime.execute(
            ToolCall(call_id="c_r", name="session_ctl", arguments="{}"),
            {"action": "recent", "limit": 5},
            session_id="sess_caller",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(recent, Completed)
        assert "[interrupted" in recent.content
        assert "healthy reply" in recent.content
        assert calls["recovery"] == 0
    finally:
        await storage.close()
