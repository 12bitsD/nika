"""Tests for Compaction v2 workflow, gate G, fallback, telemetry, and budget fixes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    FinishReason,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    NewEvent,
    SurfaceOp,
    ToolCall,
)
from nextloop.events.codec import message_to_data
from nextloop.events.project import compaction_events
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
    COMPACTION_V2_PROFILE,
    COMPACTION_V2_RETRY_MAX_TOKENS,
    COMPACTION_V2_SYSTEM_PROMPT,
    build_compaction_index,
    build_fallback_compaction_event,
    build_unfolded_compaction_request,
    extract_active_handles,
    number_ledger,
    parse_compaction_output_v2,
    resolve_compaction_profile,
    run_compaction_v2,
    validate_compaction_output,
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
        'min_nextloop = "1.3.2"\n'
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
        assert payload["summary"] == "当前在 /tmp/wt 工作，目标是验证遥测。"
        assert payload.get("ledger", "") == ""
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
    # Rough estimate (bytes//3 = ~160k) exceeds this 120k window.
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
        req = CandidateRequest(
            session_id="s",
            turn=1,
            step=1,
            messages=(Message(role="user", content="x" * 480_000),),
            tools=(),
            parameters={"max_tokens": 16_384},
        )
        try:
            with compaction_request_scope():
                await router.complete(req, attempt=1, cancel=asyncio.Event())
        finally:
            await router.close_overlays()
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)
    assert bodies[0]["max_tokens"] == 16_384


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
