from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from nextloop import HarnessError

from nika.contracts import ORCHESTRATION_TOOLS
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.skills.packs import _build_loop_config, load_specialist_packs

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_improved_profile_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NIKA_COMPACTION_PROFILE", raising=False)
    cfg = _build_loop_config({}, "sys", "compact")
    assert cfg.compaction_soft_ratio == 0.60
    assert cfg.compaction_soft_min_tokens == 96_000
    assert cfg.compaction_keep_recent_turns == 2
    assert cfg.compaction_keep_recent_steps == 8
    assert cfg.compaction_ledger_enabled is True
    assert cfg.compaction_graceful_fallback is True
    assert cfg.compaction_max_retained_bytes == 131_072
    assert cfg.tool_result_fold_bytes == 4000
    assert cfg.tool_result_fold_keep_turns == 2
    assert cfg.tool_result_fold_interval_turns == 6
    assert cfg.tool_result_fold_keep_steps == 24
    assert cfg.tool_result_fold_min_savings_bytes == 24_576


def test_legacy_profile_restores_legacy_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "legacy")
    cfg = _build_loop_config({}, "sys", "compact")
    assert cfg.compaction_soft_ratio == 0.0
    assert cfg.compaction_soft_min_tokens == 0
    assert cfg.compaction_keep_recent_turns == 0
    assert cfg.compaction_keep_recent_steps == 8
    assert cfg.compaction_ledger_enabled is False
    assert cfg.compaction_graceful_fallback is False
    assert cfg.compaction_max_retained_bytes == 0
    assert cfg.tool_result_fold_bytes == 0
    assert cfg.tool_result_fold_keep_turns == 2
    assert cfg.tool_result_fold_interval_turns == 4
    assert cfg.tool_result_fold_keep_steps == 16
    assert cfg.tool_result_fold_min_savings_bytes == 0


def test_loop_overrides_take_precedence_over_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "legacy")
    cfg = _build_loop_config(
        {
            "loop": {
                "compaction_soft_ratio": 0.6,
                "compaction_keep_recent_turns": 3,
                "compaction_keep_recent_steps": 12,
                "compaction_ledger_enabled": True,
                "compaction_graceful_fallback": True,
                "tool_result_fold_bytes": 8000,
                "tool_result_fold_keep_turns": 3,
                "tool_result_fold_interval_turns": 6,
                "tool_result_fold_keep_steps": 24,
            }
        },
        "sys",
        "compact",
    )
    assert cfg.compaction_soft_ratio == 0.6
    assert cfg.compaction_keep_recent_turns == 3
    assert cfg.compaction_keep_recent_steps == 12
    assert cfg.compaction_ledger_enabled is True
    assert cfg.compaction_graceful_fallback is True
    assert cfg.tool_result_fold_bytes == 8000
    assert cfg.tool_result_fold_keep_turns == 3
    assert cfg.tool_result_fold_interval_turns == 6
    assert cfg.tool_result_fold_keep_steps == 24


@pytest.mark.parametrize(
    "loop",
    [
        {"compaction_soft_ratio": True},
        {"compaction_soft_ratio": "0.55"},
        {"compaction_soft_ratio": -0.1},
        {"compaction_soft_ratio": 1.1},
        {"compaction_soft_min_tokens": -1},
        {"compaction_soft_min_tokens": True},
        {"compaction_max_retained_bytes": -1},
        {"compaction_max_retained_bytes": "131072"},
        {"tool_result_fold_min_savings_bytes": -1},
        {"tool_result_fold_min_savings_bytes": 1.5},
        {"compaction_keep_recent_turns": -1},
        {"compaction_keep_recent_turns": 2.5},
        {"compaction_keep_recent_turns": False},
        {"compaction_keep_recent_steps": 0},
        {"compaction_ledger_enabled": "true"},
        {"compaction_ledger_enabled": 1},
        {"compaction_graceful_fallback": "yes"},
        {"tool_result_fold_bytes": -100},
        {"tool_result_fold_bytes": "4000"},
        {"tool_result_fold_keep_turns": -2},
        {"tool_result_fold_interval_turns": 0},
        {"tool_result_fold_keep_steps": 0},
        {"tool_result_fold_keep_steps": True},
    ],
)
def test_compaction_loop_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, loop: dict[str, Any]
) -> None:
    monkeypatch.delenv("NIKA_COMPACTION_PROFILE", raising=False)
    with pytest.raises(HarnessError):
        _build_loop_config({"loop": loop}, "sys", "compact")


def test_unknown_compaction_profile_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "legcy")
    with pytest.raises(HarnessError, match="NIKA_COMPACTION_PROFILE"):
        _build_loop_config({}, "sys", "compact")


