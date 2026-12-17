"""Regression tests for tool/result arriving after later user turns.

Reproduces the production incident on session Turn 42-47: Turn N's assistant
emitted parallel tool_calls, the process died, later turns wrote user/message
events, and Loop.recover() appended Turn N's tool/result events at the end of
the stream. nextloop projects in seq order, placing tool messages after user
messages; OpenAI rejects orphan tool messages with HTTP 400.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    AgentLoop,
    CandidateRequest,
    EventStore,
    EventType,
    LoopConfig,
    Message,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
)
from nextloop.adapters.openai import OpenAIProvider
from nextloop.adapters.openai_responses import OpenAIResponsesProvider
from nextloop.events.project import ProjectionState

from nika.config import ModelEntry
from nika.core.tool_provenance import ProvenanceEventStore
from nika.models.models import (
    RoutingModelProvider,
    _ensure_tool_response_pairing,
    _with_paired_tool_responses,
)

_INTERRUPTED = (
    "[interrupted: tool result was not recorded before process restart]"
)


def _validate_chat_strict(messages: list[dict[str, Any]]) -> None:
    """Enforce both OpenAI tool-pairing directions (missing and orphan)."""
    expected: list[str] = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            if expected:
                raise ValueError(f"unanswered tool_call_ids: {expected}")
            expected = [str(tc["id"]) for tc in msg["tool_calls"]]
        elif role == "tool":
            cid = str(msg.get("tool_call_id", ""))
            if cid not in expected:
                raise ValueError(
                    "Invalid request: messages with role 'tool' must be a "
                    "response to a preceeding message with 'tool_calls'"
                )
            expected.remove(cid)
        elif expected:
            raise ValueError(f"unanswered tool_call_ids: {expected}")
    if expected:
        raise ValueError(f"unanswered tool_call_ids: {expected}")


def _validate_responses_strict(items: list[dict[str, Any]]) -> None:
    """Responses API: function_call block must be followed by its outputs."""
    expected: list[str] = []
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            expected.append(str(item.get("call_id", "")))
        elif kind == "function_call_output":
            cid = str(item.get("call_id", ""))
            if cid not in expected:
                raise ValueError(
                    f"function_call_output without function_call: {cid}"
                )
            expected.remove(cid)
        elif expected:
            raise ValueError(f"unanswered function_call: {expected}")
    if expected:
        raise ValueError(f"unanswered function_call: {expected}")


def _chat_sse(text: str) -> bytes:
    chunk = {
        "choices": [{"delta": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return (f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n").encode()


def _responses_sse(text: str) -> bytes:
    events = [
        ("response.output_text.delta", {"delta": text}),
        (
            "response.completed",
            {
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ],
                }
            },
        ),
    ]
    return "".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events
    ).encode()


async def _append_turn_user(
    store: EventStore, sid: str, turn: int, input_id: str, text: str
) -> None:
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    await store.append(
        sid,
        epoch,
        seq + 1,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn,
                0,
                payload={"input_id": input_id, "content": text},
            ),
            NewEvent(EventType.TURN_START, turn, 0, payload={}),
            NewEvent(EventType.STEP_START, turn, 1, payload={}),
            NewEvent(
                EventType.USER_MESSAGE,
                turn,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": input_id,
                    "message": {"role": "user", "content": text},
                },
            ),
        ],
    )


async def test_recovered_tools_after_later_user_turns_are_relocated(
    tmp_path: Path,
) -> None:
    """Exact Turn 42->43->recover->46 event sequence via SQLite + Projection."""
    from nika.core.tool_provenance import ProvenanceEventStore

    store = ProvenanceEventStore(SQLiteEventStore(str(tmp_path / "order.db")))
    sid = "sess_order_repro"
    call_ids = [
        "consult_peer_178_8ceb4499",
        "consult_peer_179_fc25b326",
        "message_peer_180_4201ad28",
    ]
    try:
        # Turn 1 (like Turn 42): assistant issues 3 tool_calls, process dies
        # before any tool/result or turn/end is committed.
        await _append_turn_user(store, sid, 1, "in_1", "turn 1 prompt")
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.STEP_START, 1, 2, payload={}),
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
                                    "call_id": cid,
                                    "name": cid.rsplit("_", 2)[0],
                                    "arguments": "{}",
                                    "operation_id": f"op_{cid}",
                                }
                                for cid in call_ids
                            ],
                        },
                    },
                ),
                *[
                    NewEvent(
                        EventType.TOOL_CALL,
                        1,
                        2,
                        payload={
                            "call_id": cid,
                            "name": cid.rsplit("_", 2)[0],
                            "arguments": "{}",
                            "operation_id": f"op_{cid}",
                        },
                    )
                    for cid in call_ids
                ],
            ],
        )

        # Turn 2 (like Turns 43-45): user messages arrive while Turn 1 is open.
        await _append_turn_user(store, sid, 2, "in_2", "queued async reply")
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [NewEvent(EventType.TURN_END, 2, 1, payload={"status": "failed"})],
        )

        # Loop.recover() appends Turn 1's tool/result events at the END.
        class _Owner:
            async def deliver(self, message: Any) -> None:
                return None

        await AgentLoop().recover(sid, store, _Owner(), force=True)

        # Turn 3 (like Turn 46/47): user retries.
        await _append_turn_user(store, sid, 3, "in_3", "please continue")

        projection = ProjectionState(
            session_id=sid,
            config=LoopConfig(system_prompt="sys"),
            tools=(),
            turn=3,
        )
        projection.seed(await store.load_surface(sid))
        raw_msgs = projection.project(turn=3, step=1).request.messages

        # Sanity: nextloop's raw projection indeed has user messages between
        # the assistant tool_calls and the late tool results.
        assistant_idx = next(
            i for i, m in enumerate(raw_msgs) if m.tool_calls
        )
        first_tool_idx = next(
            i for i, m in enumerate(raw_msgs) if m.role == "tool"
        )
        assert any(
            m.role == "user"
            for m in raw_msgs[assistant_idx + 1 : first_tool_idx]
        )

        captured: list[list[dict[str, Any]]] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            _validate_chat_strict(body["messages"])
            captured.append(body["messages"])
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_chat_sse("ok"),
            )

        backend = OpenAIProvider(
            model_id="gpt-test",
            base_url="https://api.test/v1",
            api_key="k",
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler)
        ) as client:
            backend._clients._external = client
            router = RoutingModelProvider(
                models={"m": ModelEntry("m", "p", "gpt-test")},
                backends={"m": backend},
                model_alias="m",
            )
            try:
                resp = await router.complete(
                    CandidateRequest(
                        session_id=sid,
                        turn=3,
                        step=1,
                        messages=raw_msgs,
                        tools=(),
                    ),
                    attempt=1,
                    cancel=asyncio.Event(),
                )
                assert resp.content == "ok"
            finally:
                await router.close()
            await asyncio.sleep(0)

        wire = captured[0]
        a_idx = next(i for i, m in enumerate(wire) if m.get("tool_calls"))
        following = wire[a_idx + 1 : a_idx + 4]
        assert [m["role"] for m in following] == ["tool", "tool", "tool"]
        assert [m["tool_call_id"] for m in following] == call_ids
        # Real recovered tool contents are preserved, not replaced by stubs.
        for m in following:
            assert "UNCERTAIN_EFFECT_HANGING" in m["content"]
        users = [m["content"] for m in wire if m["role"] == "user"]
        assert users == [
            "turn 1 prompt",
            "queued async reply",
            "please continue",
        ]
        assert len([m for m in wire if m["role"] == "tool"]) == 3
        _validate_all_protocols(_ensure_tool_response_pairing(raw_msgs))
    finally:
        await store.close()


def test_pairing_relocates_partial_orphan_duplicate_and_interleaved() -> None:
    # 1) Partial late results (A and C present out of order, B missing).
    msgs = (
        Message(role="user", content="q1"),
        Message(
            role="assistant",
            tool_calls=(
                ToolCall("A", "t", "{}"),
                ToolCall("B", "t", "{}"),
                ToolCall("C", "t", "{}"),
            ),
        ),
        Message(role="user", content="queued"),
        Message(role="tool", tool_call_id="C", name="t", content="real C"),
        Message(role="tool", tool_call_id="A", name="t", content="real A"),
    )
    out = _ensure_tool_response_pairing(msgs)
    assert [(m.role, m.tool_call_id or m.content) for m in out] == [
        ("user", "q1"),
        ("assistant", ""),
        ("tool", "A"),
        ("tool", "B"),
        ("tool", "C"),
        ("user", "queued"),
    ]
    assert out[2].content == "real A"
    assert out[3].content == _INTERRUPTED
    assert out[4].content == "real C"

    # 2) Completely orphan tool message (assistant compacted away).
    orphan = (
        Message(role="system", content="sys"),
        Message(role="user", content="hi"),
        Message(role="tool", tool_call_id="GONE", content="orphan data"),
        Message(role="user", content="next"),
    )
    out_orphan = _ensure_tool_response_pairing(orphan)
    assert [m.role for m in out_orphan] == ["system", "user", "user"]
    assert all(m.tool_call_id != "GONE" for m in out_orphan)
    _validate_all_protocols(out_orphan)

    # 3) Same call_id reused across two turns (FIFO per call_id).
    dup = (
        Message(
            role="assistant",
            tool_calls=(ToolCall("X", "t", "{}"),),
        ),
        Message(role="tool", tool_call_id="X", name="t", content="first"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("X", "t", "{}"),),
        ),
        Message(role="user", content="between"),
        Message(role="tool", tool_call_id="X", name="t", content="second"),
    )
    out_dup = _ensure_tool_response_pairing(dup)
    tools = [m.content for m in out_dup if m.role == "tool"]
    assert tools == ["first", "second"]
    assert out_dup[-1].content == "between"
    assert [m.role for m in out_dup] == [
        "assistant",
        "tool",
        "assistant",
        "tool",
        "user",
    ]
    _validate_all_protocols(out_dup)

    # 4) Interleaved parallel tool_calls across two assistant steps:
    # local anchors keep their existing relative order (b2 before b1).
    interleaved = (
        Message(
            role="assistant",
            tool_calls=(ToolCall("A1", "t", "{}"), ToolCall("A2", "t", "{}")),
        ),
        Message(
            role="assistant",
            tool_calls=(ToolCall("B1", "t", "{}"), ToolCall("B2", "t", "{}")),
        ),
        Message(role="tool", tool_call_id="B2", content="b2"),
        Message(role="tool", tool_call_id="A2", content="a2"),
        Message(role="tool", tool_call_id="B1", content="b1"),
        Message(role="tool", tool_call_id="A1", content="a1"),
        Message(role="user", content="done"),
    )
    out_int = _ensure_tool_response_pairing(interleaved)
    assert [m.content for m in out_int if m.role == "tool"] == [
        "a1",
        "a2",
        "b2",
        "b1",
    ]
    _validate_all_protocols(out_int)

    # 5) Healthy parallel transcript is returned untouched (same tuple).
    healthy = (
        Message(role="system", content="sys"),
        Message(role="user", content="q"),
        Message(
            role="assistant",
            content="checking",
            tool_calls=(ToolCall("A", "t", "{}"), ToolCall("B", "t", "{}")),
        ),
        Message(role="tool", tool_call_id="A", name="t", content="ra"),
        Message(role="tool", tool_call_id="B", name="t", content="rb"),
        Message(role="assistant", content="final"),
        Message(role="user", content="next"),
    )
    assert _ensure_tool_response_pairing(healthy) is healthy
    req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=healthy,
        tools=(),
    )
    assert _with_paired_tool_responses(req) is req

    # 6) Anthropic wire shape: tool_result blocks follow their tool_use turn.
    from nextloop.adapters.anthropic import AnthropicProvider

    anthropic_msgs = AnthropicProvider._messages(out)
    last_tool_uses: set[str] = set()
    for item in anthropic_msgs:
        if item["role"] == "assistant":
            last_tool_uses = {
                str(b["id"])
                for b in item["content"]
                if b.get("type") == "tool_use"
            }
            continue
        if isinstance(item["content"], str):
            continue
        for block in item["content"]:
            if block.get("type") == "tool_result":
                assert block["tool_use_id"] in last_tool_uses


async def test_responses_api_relocates_late_function_call_outputs() -> None:
    captured: list[list[dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        _validate_responses_strict(body["input"])
        captured.append(body["input"])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse("ok"),
        )

    backend = OpenAIResponsesProvider(
        model_id="gpt-resp",
        base_url="https://api.test/v1",
        api_key="k",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    ) as client:
        backend._clients._external = client
        router = RoutingModelProvider(
            models={"r": ModelEntry("r", "p", "gpt-resp")},
            backends={"r": backend},
            model_alias="r",
        )
        try:
            resp = await router.complete(
                CandidateRequest(
                    session_id="s_resp_order",
                    turn=3,
                    step=1,
                    messages=(
                        Message(role="user", content="q1"),
                        Message(
                            role="assistant",
                            tool_calls=(
                                ToolCall("c1", "t", "{}"),
                                ToolCall("c2", "t", "{}"),
                            ),
                        ),
                        Message(role="user", content="queued"),
                        Message(role="tool", tool_call_id="c1", content="r1"),
                        Message(role="tool", tool_call_id="c2", content="r2"),
                        Message(role="user", content="q3"),
                    ),
                    tools=(),
                ),
                attempt=1,
                cancel=asyncio.Event(),
            )
            assert resp.content == "ok"
        finally:
            await router.close()
        await asyncio.sleep(0)

    kinds = [
        item.get("type") or item.get("role") for item in captured[0]
    ]
    assert kinds == [
        "user",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
        "user",
        "user",
    ]


def _collect_tool_results(
    items: list[dict[str, Any]], start: int
) -> tuple[list[str], int]:
    collected: list[str] = []
    j = start
    while j < len(items) and items[j]["role"] == "user":
        content = items[j]["content"]
        if not isinstance(content, list) or not all(
            b.get("type") == "tool_result" for b in content
        ):
            break
        collected.extend(str(b["tool_use_id"]) for b in content)
        j += 1
    return collected, j


def _validate_anthropic_strict(items: list[dict[str, Any]]) -> None:
    """Every tool_use assistant must be immediately followed by all results."""
    i = 0
    while i < len(items):
        item = items[i]
        if item["role"] != "assistant":
            i += 1
            continue
        uses = [
            str(b["id"])
            for b in item["content"]
            if b.get("type") == "tool_use"
        ]
        if any(not u for u in uses):
            raise ValueError("empty tool_use id")
        if not uses:
            i += 1
            continue
        if i + 1 >= len(items) or items[i + 1]["role"] != "user":
            raise ValueError("tool_use not followed by user tool_result")
        collected, j = _collect_tool_results(items, i + 1)
        if sorted(collected) != sorted(uses):
            raise ValueError(
                f"tool_use ids {uses} not matched by adjacent "
                f"results {collected}"
            )
        i = j


def _validate_all_protocols(messages: tuple[Message, ...]) -> None:
    from nextloop.adapters.anthropic import AnthropicProvider

    _validate_chat_strict([OpenAIProvider._message(m) for m in messages])
    _validate_responses_strict(OpenAIResponsesProvider._input_items(messages))
    _validate_anthropic_strict(AnthropicProvider._messages(messages))


def test_duplicate_call_id_across_turns_prefers_local_then_recovered() -> None:
    # Without late recovery: Turn 2's adjacent result belongs to Turn 2;
    # Turn 1's missing call gets [interrupted], never steals Turn 2's output.
    no_recover = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant", tool_calls=(ToolCall("call_0", "bash", "{}"),)
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant", tool_calls=(ToolCall("call_0", "bash", "{}"),)
        ),
        Message(
            role="tool", tool_call_id="call_0", name="bash", content="t2 real"
        ),
        Message(role="assistant", content="done"),
    )
    out = _ensure_tool_response_pairing(no_recover)
    _validate_all_protocols(out)
    tools = [m for m in out if m.role == "tool"]
    assert [t.content for t in tools] == [_INTERRUPTED, "t2 real"]
    a_idx = [
        i
        for i, m in enumerate(out)
        if m.role == "assistant" and m.tool_calls
    ]
    assert out[a_idx[0] + 1].content == _INTERRUPTED
    assert out[a_idx[1] + 1].content == "t2 real"

def test_duplicate_call_id_trailing_recover_fills_earlier_turn() -> None:
    # With late Loop.recover() appending Turn 1's result at the end:
    # Turn 2 keeps its adjacent result; trailing result goes to Turn 1.
    call_msg = Message(
        role="assistant", tool_calls=(ToolCall("call_0", "bash", "{}"),)
    )
    with_recover = (
        Message(role="user", content="turn 1"),
        call_msg,
        Message(role="user", content="turn 2"),
        call_msg,
        Message(
            role="tool", tool_call_id="call_0", name="bash", content="t2 real"
        ),
        Message(role="assistant", content="done"),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="bash",
            content="t1 recovered",
        ),
    )
    out2 = _ensure_tool_response_pairing(with_recover)
    _validate_all_protocols(out2)
    a_idx2 = [
        i
        for i, m in enumerate(out2)
        if m.role == "assistant" and m.tool_calls
    ]
    assert out2[a_idx2[0] + 1].content == "t1 recovered"
    assert out2[a_idx2[1] + 1].content == "t2 real"
    assert out2[a_idx2[1] + 2].content == "done"
    assert len([m for m in out2 if m.role == "tool"]) == 2


def test_healthy_out_of_order_parallel_block_is_untouched_and_silent(
    caplog: Any,
) -> None:
    import logging

    msgs = (
        Message(role="system", content="sys"),
        Message(role="user", content="q"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("A", "t", "{}"), ToolCall("B", "t", "{}")),
        ),
        Message(role="tool", tool_call_id="B", name="t", content="rb"),
        Message(role="tool", tool_call_id="A", name="t", content="ra"),
        Message(role="assistant", content="done"),
    )
    _validate_all_protocols(msgs)
    with caplog.at_level(logging.WARNING):
        assert _ensure_tool_response_pairing(msgs) is msgs
        req = CandidateRequest(
            session_id="s", turn=1, step=1, messages=msgs, tools=()
        )
        assert _with_paired_tool_responses(req) is req
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_empty_call_id_storeless_fallback_is_valid_and_idempotent() -> None:
    """Store-less fallback guarantees protocol validity and idempotence.

    See test_tool_provenance_formal for CE5 exact provenance preservation.
    """
    msgs = (
        Message(role="user", content="q"),
        Message(
            role="assistant",
            tool_calls=(
                ToolCall("", "bash", "{}"),
                ToolCall("ok_id", "bash", "{}"),
            ),
        ),
        Message(
            role="tool", tool_call_id="ok_id", name="bash", content="real ok"
        ),
        Message(role="user", content="next"),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    assert _ensure_tool_response_pairing(out) is out
    assert all(c.call_id for m in out for c in m.tool_calls)
    tools = [m for m in out if m.role == "tool"]
    assert {t.content for t in tools} == {_INTERRUPTED, "real ok"}


async def test_vision_run_relocates_late_tools_and_keeps_image_on_user(
    tmp_path: Path,
) -> None:
    from nika.models.models import VisionModelProvider

    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    prompt = (
        "What is in this image?\n\n[Attachments]\n"
        f"- image:att_9 (pic.png, image/png, path={img})"
    )
    captured: list[list[dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        _validate_chat_strict(body["messages"])
        captured.append(body["messages"])
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "a chart"}, "finish_reason": "stop"}
                ]
            },
        )

    inner = OpenAIProvider(
        model_id="gpt-vis", base_url="https://api.test/v1", api_key="k"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    ) as client:
        vis = VisionModelProvider(
            inner,
            vision=True,
            protocol="openai",
            base_url="https://api.test/v1",
            api_key="k",
            model_id="gpt-vis",
            http=client,
        )
        resp = await vis.complete(
            CandidateRequest(
                session_id="s_vis_order",
                turn=4,
                step=1,
                messages=(
                    Message(role="system", content="sys"),
                    Message(role="user", content="first"),
                    Message(
                        role="assistant",
                        tool_calls=(
                            ToolCall("c1", "t", "{}"),
                            ToolCall("c2", "t", "{}"),
                        ),
                    ),
                    Message(role="user", content="queued steer"),
                    Message(role="tool", tool_call_id="c1", content="r1"),
                    Message(role="tool", tool_call_id="c2", content="r2"),
                    Message(role="user", content=prompt),
                ),
                tools=(),
            ),
            attempt=1,
            cancel=asyncio.Event(),
        )
        assert resp.content == "a chart"
        await asyncio.sleep(0)

    wire = captured[0]
    image_msgs = [m for m in wire if isinstance(m["content"], list)]
    assert len(image_msgs) == 1
    assert image_msgs[0] is wire[-1]
    assert image_msgs[0]["role"] == "user"
    assert [m["tool_call_id"] for m in wire if m["role"] == "tool"] == [
        "c1",
        "c2",
    ]


def test_dual_interrupted_same_call_id_recovered_in_turn_order() -> None:
    """Two interrupted turns both using call_0, recovered in turn order."""
    msgs = (
        Message(role="user", content="read a.py"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"path":"a.py"}'),),
        ),
        Message(role="user", content="run ls"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "bash", '{"command":"ls"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content="contents of a.py",
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="bash",
            content="a.py\nb.py",
        ),
        Message(role="user", content="what did you see?"),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    assistants = [m for m in out if m.role == "assistant"]
    assert assistants[0].tool_calls[0].name == "read"
    assert assistants[1].tool_calls[0].name == "bash"
    idx_read = out.index(assistants[0])
    idx_bash = out.index(assistants[1])
    assert out[idx_read + 1].name == "read"
    assert out[idx_read + 1].content == "contents of a.py"
    assert out[idx_bash + 1].name == "bash"
    assert out[idx_bash + 1].content == "a.py\nb.py"

    # Separated by a user message: late Turn 1 result + Turn 2 adjacent result.
    separated = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="user", content="steer"),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content="late t1",
        ),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "bash", "{}"),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="bash",
            content="adjacent t2",
        ),
    )
    out_sep = _ensure_tool_response_pairing(separated)
    _validate_all_protocols(out_sep)
    a_list = [m for m in out_sep if m.role == "assistant"]
    assert out_sep[out_sep.index(a_list[0]) + 1].content == "late t1"
    assert out_sep[out_sep.index(a_list[1]) + 1].content == "adjacent t2"


def test_pairing_scales_linearly_on_long_reused_call_id_history() -> None:
    import time

    msgs: list[Message] = []
    for turn in range(400):
        msgs.append(Message(role="user", content=f"turn {turn}"))
        msgs.append(
            Message(
                role="assistant",
                tool_calls=(ToolCall("call_0", "read", "{}"),),
            )
        )
        if turn % 5 != 0:
            msgs.append(
                Message(
                    role="tool",
                    tool_call_id="call_0",
                    name="read",
                    content=f"out {turn}",
                )
            )
        msgs.append(Message(role="user", content=f"ctx {turn}"))
    # Late recovered results appended at the end for the interrupted turns.
    for turn in range(0, 400, 5):
        msgs.append(
            Message(
                role="tool",
                tool_call_id="call_0",
                name="read",
                content=f"recovered {turn}",
            )
        )
    # 400*3 + 320 + 80 = 1600 messages.
    assert len(msgs) == 1600
    started = time.perf_counter()
    out = _ensure_tool_response_pairing(tuple(msgs))
    elapsed = time.perf_counter() - started
    _validate_all_protocols(out)
    tool_contents = [m.content for m in out if m.role == "tool"]
    for turn in range(400):
        expected = (
            f"recovered {turn}" if turn % 5 == 0 else f"out {turn}"
        )
        assert tool_contents[turn] == expected
    assert elapsed < 0.5, f"pairing took {elapsed:.3f}s for 1600 messages"


async def _project_multi_interrupted(
    tmp_path: Path, name: str, turns: int
) -> tuple[tuple[Message, ...], ProvenanceEventStore, str]:
    """Commit `turns` interrupted read turns, recover, and project via nextloop."""
    from nika.core.tool_provenance import ProvenanceEventStore

    sid = f"sess_{name}"
    store = ProvenanceEventStore(
        SQLiteEventStore(str(tmp_path / f"{name}.db"))
    )
    for t in range(1, turns + 1):
        await _append_turn_user(store, sid, t, f"in_{t}", f"turn {t}")
        ep, sq, _ = await store.attach_writer(sid, force=True)
        op = f"op_{t}_0"
        await store.append(
            sid,
            ep,
            sq + 1,
            [
                NewEvent(EventType.STEP_START, t, 2, payload={}),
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
                                    "operation_id": op,
                                }
                            ],
                        },
                    },
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    t,
                    2,
                    payload={
                        "call_id": "call_0",
                        "name": "read",
                        "arguments": "{}",
                        "operation_id": op,
                        "resources": [],
                    },
                ),
            ],
        )

    class _Owner:
        async def deliver(self, message: Any) -> None:
            return None

    await AgentLoop().recover(sid, store, _Owner(), force=True)
    await _append_turn_user(store, sid, turns + 1, f"in_{turns + 1}", "done?")
    from nextloop.events.project import ProjectionState

    proj = ProjectionState(
        session_id=sid,
        config=LoopConfig(system_prompt="sys"),
        tools=(),
        turn=turns + 2,
    )
    proj.seed(await store.load_surface(sid))
    return proj.project(turn=turns + 2, step=1).request.messages, store, sid


async def test_same_tool_multi_turn_interrupted_recovered_after_last_assistant(
    tmp_path: Path,
) -> None:
    """Store-backed: 2 and 3 interrupted turns reusing call_0 stay in order."""
    from nika.core.tool_provenance import TOOL_PROVENANCE, pair_with_provenance

    for turns in (2, 3):
        raw, store, sid = await _project_multi_interrupted(
            tmp_path, f"multi_int_{turns}", turns
        )
        try:
            out = pair_with_provenance(sid, raw)
            _validate_all_protocols(out)
            assert pair_with_provenance(sid, out) is out
            a_idx = [i for i, m in enumerate(out) if m.role == "assistant"]
            assert len(a_idx) == turns
            for i in a_idx:
                assert out[i + 1].role == "tool"
                assert out[i + 1].content.startswith(_RECOVERED_PREFIX)
        finally:
            TOOL_PROVENANCE.evict(sid)
            await store.close()


def test_named_late_tool_never_displaced_by_mismatched_named_orphan() -> None:
    """A named orphan from another tool must not steal A1's (call_0, read)."""
    msgs = (
        Message(role="user", content="t1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"a"}'),),
        ),
        Message(role="user", content="t2"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"b"}'),),
        ),
        Message(role="user", content="t3"),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="bash",
            content="stray bash output",
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content="r1 for a",
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    assistants = [m for m in out if m.role == "assistant"]
    assert out[out.index(assistants[0]) + 1].content == "r1 for a"
    assert out[out.index(assistants[1]) + 1].content == _INTERRUPTED
    assert all(m.content != "stray bash output" for m in out)


