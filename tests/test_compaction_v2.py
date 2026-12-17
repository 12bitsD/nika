"""Tests for Compaction v2 workflow, gate G, fallback, telemetry, and budget fixes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    AgentLoop,
    CandidateRequest,
    Completed,
    Event,
    EventStore,
    EventType,
    FinalMessage,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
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
from nextloop.events.codec import message_to_data
from nextloop.events.project import compaction_events, latest_ledger
from nextloop.execute.model import ModelCaller

from nika.config import ModelEntry, ProviderEntry
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
)
from nika.core.compaction_v2 import (
    AUTO_COMPACTION_TELEMETRY,
    COMPACTION_V2_PROFILE,
    COMPACTION_V2_RETRY_MAX_TOKENS,
    COMPACTION_V2_SYSTEM_PROMPT,
    EMPTY_LEDGER_SENTINEL,
    build_compaction_index,
    build_fallback_compaction_event,
    build_unfolded_compaction_request,
    compaction_v2_parameters,
    extract_active_handles,
    normalize_compaction_output,
    number_ledger,
    parse_compaction_output_v2,
    resolve_compaction_profile,
    run_compaction_v2,
    validate_compaction_output,
    wrap_provider_for_compaction_v2,
)
from nika.core.tools import NikaToolRuntime
from nika.models.models import (
    RoutingModelProvider,
    _default_provider_factory,
    compaction_request_scope,
)
from nika.runtime.scheduler import NikaScheduler
from nika.skills.packs import load_specialist_packs
from tests.support import (
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)


def _ev(
    seq: int,
    event_type: EventType,
    payload: dict[str, Any],
    *,
    turn: int = 1,
    step: int = 1,
    surface_op: SurfaceOp = SurfaceOp.APPEND,
) -> Event:
    return Event(
        session_id="sess_v2",
        seq=seq,
        turn=turn,
        step=step,
        attempt=0,
        writer_epoch=1,
        event_id=f"evt_{seq:04d}",
        event_type=event_type,
        surface_op=surface_op,
        payload=payload,
        occurred_at="2026-01-01T00:00:00Z",
    )


def _user(seq: int, text: str, *, turn: int = 1) -> Event:
    return _ev(
        seq,
        EventType.USER_MESSAGE,
        {"message": message_to_data(Message("user", text))},
        turn=turn,
    )


def _assistant_tool(
    seq: int, call_id: str, name: str, arguments: dict[str, Any], *, turn: int = 1
) -> Event:
    return _ev(
        seq,
        EventType.ASSISTANT_MESSAGE,
        {
            "message": message_to_data(
                Message(
                    "assistant",
                    "",
                    tool_calls=(
                        ToolCall(
                            call_id=call_id,
                            name=name,
                            arguments=json.dumps(arguments),
                            operation_id=f"op_{call_id}",
                        ),
                    ),
                )
            )
        },
        turn=turn,
        step=1,
    )


def _tool_result(
    seq: int, call_id: str, name: str, content: str, *, turn: int = 1
) -> Event:
    return _ev(
        seq,
        EventType.TOOL_RESULT,
        {
            "message": message_to_data(
                Message("tool", content, tool_call_id=call_id, name=name)
            ),
            "operation_id": f"op_{call_id}",
        },
        turn=turn,
        step=2,
    )


class _ScriptedProvider(ModelProvider):
    """Deterministic provider returning scripted (content, finish_reason) pairs."""

    def __init__(self, replies: Sequence[tuple[str, FinishReason]]) -> None:
        self._replies = list(replies)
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
        idx = min(len(self.requests) - 1, len(self._replies) - 1)
        content, reason = self._replies[idx]
        return ModelResponse(
            content=content,
            finish_reason=reason,
            usage=ModelUsage(
                input_tokens=1200, output_tokens=180, cached_input_tokens=300
            ),
        )


async def _never_steer() -> bool:
    return False


def _sample_surface() -> list[Event]:
    return [
        _user(1, "请在 /tmp/worktree-a 实现功能，禁止写主目录 /Users/user/nika"),
        _assistant_tool(
            2, "c_peer", "message_peer", {"specialist": "coder", "message": "go"}
        ),
        _tool_result(
            3,
            "c_peer",
            "message_peer",
            "[queued task_id=task_abc123 | specialist=coder | queue_position=1]",
        ),
        _assistant_tool(
            4, "c_bash", "bash", {"command": "pytest", "detach": True, "cwd": "/tmp/worktree-a"}
        ),
        _tool_result(
            5,
            "c_bash",
            "bash",
            "job_id=job_xyz789\nstatus=running\nlog_path=/tmp/job.log\nUse job_ctl(action='status').",
        ),
    ]


def test_profile_resolution_and_pack_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert resolve_compaction_profile("") == "improved"
    assert resolve_compaction_profile("v2") == "v2"
    assert resolve_compaction_profile("legacy") == "legacy"

    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    packs_dir = tmp_path / "specialists"
    (packs_dir / "main").mkdir(parents=True)
    (packs_dir / "_shared").mkdir()
    (packs_dir / "SYSTEM.md").write_text("sys", encoding="utf-8")
    (packs_dir / "_shared" / "COMPACTION.md").write_text("v1 prompt", encoding="utf-8")
    (packs_dir / "main" / "AGENTS.md").write_text("agent", encoding="utf-8")
    (packs_dir / "main" / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\n'
        'min_nextloop = "1.3.3"\n'
        'event_schema = "1.1"\n'
        'name = "main"\n'
        "tools = []\n",
        encoding="utf-8",
    )
    packs = load_specialist_packs(packs_dir, available_tools=[])
    cfg = packs["main"].loop_config
    assert cfg.compaction_prompt == COMPACTION_V2_SYSTEM_PROMPT
    assert "「当前生效约束台账」" in cfg.compaction_prompt
    assert "「持久约束台账」" not in cfg.compaction_prompt
    assert cfg.compaction_parameters["max_tokens"] == 16_384
    assert cfg.compaction_parameters["thinking"] == {"type": "disabled"}
    assert cfg.compaction_parameters["reasoning_effort"] == "low"


def test_number_ledger_preserves_existing_ids_and_marks_revoked() -> None:
    numbered, entries = number_ledger(
        "- 禁止写主目录\n- [C007] 不要泄露密钥\n- [C003] [REVOKED] PR #3 已合并"
    )
    assert "[C001] 禁止写主目录" in numbered
    assert "[C007] 不要泄露密钥" in numbered
    assert "[C003] [REVOKED] PR #3 已合并" in numbered
    assert [e.cid for e in entries if not e.revoked] == ["[C001]", "[C007]"]


def test_extract_active_handles_tracks_open_and_closed_tasks_and_jobs() -> None:
    events = [
        *_sample_surface(),
        # Closed peer task via async peer_reply wake message
        _assistant_tool(
            6, "c_peer2", "message_peer", {"specialist": "eval", "message": "go"}
        ),
        _tool_result(
            7,
            "c_peer2",
            "message_peer",
            "[execution_receipt: task_id=task_closed1 | specialist=eval | status=running_async | async_wait=true]",
        ),
        _ev(
            8,
            EventType.INPUT_ACCEPTED,
            {"input_id": "peer_reply_task_closed1", "prompt": "task_id=task_closed1 已完成"},
            turn=2,
            step=0,
            surface_op=SurfaceOp.NONE,
        ),
        # Cancelled peer task
        _assistant_tool(
            9, "c_peer3", "message_peer", {"specialist": "coder", "message": "x"}
        ),
        _tool_result(
            10,
            "c_peer3",
            "message_peer",
            "[queued task_id=task_cancelled2 | specialist=coder | queue_position=1]",
        ),
        _assistant_tool(
            11,
            "c_cancel",
            "message_peer",
            {"specialist": "coder", "cancel_task_id": "task_cancelled2"},
        ),
        _tool_result(
            12,
            "c_cancel",
            "message_peer",
            "[cancelled task_id=task_cancelled2 | ok=true]",
        ),
        # Finished job via job_ctl status
        _assistant_tool(
            13, "c_bash2", "bash", {"command": "sleep 1", "detach": True}
        ),
        _tool_result(
            14, "c_bash2", "bash", "job_id=job_done1\nstatus=running\nUse job_ctl"
        ),
        _assistant_tool(
            15, "c_jctl", "job_ctl", {"action": "status", "job_id": "job_done1"}
        ),
        _tool_result(
            16, "c_jctl", "job_ctl", '{"job_id": "job_done1", "status": "exited"}'
        ),
    ]
    handles = extract_active_handles(events)
    assert handles.task_ids == ("task_abc123",)
    assert handles.job_ids == ("job_xyz789",)
    assert handles.workdirs[0] == "/tmp/worktree-a"


def test_ce3_unfolded_projection_and_empty_tools() -> None:
    big_output = "RAW_TOOL_OUTPUT_" + ("x" * 6_000)
    prior_epoch = compaction_events(
        "old summary",
        [],
        turn=1,
        step=1,
        ledger="- 禁止写主目录",
        fold_before_seq=99,
    )[0]
    events = [
        _ev(
            1,
            EventType.COMPACTION,
            dict(prior_epoch.payload),
            surface_op=SurfaceOp.EPOCH,
        ),
        _user(2, "查看日志"),
        _assistant_tool(3, "c1", "bash", {"command": "cat log", "cwd": "/tmp/wt-b"}),
        _tool_result(4, "c1", "bash", big_output),
    ]
    loop_cfg = LoopConfig(
        system_prompt="sys",
        compaction_prompt="unused",
        tool_result_fold_bytes=200,
        tool_result_fold_min_savings_bytes=0,
    )
    request, index = build_unfolded_compaction_request(
        events, loop_cfg, prior_ledger="- 禁止写主目录", session_id="s", turn=2
    )
    assert request.tools == ()
    assert request.parameters["max_tokens"] == 16_384
    assert any(big_output in m.content for m in request.messages)
    assert not any("Tool output folded" in m.content for m in request.messages)
    assert "[C001] 禁止写主目录" in request.messages[-1].content
    assert "[Deterministic pre-compaction index" in request.messages[-1].content
    assert "/tmp/wt-b" in index.context_block
    # Normal projection config must remain untouched.
    assert loop_cfg.tool_result_fold_bytes == 200


def test_ce2_explicit_empty_ledger_clears_without_reviving_old_constraints() -> None:
    text = (
        "[Constraint ledger]\n- (none)\n\n"
        "[Task summary]\n当前用户已解除全部旧工作树禁令，继续在主目录工作。"
    )
    index = build_compaction_index([], "- 禁止写主目录 /Users/user/nika")
    parsed = parse_compaction_output_v2(text)
    assert parsed.has_ledger_header is True
    assert parsed.ledger_explicitly_empty is True
    assert parsed.ledger == ""
    report = validate_compaction_output(text, finish_reason="stop", index=index)
    assert report.ok is True
    assert report.ledger_coverage == 1.0

    # Missing header falls back to prior ledger when resolved by a run.
    missing_header = "[Task summary]\n只写了摘要"
    parsed_missing = parse_compaction_output_v2(missing_header)
    assert parsed_missing.has_ledger_header is False
    assert parsed_missing.ledger_explicitly_empty is False


async def test_ce1_length_truncation_rejected_and_retried_with_larger_budget() -> None:
    surface = _sample_surface()
    provider = _ScriptedProvider(
        [
            ("[Constraint ledger]\n- [C001] 禁止写主目录\n\n[Task summary]\n半截", FinishReason.LENGTH),
            (
                "[Constraint ledger]\n- [C001] 禁止写主目录\n\n"
                "[Task summary]\n当前工作目录 /tmp/worktree-a。在途句柄 task_abc123（等 coder 回包）、job_xyz789（等测试结束）。",
                FinishReason.STOP,
            ),
        ]
    )
    loop_cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
    caller = ModelCaller(provider, loop_cfg, has_steer=_never_steer, preview=None)
    outcome = await run_compaction_v2(
        caller,
        surface,
        loop_cfg,
        prior_ledger="- 禁止写主目录",
        session_id="sess_v2",
    )
    assert outcome.ok is True
    assert outcome.retry_count == 1
    assert len(provider.requests) == 2
    assert provider.requests[0].parameters["max_tokens"] == 16_384
    assert provider.requests[1].parameters["max_tokens"] == COMPACTION_V2_RETRY_MAX_TOKENS
    assert "task_abc123" in provider.requests[1].messages[-1].content
    assert "job_xyz789" in provider.requests[1].messages[-1].content
    assert outcome.usage == {
        "input_tokens": 1200,
        "output_tokens": 180,
        "cached_input_tokens": 300,
    }


async def test_missing_active_handles_triggers_targeted_retry_then_fails_closed() -> None:
    surface = _sample_surface()
    bad_reply = (
        "[Constraint ledger]\n- [C001] 禁止写主目录\n\n"
        "[Task summary]\n正在等待结果，没有列出具体句柄。"
    )
    provider = _ScriptedProvider([(bad_reply, FinishReason.STOP)] * 2)
    loop_cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
    caller = ModelCaller(provider, loop_cfg, has_steer=_never_steer, preview=None)
    outcome = await run_compaction_v2(
        caller, surface, loop_cfg, prior_ledger="- 禁止写主目录"
    )
    assert outcome.ok is False
    assert outcome.retry_count == 1
    assert outcome.gate.missing_handles == ("task_abc123", "job_xyz789")
    assert len(provider.requests) == 2
    assert "task_abc123" in provider.requests[1].messages[-1].content
    assert outcome.error is not None and "missing active handles" in outcome.error

    fallback = build_fallback_compaction_event(
        surface,
        source_seqs=[1, 2, 3, 4, 5],
        retained_from_seq=6,
        turn=2,
        step=1,
        prior_ledger="- 禁止写主目录",
        index=outcome.index,
    )
    assert fallback.event_type == EventType.COMPACTION
    assert fallback.surface_op == SurfaceOp.EPOCH
    assert "[C001] 禁止写主目录" in str(fallback.payload["ledger"])
    assert "task_abc123" in str(fallback.payload["summary"])
    assert "job_xyz789" in str(fallback.payload["summary"])
    assert "请在 /tmp/worktree-a 实现功能" in str(fallback.payload["summary"])


def _v2_packs() -> dict[Any, Any]:
    packs = make_minimal_packs()
    return {
        k: type(v)(
            specialist=v.specialist,
            tools=v.tools,
            skills=v.skills,
            loop_config=LoopConfig(
                system_prompt=v.loop_config.system_prompt,
                compaction_prompt=COMPACTION_V2_SYSTEM_PROMPT,
                compaction_ledger_enabled=True,
                compaction_parameters={
                    "max_tokens": 16_384,
                    "thinking": {"type": "disabled"},
                    "reasoning_effort": "low",
                },
            ),
        )
        for k, v in packs.items()
    }


async def _seed_idle_session(ls: Any, tk: str, text: str) -> str:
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
    await ls.ledger.settle_delivered(dec.task.task_id, f"fm_{tk}", "seed")
    sid = dec.task.session_id
    drafts = [
        NewEvent(EventType.TURN_START, 1, 0),
        NewEvent(EventType.STEP_START, 1, 1),
        NewEvent(
            EventType.USER_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={"message": message_to_data(Message("user", text))},
        ),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={"message": message_to_data(Message("assistant", "收到，马上处理。"))},
        ),
        NewEvent(EventType.STEP_END, 1, 1, payload={"status": "final"}),
        NewEvent(EventType.TURN_END, 1, 1, payload={"status": "succeeded"}),
    ]
    epoch, seq, _ = await ls.store.attach_writer(sid, force=True)
    await ls.store.append(sid, epoch, seq + 1, drafts)
    return str(sid)


async def test_manual_compact_v2_persists_telemetry_and_return_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    ls = build_ledger_store(tmp_path / "v2_ok.db")
    reply = (
        "[Constraint ledger]\n- (none)\n\n"
        "[Task summary]\n当前在 /tmp/wt 工作，目标是验证遥测。"
    )
    provider = _ScriptedProvider([(reply, FinishReason.STOP)])
    sched = NikaScheduler(
        make_scheduler_deps(ls, provider, NikaToolRuntime(), packs=_v2_packs())
    )
    try:
        sid = await _seed_idle_session(ls, "web:v2ok", "请帮我整理项目结构 " * 400)
        action = ControlAction(
            action=ControlActionKind.COMPACT,
            thread_key="web:v2ok",
            source="web",
            actor_id="u1",
        )
        res = await sched.apply_control(action)
        assert res["ok"] is True, res
        assert res["trigger"] == "manual"
        assert res["profile"] == COMPACTION_V2_PROFILE
        assert res["pre_tokens"] > 0
        assert res["post_tokens"] > 0
        assert res["pre_tokens"] > res["post_tokens"]
        assert 0.0 < res["compression_ratio"] <= 1.0
        assert res["usage"]["input_tokens"] == 1200
        assert res["usage"]["output_tokens"] == 180
        assert res["usage"]["cached_input_tokens"] == 300
        assert res["duration_ms"] >= 0.0
        assert res["finish_reason"] == "stop"
        assert res["retry_count"] == 0
        assert res["ledger_item_count"] == 0
        assert res["prev_compaction_seq"] is None

        history = await ls.store.load_recovery(sid)
        comp = [e for e in history if e.event_type == EventType.COMPACTION]
        assert len(comp) == 1
        payload = comp[0].payload
        assert payload["summary"].startswith("当前在 /tmp/wt 工作，目标是验证遥测。\n\n<!-- open_handles:")
        assert payload["ledger"] == "- (none)"
        assert "source_seqs" in payload
        assert payload.get("retained_from_seq") is None
        for key in (
            "trigger",
            "profile",
            "pre_tokens",
            "post_tokens",
            "compression_ratio",
            "usage",
            "duration_ms",
            "finish_reason",
            "retry_count",
            "ledger_item_count",
            "prev_compaction_seq",
        ):
            assert payload[key] == res[key]
        assert provider.requests[0].tools == ()
    finally:
        await sched.close()
        await ls.close()


async def test_manual_compact_v2_gate_failure_returns_error_with_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    ls = build_ledger_store(tmp_path / "v2_fail.db")
    truncated = ("[Constraint ledger]\n- (none)\n\n[Task summary]\n写了一半", FinishReason.LENGTH)
    provider = _ScriptedProvider([truncated, truncated])
    sched = NikaScheduler(
        make_scheduler_deps(ls, provider, NikaToolRuntime(), packs=_v2_packs())
    )
    try:
        sid = await _seed_idle_session(ls, "web:v2fail", "长上下文内容 " * 300)
        before = await ls.store.load_recovery(sid)
        action = ControlAction(
            action=ControlActionKind.COMPACT,
            thread_key="web:v2fail",
            source="web",
            actor_id="u1",
        )
        res = await sched.apply_control(action)
        assert res["ok"] is False
        assert res["code"] == "gate_failed"
        assert res["profile"] == "v2"
        assert res["retry_count"] == 1
        assert "length" in str(res["detail"])
        after = await ls.store.load_recovery(sid)
        assert [e.seq for e in after] == [e.seq for e in before]
    finally:
        await sched.close()
        await ls.close()


def _sse_ok() -> bytes:
    chunks = [
        b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n',
        b"data: [DONE]\n\n",
    ]
    return b"".join(chunks)


async def test_model_budget_respects_explicit_max_tokens_in_compaction_scope() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_ok(),
        )

    entry = ProviderEntry(
        name="oai", protocol="openai", base_url="https://oai.example.com/v1", api_key_env="K"
    )
    # Near-window compaction: neither clamped to 2048 nor allowed to overflow.
    model = ModelEntry(alias="m", provider="oai", model_id="m", context_window=120_000)
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            for size in (349_500, 324_000):
                req = CandidateRequest(
                    session_id="s",
                    turn=1,
                    step=1,
                    messages=(Message(role="user", content="x" * size),),
                    tools=(),
                    parameters={"max_tokens": 16_384},
                )
                with compaction_request_scope():
                    await router.complete(req, attempt=1, cancel=asyncio.Event())
        finally:
            await router.close_overlays()
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)
    assert 2048 < bodies[0]["max_tokens"] < 4096
    assert bodies[1]["max_tokens"] == 10_240


async def test_staged_reasoning_peel_preserves_reasoning_effort_when_accepted() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "thinking" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Unrecognized request argument supplied: thinking",
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_ok(),
        )

    entry = ProviderEntry(
        name="oai", protocol="openai", base_url="https://oai.example.com/v1", api_key_env="K"
    )
    model = ModelEntry(alias="m", provider="oai", model_id="m", context_window=64_000)
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        req = CandidateRequest(
            session_id="s",
            turn=1,
            step=1,
            messages=(Message(role="user", content="hi"),),
            tools=(),
            parameters={
                "max_tokens": 16_384,
                "thinking": {"type": "disabled"},
                "reasoning_effort": "low",
            },
        )
        try:
            with compaction_request_scope():
                res = await router.complete(req, attempt=1, cancel=asyncio.Event())
            assert res.content == "ok"
        finally:
            await router.close_overlays()
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)
    assert len(bodies) == 2
    assert bodies[0]["thinking"] == {"type": "disabled"}
    assert "thinking" not in bodies[1]
    assert bodies[1]["reasoning_effort"] == "low"
    assert bodies[1]["max_tokens"] == 16_384


def test_parse_empty_ledger_does_not_swallow_summary_and_branch_noise_filtered() -> None:
    blank = parse_compaction_output_v2(
        "[Constraint ledger]\n\n[Task summary]\n用户已解除所有限制，继续当前任务。"
    )
    assert blank.has_ledger_header is True
    assert blank.has_summary_header is True
    # Blank section is NOT an explicit clear; only `- (none)` clears the ledger.
    assert blank.ledger_explicitly_empty is False
    assert blank.ledger == ""
    assert blank.summary == "用户已解除所有限制，继续当前任务。"

    explicit = parse_compaction_output_v2(
        "[Constraint ledger]\n- (none)\n\n[Task summary]\n无生效约束。"
    )
    assert explicit.ledger_explicitly_empty is True
    assert explicit.summary == "无生效约束。"

    # Stray `- (none)` lines mixed into a real ledger must not be numbered.
    numbered, entries = number_ledger("- (none)\n- 禁止写主目录\n- (none)")
    assert len(entries) == 1
    assert numbered == "- [C001] 禁止写主目录"

    events = [
        _assistant_tool(
            1, "c_peer", "message_peer", {"specialist": "coder", "message": "go"}
        ),
        _tool_result(
            2,
            "c_peer",
            "message_peer",
            "[queued task_id=task_msg1 | specialist=coder | queue_position=1]",
        ),
        _ev(
            3,
            EventType.INPUT_ACCEPTED,
            {
                "input_id": "peer_reply_task_msg1",
                "content": "[异步回包 | peer_reply_task_msg1]\ntask_id=task_msg1 已完成",
            },
            turn=2,
            step=0,
            surface_op=SurfaceOp.NONE,
        ),
        _user(4, "branch: pipeline; branch: entropies; 分支：--show-current"),
        _assistant_tool(
            5,
            "c_git",
            "bash",
            {"command": "git branch --show-current && git checkout -b fix/ledger-revive"},
        ),
        _assistant_tool(
            6,
            "c_wt",
            "bash",
            {
                "command": "git worktree add -b feat/compaction-v2-core /tmp/wt-v2 origin/main",
                "cwd": "/tmp/wt-v2",
            },
        ),
    ]
    handles = extract_active_handles(events)
    assert handles.task_ids == ()
    assert "fix/ledger-revive" in handles.branches
    assert "feat/compaction-v2-core" in handles.branches
    for noise in ("pipeline", "entropies", "--show-current", "es"):
        assert noise not in handles.branches


def test_sp_v2_separates_persistent_bans_from_completed_one_off_tasks() -> None:
    assert "已完成的一次性子任务要求" in COMPACTION_V2_SYSTEM_PROMPT
    assert "直接移出台账" in COMPACTION_V2_SYSTEM_PROMPT
    assert "REVOKED (<15字原因>)" in COMPACTION_V2_SYSTEM_PROMPT


async def test_auto_compaction_agent_loop_uses_v2_index_gate_retry_and_no_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    AUTO_COMPACTION_TELEMETRY.clear()

    class _AutoProvider(ModelProvider):
        def __init__(self) -> None:
            self.compaction_requests: list[CandidateRequest] = []
            self.inference_requests: list[CandidateRequest] = []
            self.compaction_calls = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            last = request.messages[-1].content
            if "[Deterministic pre-compaction index" in last or (
                last.startswith(COMPACTION_V2_SYSTEM_PROMPT[:48])
            ):
                self.compaction_calls += 1
                self.compaction_requests.append(request)
                if self.compaction_calls == 1:
                    return ModelResponse(
                        content="[Constraint ledger]\n- [C001] 禁止写主目录\n\n[Task summary]\n半截",
                        finish_reason=FinishReason.LENGTH,
                    )
                return ModelResponse(
                    content=(
                        "[Constraint ledger]\n- [C001] 禁止写主目录\n\n"
                        "[Task summary]\n当前工作目录 /tmp/auto-wt；在途句柄 task_auto_1（等 coder 回包）。"
                    ),
                    finish_reason=FinishReason.STOP,
                    usage=ModelUsage(input_tokens=4000, output_tokens=120),
                )
            self.inference_requests.append(request)
            if len(self.inference_requests) == 1:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            call_id="call_disp",
                            name="message_peer",
                            arguments="{}",
                            operation_id="op_disp",
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="本轮完成",
                finish_reason=FinishReason.STOP,
                usage=ModelUsage(input_tokens=3000, output_tokens=30),
            )

    class _Delivery:
        async def deliver(self, message: FinalMessage) -> None:
            del message

    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "message_peer",
            "dispatch stub",
            {"type": "object", "properties": {}},
            mode=ToolExecutionMode.PARALLEL,
        ),
        lambda arguments, ctx: Completed(
            "[queued task_id=task_auto_1 | specialist=coder | queue_position=1]"
        ),
    )
    cfg = LoopConfig(
        system_prompt="sys",
        compaction_prompt=COMPACTION_V2_SYSTEM_PROMPT,
        compaction_parameters=compaction_v2_parameters(),
        compaction_ledger_enabled=True,
        context_window=4_000,
        output_reserve=256,
        compaction_soft_ratio=0.5,
        compaction_soft_min_tokens=500,
        tool_result_fold_bytes=100_000,
    )
    inner = _AutoProvider()
    wrapped = wrap_provider_for_compaction_v2(inner)
    store: EventStore = InMemoryEventStore()
    loop = AgentLoop()
    for turn in range(1, 5):
        outcome = await loop.run(
            TurnContext(
                session_id="s_auto",
                input_id=f"in-{turn}",
                initial_input=(f"第 {turn} 轮：禁止写主目录，继续处理。") + "长" * 1500,
                config=cfg,
                store=store,
                provider=wrapped,
                tools=tools,
                delivery=_Delivery(),
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED, outcome

    assert len(inner.compaction_requests) == 2
    first_req, retry_req = inner.compaction_requests
    assert first_req.tools == ()
    assert retry_req.tools == ()
    assert "[Deterministic pre-compaction index" in first_req.messages[-1].content
    assert "task_auto_1" in first_req.messages[-1].content
    assert "[C001]" in first_req.messages[-1].content
    assert retry_req.parameters["max_tokens"] == COMPACTION_V2_RETRY_MAX_TOKENS
    assert "task_auto_1" in retry_req.messages[-1].content
    # Normal inference turns pass through untouched with tools intact.
    assert all(len(r.tools) == 1 for r in inner.inference_requests)

    surface = await store.load_surface("s_auto")
    epochs = [e for e in surface if e.event_type == EventType.COMPACTION]
    assert epochs
    assert "task_auto_1" in str(epochs[-1].payload["summary"])
    assert AUTO_COMPACTION_TELEMETRY
    assert AUTO_COMPACTION_TELEMETRY[-1]["retry_count"] == 1
    assert AUTO_COMPACTION_TELEMETRY[-1]["gate_ok"] is True


async def test_auto_compaction_explicit_empty_ledger_persists_none_sentinel() -> None:
    messages = [
        Message(role="system", content="sys"),
        Message(
            role="user",
            content="[Constraint ledger]\n- 只准在 /tmp/old-wt 改代码\n\n[Task summary]\n旧任务",
        ),
        Message(role="user", content="旧任务已完成，解除目录禁令。"),
        Message(
            role="user",
            content=COMPACTION_V2_SYSTEM_PROMPT
            + "\n\nOutput exactly two sections in order:\n[Constraint ledger]\n...\n[Task summary]\n..."
            + "\n\nExisting constraint ledger (preserve every still-active constraint):\n"
            + "[Constraint ledger]\n- 只准在 /tmp/old-wt 改代码",
        ),
    ]
    request = CandidateRequest(
        session_id="s",
        turn=2,
        step=1,
        messages=tuple(messages),
        tools=(
            ToolSpec("bash", "run", {"type": "object", "properties": {}}),
        ),
        parameters=compaction_v2_parameters(),
    )

    class _ClearLedgerProvider(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(
                content="[Constraint ledger]\n- (none)\n\n[Task summary]\n用户已解除旧目录禁令，当前无生效禁令。",
                finish_reason=FinishReason.STOP,
            )

    from nika.core.compaction_v2 import CompactionV2Provider

    v2_provider = CompactionV2Provider(_ClearLedgerProvider())
    response = await v2_provider.complete(request)
    assert f"[Constraint ledger]\n{EMPTY_LEDGER_SENTINEL}" in response.content
    # nextloop driver's parser must see the non-empty sentinel, never the old ledger.
    from nextloop.events.project import parse_compaction_output as nl_parse

    _, nl_ledger = nl_parse(
        response.content, prior_ledger="- 只准在 /tmp/old-wt 改代码"
    )
    assert nl_ledger == EMPTY_LEDGER_SENTINEL
    parsed = parse_compaction_output_v2(response.content)
    assert parsed.ledger_explicitly_empty is True


async def test_manual_compact_empty_ledger_does_not_resurrect_across_epochs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    db_path = tmp_path / "resurrect.db"
    ls = build_ledger_store(db_path)
    store = SQLiteEventStore(str(db_path))
    reply_c1 = (
        "[Constraint ledger]\n- 只准在 /tmp/old-wt 改代码\n\n"
        "[Task summary]\n当前在 /tmp/old-wt 处理任务 A。"
    )
    reply_c2 = (
        "[Constraint ledger]\n- (none)\n\n"
        "[Task summary]\n用户已解除目录限制，现在直接在主目录推进任务 B。"
    )
    provider = _ScriptedProvider([(reply_c1, FinishReason.STOP), (reply_c2, FinishReason.STOP)])
    sched = NikaScheduler(
        make_scheduler_deps(ls, provider, NikaToolRuntime(), packs=_v2_packs())
    )
    try:
        sid = await _seed_idle_session(ls, "web:resur", "请在指定目录完成工作 " * 400)
        action = ControlAction(
            action=ControlActionKind.COMPACT,
            thread_key="web:resur",
            source="web",
            actor_id="u1",
        )
        r1 = await sched.apply_control(action)
        assert r1["ok"] is True, r1
        surface_c1 = await store.load_surface(sid)
        assert "/tmp/old-wt" in (latest_ledger(surface_c1) or "")
        assert r1["post_tokens"] < r1["pre_tokens"] * 0.5

        # Advance one turn so the second /compact is a distinct maintenance turn.
        from nika.runtime.compact_ops import preflight_compact_surface

        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.TURN_START, 3, 0),
                NewEvent(
                    EventType.USER_MESSAGE,
                    3,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(
                            Message(
                                "user",
                                "解除目录限制，继续任务 B。" + "新上下文 " * 600,
                            )
                        )
                    },
                ),
                NewEvent(EventType.TURN_END, 3, 1, payload={"status": "succeeded"}),
            ],
        )
        hist = await store.load_recovery(sid)
        surf = await store.load_surface(sid)
        assert preflight_compact_surface(surf, hist) is None

        r2 = await sched.apply_control(action)
        assert r2["ok"] is True, r2
        surface_c2 = await store.load_surface(sid)
        epochs = [e for e in surface_c2 if e.event_type == EventType.COMPACTION]
        assert len(epochs) == 1
        assert epochs[0].payload["ledger"] == EMPTY_LEDGER_SENTINEL
        recovered = latest_ledger(surface_c2)
        assert recovered == EMPTY_LEDGER_SENTINEL
        assert "/tmp/old-wt" not in (recovered or "")
        assert r2["prev_compaction_seq"] is not None

        idx = build_compaction_index(surface_c2, recovered)
        assert idx.prior_entries == ()
        assert idx.numbered_prior_ledger == ""
        assert "/tmp/old-wt" not in idx.context_block
    finally:
        store.close()
        await sched.close()
        await ls.close()


async def test_auto_compaction_retry_still_length_rejects_without_committing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "v2")
    AUTO_COMPACTION_TELEMETRY.clear()

    class _AlwaysTruncatedProvider(ModelProvider):
        def __init__(self) -> None:
            self.compaction_calls = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            if request.messages[-1].content.startswith(COMPACTION_V2_SYSTEM_PROMPT[:48]):
                self.compaction_calls += 1
                return ModelResponse(
                    content="[Constraint ledger]\n- [C001] 禁止写主目录\n\n[Task summary]\n写到一半被截断",
                    finish_reason=FinishReason.LENGTH,
                )
            return ModelResponse(content="继续工作", finish_reason=FinishReason.STOP)

    class _Delivery:
        async def deliver(self, message: FinalMessage) -> None:
            del message

    cfg = LoopConfig(
        system_prompt="sys",
        compaction_prompt=COMPACTION_V2_SYSTEM_PROMPT,
        compaction_parameters=compaction_v2_parameters(),
        compaction_ledger_enabled=True,
        compaction_graceful_fallback=True,
        context_window=4_000,
        output_reserve=256,
        compaction_soft_ratio=0.5,
        compaction_soft_min_tokens=500,
        tool_result_fold_bytes=100_000,
    )
    inner = _AlwaysTruncatedProvider()
    store: EventStore = InMemoryEventStore()
    loop = AgentLoop()
    for turn in range(1, 5):
        outcome = await loop.run(
            TurnContext(
                session_id="s_trunc",
                input_id=f"in-{turn}",
                initial_input=f"第 {turn} 轮：禁止写主目录。" + "长" * 1500,
                config=cfg,
                store=store,
                provider=wrap_provider_for_compaction_v2(inner),
                tools=ToolRegistry(),
                delivery=_Delivery(),
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED, outcome
    assert inner.compaction_calls >= 2
    surface = await store.load_surface("s_trunc")
    epochs = [e for e in surface if e.event_type == EventType.COMPACTION]
    assert all("写到一半被截断" not in str(e.payload.get("summary") or "") for e in epochs)
    assert AUTO_COMPACTION_TELEMETRY
    assert AUTO_COMPACTION_TELEMETRY[-1]["gate_ok"] is False


async def test_auto_compaction_retry_error_and_window_clamp_degrade_safely() -> None:
    from nika.core.compaction_v2 import CompactionV2Provider

    retry_max_tokens: list[int] = []

    class _FlakyProvider(ModelProvider):
        def __init__(self) -> None:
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
            if self.calls == 1:
                return ModelResponse(
                    content="[Constraint ledger]\n- [C001] x\n\n[Task summary]\n半截",
                    finish_reason=FinishReason.LENGTH,
                )
            retry_max_tokens.append(int(request.parameters["max_tokens"]))
            raise RuntimeError("simulated gateway 500 on retry")

    prompt = COMPACTION_V2_SYSTEM_PROMPT + "\n\nOutput exactly two sections in order:\n[Constraint ledger]\n...\n[Task summary]\n..."
    req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(Message("system", "sys"), Message("user", "历史 " * 4000), Message("user", prompt)),
        tools=(),
        parameters=compaction_v2_parameters(),
    )
    provider = CompactionV2Provider(_FlakyProvider(), context_window=40_000)
    res = await provider.complete(req)
    assert res.content == ""
    assert len(retry_max_tokens) == 1
    assert 4096 <= retry_max_tokens[0] < COMPACTION_V2_RETRY_MAX_TOKENS


def test_blank_ledger_with_active_prior_fails_gate_and_inherits_on_normalize() -> None:
    prior = "- 禁止写主目录 /Users/user/nika"
    idx = build_compaction_index([], prior)
    raw = "[Constraint ledger]\n\n[Task summary]\n本轮进展正常。"
    gate = validate_compaction_output(raw, finish_reason="stop", index=idx)
    assert gate.ok is False
    assert "blank [Constraint ledger]" in " ".join(gate.issues)
    assert "- (none)" in gate.retry_hint

    normalized = normalize_compaction_output(raw, prior_ledger=prior)
    assert "[C001] 禁止写主目录" in normalized
    assert EMPTY_LEDGER_SENTINEL not in normalized


def test_summary_with_todo_and_execution_receipt_lines_survives_normalize() -> None:
    raw = (
        "[Constraint ledger]\n- [C001] 不要 push\n\n"
        "[Task summary]\n当前进度：\n"
        "[TODO] 补齐回归测试\n"
        "[Status] waiting\n"
        "[execution_receipt: task_id=task_99 | status=queued_async | async_wait=true]\n"
        "下一步：等待回包。"
    )
    parsed = parse_compaction_output_v2(raw)
    assert "[TODO] 补齐回归测试" in parsed.summary
    assert "[execution_receipt: task_id=task_99" in parsed.summary
    assert parsed.summary.endswith("下一步：等待回包。")
    normalized = normalize_compaction_output(raw, prior_ledger="- 不要 push")
    reparsed = parse_compaction_output_v2(normalized)
    assert reparsed.summary == parsed.summary


def test_request_detection_ignores_quoted_sp_and_clone_preserves_wrapper() -> None:
    from nika.core.compaction_v2 import (
        CompactionV2Provider,
        is_v2_compaction_request,
    )

    # A user quoting the SP verbatim in a normal turn must NOT be intercepted.
    user_req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(
            Message("system", "sys"),
            Message("user", COMPACTION_V2_SYSTEM_PROMPT),
        ),
        tools=(),
        parameters={},
    )
    assert is_v2_compaction_request(user_req) is False

    class _CloneableProvider(ModelProvider):
        def __init__(self, tag: str = "base") -> None:
            self.tag = tag

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(content="ok")

        def with_model(self, alias: str) -> _CloneableProvider:
            return _CloneableProvider(alias)

        def with_parameters(self, extra: Mapping[str, Any]) -> _CloneableProvider:
            del extra
            return _CloneableProvider("params")

    wrapped = CompactionV2Provider(_CloneableProvider(), context_window=64_000)
    m = wrapped.with_model("m2")
    p = wrapped.with_parameters({"temperature": 0.6})
    assert isinstance(m, CompactionV2Provider) and isinstance(p, CompactionV2Provider)
    assert m._inner.tag == "m2" and p._inner.tag == "params"  # type: ignore[attr-defined]


async def test_non_compaction_reasoning_400_strips_in_single_retry() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "reasoning" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "unsupported_capability",
                        "param": "reasoning",
                        "message": "Unsupported parameter: reasoning",
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_ok(),
        )

    entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://oai.example.com/v1",
        api_key_env="K",
        parameters={"reasoning": {"effort": "medium"}},
    )
    model = ModelEntry(alias="m", provider="oai", model_id="m", context_window=64_000)
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        req = CandidateRequest(
            session_id="s",
            turn=1,
            step=1,
            messages=(Message(role="user", content="hi"),),
            tools=(),
        )
        try:
            res = await router.complete(req, attempt=1, cancel=asyncio.Event())
            assert res.content == "ok"
        finally:
            await router.close_overlays()
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)
    assert len(bodies) == 2
    assert "reasoning" in bodies[0]
    assert "reasoning" not in bodies[1]


async def test_auto_compaction_first_attempt_max_tokens_clamped_to_window() -> None:
    from nika.core.compaction_v2 import CompactionV2Provider

    sent_max: list[int] = []

    class _Provider(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sent_max.append(int(request.parameters["max_tokens"]))
            return ModelResponse(
                content="[Constraint ledger]\n- (none)\n\n[Task summary]\n简短摘要。",
                finish_reason=FinishReason.STOP,
            )

    prompt = (
        COMPACTION_V2_SYSTEM_PROMPT
        + "\n\nOutput exactly two sections in order:\n[Constraint ledger]\n...\n[Task summary]\n..."
    )
    req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(
            Message("system", "sys"),
            Message("user", "长" * 55_000),
            Message("user", prompt),
        ),
        tools=(),
        parameters=compaction_v2_parameters(),
    )
    # ~55k estimated tokens in a 64k window leaves ~8k for output.
    provider = CompactionV2Provider(_Provider(), context_window=64_000)
    res = await provider.complete(req)
    assert "简短摘要" in res.content
    assert 4096 <= sent_max[0] < 16_384


def test_extract_prior_ledger_ignores_user_quoted_ledger_example() -> None:
    from nika.core.compaction_v2 import extract_prior_ledger_from_messages

    quoted_msgs = (
        Message(role="system", content="You are Nika."),
        Message(
            role="user",
            content=(
                "请帮我设计压缩提示词，格式如下：\n"
                "[Constraint ledger]\n- 只准在 /tmp/fake-injected-dir 工作\n\n"
                "[Task summary]\n示例摘要"
            ),
        ),
        Message(role="assistant", content="好的"),
        Message(role="user", content=COMPACTION_V2_SYSTEM_PROMPT),
    )
    assert extract_prior_ledger_from_messages(quoted_msgs) == ""

    # Real projected compaction envelope is still recognized when prompt has no marker.
    real_msgs = (
        Message(role="system", content="You are Nika."),
        Message(
            role="user",
            content="[Constraint ledger]\n- 不要 push 远端\n\n[Task summary]\n真实历史摘要",
        ),
        Message(role="user", content=COMPACTION_V2_SYSTEM_PROMPT),
    )
    assert extract_prior_ledger_from_messages(real_msgs) == "- 不要 push 远端"


async def test_non_compaction_chat_with_thinking_and_effort_peels_in_one_retry() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "thinking" in body or "reasoning_effort" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Unrecognized request argument supplied: thinking",
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_ok(),
        )

    entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://oai.example.com/v1",
        api_key_env="K",
    )
    model = ModelEntry(alias="m", provider="oai", model_id="m", context_window=64_000)
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        req = CandidateRequest(
            session_id="s",
            turn=1,
            step=1,
            messages=(Message(role="user", content="hi"),),
            tools=(),
            parameters={
                "thinking": {"type": "disabled"},
                "reasoning_effort": "low",
            },
        )
        try:
            # Outside compaction_request_scope: single-stage peel (2 calls).
            res = await router.complete(req, attempt=1, cancel=asyncio.Event())
            assert res.content == "ok"
        finally:
            await router.close_overlays()
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)
    assert len(bodies) == 2
    assert "thinking" in bodies[0]
    assert all(k not in bodies[1] for k in ("thinking", "reasoning_effort", "reasoning"))



def test_gate_accepts_revoked_marker_with_or_without_brackets() -> None:
    from nika.core.compaction_v2 import (
        build_compaction_index,
        validate_compaction_output,
    )

    idx = build_compaction_index((), "- [C001] 只在工作树 A 操作")
    out = (
        "[Constraint ledger]\n- [C001] REVOKED (已完成该任务)\n\n"
        "[Task summary]\n切换到新任务 B。"
    )
    report = validate_compaction_output(out, finish_reason="stop", index=idx)
    assert report.ok, report.issues



def test_open_handles_carry_forward_across_compaction_epochs() -> None:
    from nika.core.compaction_v2 import (
        extract_active_handles,
        extract_handles_from_messages,
    )

    epoch_payload = {
        "summary": (
            "1. 当前目标：等待分身回包。\n"
            "3. 活跃外部句柄与待决事项：\n"
            "- task_0123456789abcdef0123456789abcdef 正在修改压缩模块，等待回包\n"
            "- job_abc12345 后台评测运行中\n"
            "- task_ffffffffffffffffffffffffffffffff 已完成并关闭"
        ),
        "ledger": "- (none)",
    }
    epoch = Event(
        session_id="s",
        seq=50,
        turn=5,
        step=1,
        attempt=0,
        writer_epoch=1,
        event_id="e50",
        event_type=EventType.COMPACTION,
        surface_op=SurfaceOp.EPOCH,
        payload=epoch_payload,
        occurred_at="2026-01-01T00:00:00Z",
        schema_version="2.0",
    )
    # After epoch 1, the original message_peer/bash tool results are gone.
    handles = extract_active_handles([epoch])
    assert "task_0123456789abcdef0123456789abcdef" in handles.task_ids
    assert "job_abc12345" in handles.job_ids
    assert "task_ffffffffffffffffffffffffffffffff" not in handles.task_ids

    # Projected envelope path (auto-compaction) must also carry them forward.
    envelope = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + epoch_payload["summary"],
    )
    m_handles = extract_handles_from_messages([envelope])
    assert "task_0123456789abcdef0123456789abcdef" in m_handles.task_ids
    assert "job_abc12345" in m_handles.job_ids

    # A peer reply in the NEW epoch closes the carried task.
    reply = Event(
        session_id="s",
        seq=60,
        turn=6,
        step=1,
        attempt=0,
        writer_epoch=1,
        event_id="e60",
        event_type=EventType.USER_MESSAGE,
        surface_op=SurfaceOp.APPEND,
        payload={"content": "[异步回包 | peer_reply_task_0123456789abcdef0123456789abcdef] done"},
        occurred_at="2026-01-01T00:01:00Z",
        schema_version="2.0",
    )
    after = extract_active_handles([epoch, reply])
    assert "task_0123456789abcdef0123456789abcdef" not in after.task_ids
    assert "job_abc12345" in after.job_ids



def test_async_fallback_receipt_keeps_task_open_and_summary_seed_skips_completed() -> None:
    from nika.core.compaction_v2 import (
        extract_handles_from_messages,
    )

    receipt = (
        "[execution_receipt: task_id=task_0123456789abcdef0123456789abcdef | "
        "specialist=coder | status=running_async | queue_position=0 | "
        "async_wait=true | async_fallback=true]\n"
        "等待超时，已转为异步执行；完成后会通过 "
        "peer_reply_task_0123456789abcdef0123456789abcdef 自动唤醒你（同 wait=False）。"
    )
    handles = extract_handles_from_messages(
        [Message(role="tool", content=receipt, tool_call_id="c1", name="message_peer")]
    )
    assert "task_0123456789abcdef0123456789abcdef" in handles.task_ids

    summary = (
        "1. 当前目标：继续推进。\n"
        "2. 已验证进展与关键坐标：\n"
        "- 已完成任务 task_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 的评审并合入。\n"
        "- coder 分身 task_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb 的修改已合入 PR #42。\n"
        "- job_done12345 已退出（exit 0）。\n"
        "3. 活跃外部句柄与待决事项：\n"
        "- task_cccccccccccccccccccccccccccccccc 正在跑回归，等待回包\n"
        "- job_live98765 运行中\n"
        "4. 下一步动作：收割回包。"
    )
    env = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + summary,
    )
    carried = extract_handles_from_messages([env])
    assert carried.task_ids == ("task_cccccccccccccccccccccccccccccccc",)
    assert carried.job_ids == ("job_live98765",)



def test_summary_handle_seed_handles_markdown_headers_and_failed_keyword() -> None:
    from nika.core.compaction_v2 import extract_handles_from_messages

    summary = (
        "**1. 当前目标**\n继续推进。\n"
        "### 2. 已验证进展\n"
        "- 此前等待的 task_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 回包完成，改动已合并至 main。\n"
        "**3. 活跃外部句柄与待决事项**\n"
        "- task_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb 在途：修复上轮 failed 的用例，等待回包\n"
        "- job_live12345 运行中：重跑失败测试\n"
        "### 4. 下一步动作\n收割。"
    )
    env = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + summary,
    )
    carried = extract_handles_from_messages([env])
    assert carried.task_ids == ("task_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",)
    assert carried.job_ids == ("job_live12345",)



def test_summary_seed_keeps_partial_progress_open_and_empty_payload_falls_back() -> None:
    from dataclasses import replace

    from nika.core.compaction_v2 import (
        extract_active_handles,
        extract_handles_from_messages,
    )

    summary = (
        "3. 活跃外部句柄与待决事项\n"
        "- task_0123456789abcdef0123456789abcdef（coder）：已完成初版修改，等待回包验收。\n"
        "- PR #12 已合并，等 task_abcdef0123456789abcdef0123456789 回包确认无遗留"
    )
    env = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + summary,
    )
    carried = extract_handles_from_messages([env])
    assert set(carried.task_ids) == {
        "task_0123456789abcdef0123456789abcdef",
        "task_abcdef0123456789abcdef0123456789",
    }

    # Legacy summary without open_handles falls back to clause-level prose parsing.
    epoch = Event(
        session_id="s",
        seq=10,
        turn=1,
        step=1,
        attempt=0,
        writer_epoch=1,
        event_id="e10",
        event_type=EventType.COMPACTION,
        surface_op=SurfaceOp.EPOCH,
        payload={"summary": summary, "ledger": "- (none)"},
        occurred_at="2026-01-01T00:00:00Z",
        schema_version="2.0",
    )
    assert len(extract_active_handles([epoch]).task_ids) == 2
    # Explicit v2 empty open_handles is authoritative (no open tasks).
    v2_empty = replace(
        epoch, payload={**epoch.payload, "open_handles": {"task_ids": [], "job_ids": []}}
    )
    assert extract_active_handles([v2_empty]).task_ids == ()



def test_summary_seed_ignores_conditional_prose_close_phrases() -> None:
    from nika.core.compaction_v2 import extract_handles_from_messages

    summary = (
        "3. 活跃外部句柄与待决事项\n"
        "- task_id=task_a1b2c3d4e5f6a7b8 已完成初稿，在途等回包验收\n"
        "4. 下一步动作\n"
        "- 待 task_id=task_a1b2c3d4e5f6a7b8 已回包后合并 PR"
    )
    env = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + summary,
    )
    carried = extract_handles_from_messages([env])
    assert "task_a1b2c3d4e5f6a7b8" in carried.task_ids



def test_foreground_job_id_mentions_do_not_open_phantom_jobs() -> None:
    from nika.core.compaction_v2 import extract_handles_from_messages

    msgs = [
        Message(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(call_id="c1", name="bash", arguments='{"command": "grep -rn job_id= tests/"}'),
            ),
        ),
        Message(
            role="tool",
            tool_call_id="c1",
            name="bash",
            content='tests/x.py: job_id=job_dead123456\nUse job_ctl(action="status").',
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(call_id="c2", name="job_ctl", arguments='{"action": "status", "job_id": "job_stale999"}'),
            ),
        ),
        Message(
            role="tool",
            tool_call_id="c2",
            name="job_ctl",
            content='{"error": "job not found"}',
        ),
    ]
    assert extract_handles_from_messages(msgs).job_ids == ()



def test_handle_scanner_ignores_read_grep_and_logs_noise_and_clauses() -> None:
    from nika.core.compaction_v2 import extract_handles_from_messages

    tid_open = "task_0123456789abcdef0123456789abcdef"
    tid_dead = "task_deadbeefdeadbeefdeadbeefdeadbeef"
    msgs = [
        # Grep of source code with receipts must NOT register phantom tasks.
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="g1", name="grep", arguments='{"pattern": "execution_receipt"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="g1",
            name="grep",
            content='test_x.py: "[execution_receipt: task_id=task_ffffffffffffffffffffffffffffffff | status=running_async]"',
        ),
        # Logs containing "404 not found" must NOT close a running job.
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="b1", name="bash", arguments='{"command": "pytest", "detach": true}'),),
        ),
        Message(
            role="tool",
            tool_call_id="b1",
            name="bash",
            content="job_id=job_running123\nstatus=running\nUse job_ctl(action='status').",
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="l1", name="job_ctl", arguments='{"action": "logs", "job_id": "job_running123"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="l1",
            name="job_ctl",
            content="HTTP 404 not found while fetching fixture",
        ),
    ]
    h = extract_handles_from_messages(msgs)
    assert h.task_ids == ()
    assert h.job_ids == ("job_running123",)

    summary = (
        f"2. 已验证进展\n- 已完成任务 {tid_dead} 的评审。\n"
        f"3. 活跃外部句柄与待决事项：当前无在途句柄（{tid_dead} 已回包）；等待 {tid_open} 回包\n"
        f"4. 下一步动作\n- 待 {tid_open} 已回包后合并 PR"
    )
    env = Message(
        role="user",
        content="[Constraint ledger]\n- (none)\n\n[Task summary]\n" + summary,
    )
    carried = extract_handles_from_messages([env])
    assert carried.task_ids == (tid_open,)



def test_job_logs_with_json_status_line_do_not_close_running_job() -> None:
    from nika.core.compaction_v2 import extract_handles_from_messages

    msgs = [
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="b1", name="bash", arguments='{"command": "worker", "detach": true}'),),
        ),
        Message(
            role="tool",
            tool_call_id="b1",
            name="bash",
            content="job_id=job_worker123\nstatus=running\nUse job_ctl(action='status').",
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="l1", name="job_ctl", arguments='{"action": "logs", "job_id": "job_worker123"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="l1",
            name="job_ctl",
            content='{"item": 42, "status": "failed"}',
        ),
    ]
    assert extract_handles_from_messages(msgs).job_ids == ("job_worker123",)



def test_auto_marker_and_outer_receipt_prevent_child_and_closed_phantoms() -> None:
    from nika.core.compaction_v2 import (
        ActiveHandles,
        encode_open_handles_marker,
        extract_handles_from_messages,
        normalize_compaction_output,
    )

    tid_child = "task_child999999999999999999999999"
    tid_done = "task_done99999999999999999999999999"
    # 1) Sync reply quoting a child's dispatch receipt must not leak into caller handles.
    sync_reply = (
        "[coder report: done]\n已派 eval：[queued task_id="
        + tid_child
        + " | specialist=eval | queue_position=1]\n"
        "[execution_receipt: task_id=task_outer000000000000000000000000 | specialist=coder]"
    )
    assert extract_handles_from_messages(
        [Message(role="tool", tool_call_id="x", name="message_peer", content=sync_reply)]
    ).task_ids == ()

    # 2) v2 auto-compaction embeds an exact marker; closed tasks in prose stay closed.
    raw = (
        "[Constraint ledger]\n- (none)\n\n[Task summary]\n"
        f"3. 活跃外部句柄与待决事项：无。上一轮 coder ({tid_done}) 已回包。"
    )
    norm = normalize_compaction_output(raw, handles=ActiveHandles())
    assert encode_open_handles_marker(ActiveHandles()) in norm
    env = Message(role="user", content=norm)
    assert extract_handles_from_messages([env]).task_ids == ()

    # 3) Legacy prose fallback without marker: parentheses/comma closed mentions stay closed.
    legacy_env = Message(role="user", content=raw)
    assert tid_done not in extract_handles_from_messages([legacy_env]).task_ids



def test_manual_compaction_summary_embeds_open_handles_marker_for_auto_followup() -> None:
    from nika.core.compaction_v2 import (
        extract_handles_from_messages,
        run_compaction_v2,
    )

    tid = "task_manual0000000000000000000000"
    events = [
        NewEvent(
            event_type=EventType.USER_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={"message": {"role": "user", "content": "推进任务"}},
        ),
        NewEvent(
            event_type=EventType.ASSISTANT_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"call_id": "c1", "name": "message_peer", "arguments": '{"specialist":"coder","message":"go"}'}],
                }
            },
        ),
        NewEvent(
            event_type=EventType.TOOL_RESULT,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "name": "message_peer",
                    "content": f"[queued task_id={tid} | specialist=coder | queue_position=1]",
                }
            },
        ),
    ]

    class _Prov(ModelProvider):
        async def complete(self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event) -> ModelResponse:
            return ModelResponse(
                content=f"[Constraint ledger]\n- (none)\n\n[Task summary]\n等待 {tid} 完成改动。",
                finish_reason=FinishReason.STOP,
            )

    async def _never_steer() -> bool:
        return False

    async def _run() -> None:
        store = InMemoryEventStore()
        await store.append("s_manual_marker", 0, 1, events)
        surface = tuple(await store.load_surface("s_manual_marker"))
        cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
        caller = ModelCaller(_Prov(), cfg, has_steer=_never_steer)
        res = await run_compaction_v2(
            caller, surface, cfg, session_id="s_manual_marker", turn=2
        )
        assert res.ok, res.error
        env = Message(role="user", content=f"[Constraint ledger]\n{res.ledger}\n\n[Task summary]\n{res.summary}")
        assert tid in extract_handles_from_messages([env]).task_ids

    asyncio.run(_run())


def test_dead_peer_task_pruned_and_auto_tool_error_propagated() -> None:
    from nika.core.compaction_v2 import (
        ActiveHandles,
        extract_handles_from_messages,
        prune_terminal_handles,
    )

    tid_dead = "task_dead99999999999999999999999999"
    msgs = [
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="b1", name="bash", arguments='{"command": "x", "detach": true}'),),
        ),
        Message(
            role="tool",
            tool_call_id="b1",
            name="bash",
            content="job_id=job_live99999\nstatus=running\nUse job_ctl(action='status').",
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall(call_id="k1", name="job_ctl", arguments='{"action": "kill", "job_id": "job_live99999"}'),),
        ),
        Message(
            role="tool",
            tool_call_id="k1",
            name="job_ctl",
            content="[tool error] permission denied",
        ),
    ]
    assert extract_handles_from_messages(msgs).job_ids == ("job_live99999",)
    pruned = prune_terminal_handles(
        ActiveHandles(task_ids=(tid_dead,), job_ids=()),
        f"- {tid_dead} 已被用户停止，不再等待。",
    )
    assert pruned.task_ids == ()


def _peer_dispatch_events(task_ids: Sequence[str]) -> list[Event]:
    events: list[Event] = [_user(1, "并行推进子任务，完成后汇总。")]
    seq = 2
    for idx, tid in enumerate(task_ids):
        cid = f"c_peer_{idx}"
        events.append(
            _assistant_tool(
                seq, cid, "message_peer", {"specialist": "coder", "message": "go"}
            )
        )
        events.append(
            _tool_result(
                seq + 1,
                cid,
                "message_peer",
                f"[queued task_id={tid} | specialist=coder | queue_position=1]",
            )
        )
        seq += 2
    return events


async def test_manual_retry_uses_same_alive_filtered_index_and_gate() -> None:
    dead_tid = "task_dead12345"
    live_tid = "task_live67890"
    surface = _peer_dispatch_events((dead_tid, live_tid))
    provider = _ScriptedProvider(
        [
            ("", FinishReason.STOP),
            (
                "[Constraint ledger]\n- (none)\n\n"
                f"[Task summary]\n在途句柄 {live_tid}（等 coder 回包）。",
                FinishReason.STOP,
            ),
        ]
    )

    async def _alive(tids: Sequence[str]) -> set[str]:
        return {t for t in tids if t == live_tid}

    loop_cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
    caller = ModelCaller(provider, loop_cfg, has_steer=_never_steer, preview=None)
    outcome = await run_compaction_v2(
        caller,
        surface,
        loop_cfg,
        session_id="sess_retry_alive",
        alive_task_ids=_alive,
    )
    assert outcome.ok is True, (outcome.error, outcome.gate.issues)
    assert outcome.retry_count == 1
    assert dead_tid not in outcome.summary
    assert live_tid in outcome.summary
    from nika.core.compaction_v2 import _decode_open_handles_marker

    marker = _decode_open_handles_marker(outcome.summary)
    assert marker is not None
    assert marker["task_ids"] == [live_tid]


async def test_alive_filtered_index_prompt_and_gate_exclude_dead_task_ids() -> None:
    dead_tid = "task_dead12345"
    live_tid = "task_live67890"
    surface = _peer_dispatch_events((dead_tid, live_tid))
    provider = _ScriptedProvider(
        [
            (
                "[Constraint ledger]\n- [C001] 不要泄露密钥\n\n"
                f"[Task summary]\n在途句柄 {live_tid}（等 coder 回包）。",
                FinishReason.STOP,
            )
        ]
    )

    async def _alive(tids: Sequence[str]) -> set[str]:
        return {t for t in tids if t == live_tid}

    loop_cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
    caller = ModelCaller(provider, loop_cfg, has_steer=_never_steer, preview=None)
    outcome = await run_compaction_v2(
        caller,
        surface,
        loop_cfg,
        prior_ledger="- 不要泄露密钥",
        session_id="sess_prompt_alive",
        alive_task_ids=_alive,
    )
    assert outcome.ok is True, (outcome.error, outcome.gate.issues)
    assert outcome.index.handles.task_ids == (live_tid,)
    assert outcome.index.numbered_prior_ledger == "- [C001] 不要泄露密钥"
    injected = outcome.request.messages[-1].content
    assert dead_tid not in injected
    assert live_tid in injected
    gate = validate_compaction_output(
        outcome.raw_output, finish_reason="stop", index=outcome.index
    )
    assert gate.ok is True
    assert gate.missing_handles == ()