def test_repo_packs_use_improved_defaults_and_ledger_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NIKA_COMPACTION_PROFILE", raising=False)
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[*ALL_DECLARED_TOOLS, *ORCHESTRATION_TOOLS],
    )
    assert packs
    for pack in packs.values():
        cfg = pack.loop_config
        assert cfg.compaction_soft_ratio == 0.60
        assert cfg.compaction_soft_min_tokens == 96_000
        assert cfg.compaction_keep_recent_turns == 2
        assert cfg.compaction_ledger_enabled is True
        assert cfg.compaction_graceful_fallback is True
        assert cfg.compaction_max_retained_bytes == 131_072
        assert cfg.tool_result_fold_bytes == 4000
        assert cfg.tool_result_fold_interval_turns == 6
        assert cfg.tool_result_fold_keep_steps == 24
        assert cfg.tool_result_fold_min_savings_bytes == 24_576
        assert "[Constraint ledger]" in cfg.compaction_prompt
        assert "[Task summary]" in cfg.compaction_prompt
        assert "持久约束台账" in cfg.compaction_prompt
        assert "read_tool_result" in cfg.compaction_prompt


@pytest.mark.asyncio
async def test_loaded_pack_config_runs_partial_compaction_in_nextloop() -> None:
    from dataclasses import replace

    from nextloop import (
        AgentLoop,
        CandidateRequest,
        EventStore,
        FinalMessage,
        FinishReason,
        InMemoryEventStore,
        ModelResponse,
        SurfaceOp,
        ToolCall,
        ToolExecutionMode,
        ToolRegistry,
        ToolSpec,
        TurnContext,
        TurnStatus,
    )

    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[*ALL_DECLARED_TOOLS, *ORCHESTRATION_TOOLS],
    )
    cfg = replace(
        packs["main"].loop_config,
        context_window=30_000,
        output_reserve=500,
        tool_result_fold_bytes=100_000,
    )

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            last = request.messages[-1].content
            if "Output exactly two sections in order:" in last:
                return ModelResponse(
                    content=(
                        "[Constraint ledger]\n- 不要 push 远端\n"
                        "[Task summary]\n早期轮次已压缩"
                    )
                )
            if len(request.messages) < 6:
                return ModelResponse(
                    tool_calls=(ToolCall.create("read_big", "c1", path="a"),),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(content="完成")

    class _Delivery:
        async def deliver(self, message: FinalMessage) -> None:
            del message

    spec = ToolSpec(
        "read_big",
        "read big",
        {"type": "object", "properties": {"path": {"type": "string"}}},
        mode=ToolExecutionMode.PARALLEL,
    )
    tools = ToolRegistry()
    tools.register(spec, lambda arguments, ctx: "正文" * 4000)
    store: EventStore = InMemoryEventStore()
    loop = AgentLoop()
    for turn in range(1, 6):
        outcome = await loop.run(
            TurnContext(
                session_id="s",
                input_id=f"in-{turn}",
                initial_input=f"第 {turn} 轮问题 " + "长" * 2000,
                config=cfg,
                store=store,
                provider=_Provider(),
                tools=tools,
                delivery=_Delivery(),
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED
    surface = await store.load_surface("s")
    assert surface[0].surface_op == SurfaceOp.EPOCH
    assert "retained_from_seq" in surface[0].payload
    assert "不要 push 远端" in surface[0].payload["ledger"]


def test_legacy_and_improved_profiles_use_distinct_compaction_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = [*ALL_DECLARED_TOOLS, *ORCHESTRATION_TOOLS]
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "improved")
    improved = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=tools
    )["main"].loop_config.compaction_prompt
    monkeypatch.setenv("NIKA_COMPACTION_PROFILE", "legacy")
    legacy = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=tools
    )["main"].loop_config.compaction_prompt
    assert improved != legacy
    assert "[Constraint ledger]" in improved
    assert "[Constraint ledger]" not in legacy
    assert "[Task summary]" not in legacy
    assert "供下一轮模型直接接续的「任务状态快照」" in legacy


def test_pyproject_pins_nextloop_compatible_minor_range() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"nextloop>=1.3.2,<1.4"' in pyproject


def test_unknown_loop_key_fails_closed_on_typo() -> None:
    with pytest.raises(HarnessError, match="Unknown \\[loop\\] config keys"):
        _build_loop_config(
            {"loop": {"compaction_soft_rato": 0.5}}, "sys", "compact"
        )


def test_compaction_prompt_omits_ledger_heading_when_ledger_disabled() -> None:
    shared = (
        REPO_ROOT / "specialists" / "_shared" / "COMPACTION.md"
    ).read_text(encoding="utf-8")
    on = _build_loop_config({}, "sys", shared)
    assert "[Constraint ledger]" in on.compaction_prompt
    assert "[Task summary]" in on.compaction_prompt
    off = _build_loop_config(
        {"loop": {"compaction_ledger_enabled": False}}, "sys", shared
    )
    assert off.compaction_ledger_enabled is False
    assert "[Constraint ledger]" not in off.compaction_prompt
    assert "[Task summary]" in off.compaction_prompt
    assert "持久约束台账" not in off.compaction_prompt