def _fuzz_turn(
    rng: Any,
    turn: int,
    tool_names: tuple[str, ...],
    pending_late: list[Message],
) -> list[Message]:
    seen: dict[str, ToolCall] = {}
    for _ in range(rng.randint(1, 3)):
        c = ToolCall(
            f"call_{rng.randint(0, 2)}", rng.choice(tool_names), "{}"
        )
        seen.setdefault(c.call_id, c)
    calls = tuple(seen.values())
    out = [
        Message(role="user", content=f"u{turn}"),
        Message(role="assistant", tool_calls=calls),
    ]
    mode = rng.choice(("local", "local_rev", "interrupted"))
    if mode == "interrupted":
        for c in calls:
            pending_late.append(
                Message(
                    role="tool",
                    tool_call_id=c.call_id,
                    name=c.name if rng.random() < 0.85 else None,
                    content=f"late t{turn} {c.name}",
                )
            )
        return out
    results = [
        Message(
            role="tool",
            tool_call_id=c.call_id,
            name=c.name,
            content=f"local t{turn} {c.name}",
        )
        for c in calls
    ]
    if mode == "local_rev":
        results.reverse()
    return out + results


def _gen_fuzz_messages(
    rng: Any, tool_names: tuple[str, ...]
) -> tuple[Message, ...]:
    msgs: list[Message] = [Message(role="system", content="sys")]
    pending_late: list[Message] = []
    for turn in range(rng.randint(2, 8)):
        msgs.extend(_fuzz_turn(rng, turn, tool_names, pending_late))
    rng.shuffle(pending_late)
    for m in pending_late:
        if rng.random() < 0.5:
            m = Message(
                role="tool",
                tool_call_id=m.tool_call_id,
                name=m.name,
                content=f"[UNCERTAIN_EFFECT_HANGING]\n{m.content}",
            )
        msgs.append(m)
    for _ in range(rng.randint(0, 3)):
        msgs.append(
            Message(
                role="tool",
                tool_call_id=f"call_{rng.randint(0, 2)}",
                name=rng.choice(tool_names),
                content="orphan",
            )
        )
    msgs.append(Message(role="user", content="final"))
    return tuple(msgs)


def _check_fuzz_tool(
    raw: tuple[Message, ...], calls_by_id: dict[str, ToolCall], t: Message
) -> None:
    assert t.role == "tool"
    if t.content == _INTERRUPTED:
        return
    assert t in raw
    if t.name:
        assert t.name == calls_by_id[t.tool_call_id or ""].name


def _assert_fuzz_valid(raw: tuple[Message, ...]) -> None:
    out = _ensure_tool_response_pairing(raw)
    _validate_all_protocols(out)
    assert _ensure_tool_response_pairing(out) is out
    for idx, m in enumerate(out):
        if m.role != "assistant" or not m.tool_calls:
            continue
        calls_by_id = {c.call_id: c for c in m.tool_calls}
        for offset in range(1, len(m.tool_calls) + 1):
            _check_fuzz_tool(raw, calls_by_id, out[idx + offset])


def test_pairing_fuzz_protocol_idempotence_and_name_consistency() -> None:
    import random

    rng = random.Random(20261216)
    tool_names = ("read", "bash", "grep")
    for _case in range(200):
        _assert_fuzz_valid(_gen_fuzz_messages(rng, tool_names))


_RECOVERED_PREFIX = "[UNCERTAIN_EFFECT_HANGING]\n"


def test_hanging_marker_inside_real_file_content_stays_local() -> None:
    """Real source mentioning UNCERTAIN_EFFECT_HANGING must stay local."""
    source = '_HANGING_MARKER = "UNCERTAIN_EFFECT_HANGING"\nx = 1\n'
    msgs = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"old"}'),),
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"models.py"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content=source,
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    a_idx = [i for i, m in enumerate(out) if m.role == "assistant"]
    assert out[a_idx[0] + 1].content == _INTERRUPTED
    assert out[a_idx[1] + 1].content == source
    assert _ensure_tool_response_pairing(out) is out