def test_compaction_request_disables_thinking_on_wire() -> None:
    from nextloop import CandidateRequest
    from nextloop.adapters._parameters import build_wire_parameters
    from nextloop.events.project import Projection, make_compaction_request

    cfg = _build_loop_config({}, "sys", "compact")
    projection = Projection(
        request=CandidateRequest(
            session_id="s_compact",
            turn=3,
            step=1,
            messages=(),
            tools=(),
        ),
        compaction_reason="soft_threshold",
        working_context=None,
    )
    req = make_compaction_request(projection, cfg)
    assert req.parameters.get("thinking") == {"type": "disabled"}
    assert req.parameters.get("reasoning_effort") == "low"

    wire = build_wire_parameters(
        {
            "max_tokens": 4096,
            "thinking": {"type": "enabled", "budget_tokens": 16_000},
            "reasoning_effort": "high",
        },
        req.parameters,
    )
    assert wire["thinking"] == {"type": "disabled"}
    assert wire["reasoning_effort"] == "low"
    assert wire["max_tokens"] == 4096


def _sse_response(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in events
    ).encode()


def _protocol_ok_sse(protocol: str) -> bytes:
    if protocol == "anthropic":
        return _sse_response([
            (
                "message_start",
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 10}},
                },
            ),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "[Task summary]\nok"},
                },
            ),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 5},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ])
    if protocol == "openai-responses":
        return _sse_response([
            ("response.output_text.delta", {"delta": "[Task summary]\nok"}),
            (
                "response.completed",
                {
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "[Task summary]\nok",
                                    }
                                ],
                            }
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                },
            ),
        ])
    chunk = json.dumps({
        "choices": [
            {"delta": {"content": "[Task summary]\nok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    })
    return f"data: {chunk}\n\ndata: [DONE]\n\n".encode()


def _compaction_request() -> Any:
    from nextloop import CandidateRequest, Message
    from nextloop.events.project import Projection, make_compaction_request

    cfg = _build_loop_config({}, "sys", "compact")
    projection = Projection(
        request=CandidateRequest(
            session_id="s_wire",
            turn=1,
            step=1,
            messages=(
                Message(role="system", content="sys"),
                Message(role="user", content="hello"),
            ),
            tools=(),
        ),
        compaction_reason="soft_threshold",
        working_context=None,
    )
    return make_compaction_request(projection, cfg)


@pytest.mark.parametrize("protocol", ["openai", "openai-responses", "anthropic"])
async def test_compaction_parameters_adapt_to_each_protocol_wire(
    protocol: str,
) -> None:
    import json

    import httpx

    from nika.config import ModelEntry, ProviderEntry
    from nika.models.models import (
        RoutingModelProvider,
        _default_provider_factory,
    )

    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_protocol_ok_sse(protocol),
        )

    entry = ProviderEntry(
        name="p",
        protocol=protocol,
        base_url="https://api.example.com/v1",
        api_key_env="K",
    )
    model = ModelEntry(
        alias="m", provider="p", model_id="test-model", context_window=32_000
    )
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"p": entry},
            model_alias="m",
        )
        try:
            res = await router.complete(
                _compaction_request(), attempt=1, cancel=asyncio.Event()
            )
            assert "ok" in res.content
        finally:
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)

    assert len(bodies) == 1
    body = bodies[0]
    if protocol == "openai-responses":
        assert "thinking" not in body
        assert "reasoning_effort" not in body
        assert body["reasoning"] == {"effort": "low"}
    elif protocol == "anthropic":
        assert body["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in body
        assert "reasoning" not in body
    else:
        assert body["thinking"] == {"type": "disabled"}
        assert body["reasoning_effort"] == "low"
        assert "reasoning" not in body


async def test_openai_400_on_thinking_param_retries_without_reasoning_params() -> None:
    import json

    import httpx

    from nika.config import ModelEntry, ProviderEntry
    from nika.models.models import (
        RoutingModelProvider,
        _default_provider_factory,
    )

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
            content=_protocol_ok_sse("openai"),
        )

    entry = ProviderEntry(
        name="p",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_env="K",
    )
    model = ModelEntry(
        alias="m", provider="p", model_id="non-thinking", context_window=32_000
    )
    backend = _default_provider_factory(entry, model, "k")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"p": entry},
            model_alias="m",
        )
        try:
            from nika.core.request_scope import compaction_request_scope

            with compaction_request_scope():
                res = await router.complete(
                    _compaction_request(), attempt=1, cancel=asyncio.Event()
                )
            assert "ok" in res.content
        finally:
            await router.close()
            await client.aclose()
            await asyncio.sleep(0)

    # Staged peel (inside compaction_request_scope): first strip only
    # `thinking` (keeping reasoning_effort), then strip `reasoning_effort` too.
    assert len(bodies) == 3
    assert bodies[0]["thinking"] == {"type": "disabled"}
    assert "thinking" not in bodies[1]
    assert bodies[1]["reasoning_effort"] == "low"
    assert all(
        key not in bodies[2]
        for key in ("thinking", "reasoning_effort", "reasoning")
    )