def test_single_recovered_placeholder_after_last_turn_stays_local() -> None:
    """Recover filling only the latest failed turn keeps it in place."""
    msgs = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content=_RECOVERED_PREFIX + "turn 2 hanging",
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    a_idx = [i for i, m in enumerate(out) if m.role == "assistant"]
    assert out[a_idx[0] + 1].content == _INTERRUPTED
    assert out[a_idx[1] + 1].content == (
        _RECOVERED_PREFIX + "turn 2 hanging"
    )
    assert _ensure_tool_response_pairing(out) is out


def test_overflow_head_real_output_stays_local_tail_recovered_goes_prior(
) -> None:
    """Timeline X: A2 real head stays; A1 recovered tail goes to A1."""
    msgs = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"a.py"}'),),
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"b.py"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content="t2 real output b.py",
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content=_RECOVERED_PREFIX + "turn 1 hanging",
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    a_idx = [i for i, m in enumerate(out) if m.role == "assistant"]
    assert out[a_idx[0] + 1].content == (
        _RECOVERED_PREFIX + "turn 1 hanging"
    )
    assert out[a_idx[1] + 1].content == "t2 real output b.py"


def test_non_overflow_block_never_split_even_with_recovered_prefix() -> None:
    """Decision: non-overflow blocks (len <= K) are always bound locally.

    Message order alone cannot distinguish "this turn's complete block" from
    "a prior turn's recovered placeholder appended after a partial block".
    Splitting non-overflow blocks risks stealing a healthy turn's real log
    file whose first line starts with [UNCERTAIN_EFFECT_HANGING]; keeping
    them whole never loses real tool output.
    """
    msgs = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", '{"p":"a.py"}'),),
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            tool_calls=(
                ToolCall("call_0", "read", '{"p":"b.py"}'),
                ToolCall("call_1", "read", '{"p":"c.py"}'),
            ),
        ),
        Message(
            role="tool",
            tool_call_id="call_1",
            name="read",
            content="contents of c.py",
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content=_RECOVERED_PREFIX + "real log line from b.py",
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    a_idx = [i for i, m in enumerate(out) if m.role == "assistant"]
    assert out[a_idx[0] + 1].content == _INTERRUPTED
    t2_tools = {
        m.tool_call_id: m.content for m in out[a_idx[1] + 1 : a_idx[1] + 3]
    }
    assert t2_tools == {
        "call_0": _RECOVERED_PREFIX + "real log line from b.py",
        "call_1": "contents of c.py",
    }


def test_storeless_local_block_is_protocol_valid_and_idempotent() -> None:
    """Store-less fallback guarantees I1/I5; exact owner attribution is covered
    by the provenance-backed suites in test_tool_provenance_formal.py."""
    msgs = (
        Message(role="user", content="turn 1"),
        Message(
            role="assistant",
            tool_calls=(ToolCall("call_0", "read", "{}"),),
        ),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            tool_calls=(
                ToolCall("call_0", "read", "{}"),
                ToolCall("call_1", "read", "{}"),
            ),
        ),
        Message(
            role="tool",
            tool_call_id="call_0",
            name="read",
            content=_RECOVERED_PREFIX + "real log line",
        ),
        Message(
            role="tool",
            tool_call_id="call_1",
            name="read",
            content="contents of c.py",
        ),
    )
    out = _ensure_tool_response_pairing(msgs)
    _validate_all_protocols(out)
    assert _ensure_tool_response_pairing(out) is out
    real_contents = [
        m.content for m in out if m.role == "tool" and m.content != _INTERRUPTED
    ]
    assert real_contents == [
        _RECOVERED_PREFIX + "real log line",
        "contents of c.py",
    ]
