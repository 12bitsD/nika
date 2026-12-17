"""Opt-in OpenAI Responses API wiring, budget, overlay, SSE, and vision tests."""

from __future__ import annotations

import asyncio
import base64
import gc
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    AnthropicProvider,
    CandidateRequest,
    FinishReason,
    Message,
    OpenAIProvider,
    OpenAIResponsesProvider,
    ProviderError,
    ToolCall,
    ToolSpec,
)

from nika.config import (
    ModelEntry,
    ProviderEntry,
    canonical_protocol,
    load_nika_config,
)
from nika.models.models import (
    RoutingModelProvider,
    VisionModelProvider,
    _build_backend,
    _default_provider_factory,
    _parse_vision_response,
    overlay_backend_params,
)


def _responses_sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    frames = [
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in events
    ]
    return "".join(frames).encode()


def _completed_events(
    text: str = "resp ok",
    *,
    output: list[dict[str, Any]] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("response.output_text.delta", {"delta": text}),
        (
            "response.completed",
            {
                "response": {
                    "status": "completed",
                    "output": output
                    or [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ],
                    "usage": {
                        "input_tokens": 120,
                        "output_tokens": 24,
                        "input_tokens_details": {"cached_tokens": 64},
                    },
                }
            },
        ),
    ]


def _chat_sse(text: str = "chat ok") -> bytes:
    chunk = {
        "choices": [{"delta": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return (f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n").encode()


def _text_request(content: str = "hello") -> CandidateRequest:
    return CandidateRequest(
        session_id="s_resp",
        turn=1,
        step=1,
        messages=(Message(role="user", content=content),),
        tools=(),
    )


def _image_request(img: Path) -> CandidateRequest:
    prompt = (
        "Describe this screenshot\n\n[Attachments]\n"
        f"- image:att_1 (shot.png, image/png, path={img})"
    )
    return CandidateRequest(
        session_id="s_img",
        turn=1,
        step=1,
        messages=(
            Message(role="system", content="Be concise."),
            Message(role="user", content="First check the file."),
            Message(
                role="assistant",
                content="Checking.",
                tool_calls=(
                    ToolCall("call_prev", "read_file", '{"path":"a.txt"}'),
                    ToolCall("call_prev2", "stat_file", '{"path":"a.txt"}'),
                ),
            ),
            Message(
                role="tool",
                content="contents",
                tool_call_id="call_prev",
            ),
            Message(
                role="tool",
                content="10 bytes",
                tool_call_id="call_prev2",
            ),
            Message(role="user", content=prompt),
        ),
        tools=(
            ToolSpec(
                "lookup",
                "Look up a record",
                {
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
            ),
        ),
    )


def _entry(
    protocol: str = "openai-responses",
    *,
    name: str = "resp",
    base_url: str = "https://gw.example.com/v1",
    parameters: dict[str, Any] | None = None,
) -> ProviderEntry:
    return ProviderEntry(
        name=name,
        protocol=protocol,
        base_url=base_url,
        api_key_env="TEST_KEY",
        parameters=parameters or {},
    )


def _assert_responses_budget_body(
    body: dict[str, Any], expected_cap: int
) -> None:
    assert body["max_output_tokens"] == expected_cap
    for forbidden in (
        "max_tokens",
        "max_completion_tokens",
        "stream_options",
        "messages",
    ):
        assert forbidden not in body
    assert body["model"]
    assert isinstance(body["input"], list)


@pytest.mark.parametrize(
    "raw", ["openai-responses", "responses", " Responses "]
)
def test_protocol_aliases_dispatch_and_config_normalization(
    tmp_path: Path, raw: str
) -> None:
    assert canonical_protocol(raw) == "openai-responses"
    entry = _entry(raw)
    model = ModelEntry(alias="fast", provider="resp", model_id="gpt-resp")
    backend = _default_provider_factory(entry, model, "k")
    assert isinstance(backend, OpenAIResponsesProvider)
    assert not isinstance(backend, OpenAIProvider)
    assert backend.default_parameters == {"max_output_tokens": 65536}

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[providers.resp]
protocol = "{raw}"
base_url = "https://gw.example.com/v1"
api_key_env = "TEST_KEY"

[models.fast]
provider = "resp"
model_id = "gpt-resp"
""",
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    assert cfg.providers["resp"].protocol == "openai-responses"
    router = RoutingModelProvider.from_config(cfg, {"TEST_KEY": "k"})
    assert isinstance(router._backends["fast"], OpenAIResponsesProvider)
    providers = router.catalog_info()["providers"]
    assert providers[0]["protocol"] == "openai-responses"


def test_unknown_protocol_rejected_and_defaults_unchanged() -> None:
    bad = _entry("openai-resp")
    model = ModelEntry(alias="fast", provider="resp", model_id="m")
    with pytest.raises(ValueError, match="unsupported provider protocol"):
        _default_provider_factory(bad, model, "k")
    with pytest.raises(ValueError, match="unsupported provider protocol"):
        _parse_vision_response("openai-resp", {"output": []})
    with pytest.raises(ProviderError, match="missing output"):
        _parse_vision_response(
            "responses", {"choices": [{"message": {"content": "wrong"}}]}
        )

    oai = _default_provider_factory(_entry("openai"), model, "k")
    ant = _default_provider_factory(
        _entry("anthropic", parameters={"max_completion_tokens": 8192}),
        model,
        "k",
    )
    assert isinstance(oai, OpenAIProvider)
    assert isinstance(ant, AnthropicProvider)
    assert oai.default_parameters == {"max_tokens": 65536}
    assert ant.default_parameters == {"max_tokens": 65536}


async def test_budget_scaling_mutual_exclusion_and_reserved_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events()),
        )

    entry = _entry(
        "responses",
        parameters={
            "input": "evil",
            "messages": [{"role": "user", "content": "evil"}],
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.2,
        },
    )
    m32 = ModelEntry(
        alias="m32", provider="resp", model_id="m32", context_window=32_000
    )
    m1m = ModelEntry(
        alias="m1m", provider="resp", model_id="m1m", context_window=1_000_000
    )
    b32 = _default_provider_factory(entry, m32, "k")
    b1m = _default_provider_factory(entry, m1m, "k")
    assert isinstance(b32, OpenAIResponsesProvider)
    assert isinstance(b1m, OpenAIResponsesProvider)
    with caplog.at_level(logging.WARNING):
        b_warn = _default_provider_factory(entry, m1m, "k")
    assert isinstance(b_warn, OpenAIResponsesProvider)
    assert "input" in caplog.text
    assert "input" not in b_warn.default_parameters

    explicit_out = _default_provider_factory(
        _entry(parameters={"max_output_tokens": 8192}), m1m, "k"
    )
    explicit_legacy = _default_provider_factory(
        _entry(parameters={"max_tokens": 6000}), m1m, "k"
    )
    explicit_completion = _default_provider_factory(
        _entry(parameters={"max_completion_tokens": 5000}), m1m, "k"
    )
    assert isinstance(explicit_out, OpenAIResponsesProvider)
    assert isinstance(explicit_legacy, OpenAIResponsesProvider)
    assert isinstance(explicit_completion, OpenAIResponsesProvider)
    assert explicit_out.default_parameters == {"max_output_tokens": 8192}
    assert explicit_legacy.default_parameters == {"max_output_tokens": 6000}
    assert explicit_completion.default_parameters == {"max_output_tokens": 5000}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        for backend in (
            b32,
            b1m,
            explicit_out,
            explicit_legacy,
            explicit_completion,
        ):
            assert isinstance(backend, OpenAIResponsesProvider)
            backend._clients._external = client
        router = RoutingModelProvider(
            models={
                "m32": m32,
                "m1m": m1m,
                "out": m1m,
                "leg": m1m,
                "cmp": m1m,
            },
            backends={
                "m32": b32,
                "m1m": b1m,
                "out": explicit_out,
                "leg": explicit_legacy,
                "cmp": explicit_completion,
            },
            providers={"resp": entry},
            model_alias="m32",
        )
        try:
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            r1m = router.for_specialist("coder", "m1m")
            await r1m.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            long_req = _text_request("x" * (980_000 * 3))
            await r1m.complete(long_req, attempt=1, cancel=asyncio.Event())
            for alias in ("out", "leg", "cmp"):
                await router.for_specialist("coder", alias).complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            # Overlay passing reserved input is stripped before hitting wire.
            poisoned = r1m.with_parameters({"input": "evil"})
            await poisoned.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        finally:
            await router.close()

    assert len(bodies) == 7
    _assert_responses_budget_body(bodies[0], 8000)
    _assert_responses_budget_body(bodies[1], 65536)
    assert bodies[0]["temperature"] == 0.2
    assert bodies[1]["input"][-1]["content"][0]["text"] == "hello"
    est_in = max(2048, len(long_req.canonical_bytes()) // 3)
    remaining = max(2048, ((1_000_000 - est_in - 512) // 2048) * 2048)
    _assert_responses_budget_body(bodies[2], remaining)
    assert remaining < 65536
    _assert_responses_budget_body(bodies[3], 8192)
    _assert_responses_budget_body(bodies[4], 6000)
    _assert_responses_budget_body(bodies[5], 5000)
    _assert_responses_budget_body(bodies[6], 65536)
    gc.collect()
    await asyncio.sleep(0)


async def test_400_learning_cache_isolated_between_chat_and_responses() -> None:
    bodies: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path
        bodies.append((path, body))
        if path == "/v1/chat/completions":
            if "max_tokens" in body:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": (
                                "Unsupported parameter: 'max_tokens' is not "
                                "supported with this model. Use "
                                "'max_completion_tokens' instead."
                            )
                        }
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_chat_sse(),
            )
        assert path == "/v1/responses"
        if body["max_output_tokens"] > 16384:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            f"max_output_tokens: {body['max_output_tokens']} > "
                            "16384, which is the maximum allowed output tokens"
                        )
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events()),
        )

    chat_entry = _entry("openai", name="chat")
    resp_entry = _entry("openai-responses", name="resp")
    chat_model = ModelEntry(
        alias="chat",
        provider="chat",
        model_id="shared-model",
        context_window=200_000,
    )
    resp_model = ModelEntry(
        alias="resp",
        provider="resp",
        model_id="shared-model",
        context_window=200_000,
    )
    chat_backend = _default_provider_factory(chat_entry, chat_model, "k")
    resp_backend = _default_provider_factory(resp_entry, resp_model, "k")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        chat_backend._clients._external = client  # type: ignore[attr-defined]
        resp_backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"chat": chat_model, "resp": resp_model},
            backends={"chat": chat_backend, "resp": resp_backend},
            providers={"chat": chat_entry, "resp": resp_entry},
            model_alias="chat",
        )
        resp_router = router.for_specialist("coder", "resp")
        try:
            # Chat learns max_completion_tokens rename on the shared URL+model.
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            chat_key = ("openai", chat_entry.base_url, "shared-model")
            resp_key = ("openai-responses", resp_entry.base_url, "shared-model")
            assert chat_key != resp_key
            assert router._graph.learned_output_limits[chat_key] == (
                "max_completion_tokens",
                50_000,
            )
            assert resp_key not in router._graph.learned_output_limits

            # Responses still starts with its own max_output_tokens=50000,
            # clamps on explicit 400 to 16384, and caches under its own key.
            r1 = await resp_router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            r2 = await resp_router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert r1.content == "resp ok" and r2.content == "resp ok"
            assert router._graph.learned_output_limits[resp_key] == (
                "max_output_tokens",
                16384,
            )
            # Chat cache remains untouched after Responses learns its cap.
            assert router._graph.learned_output_limits[chat_key] == (
                "max_completion_tokens",
                50_000,
            )
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        finally:
            await router.close()
            await resp_router.close_overlays()

    chat_caps = [
        b.get("max_tokens", b.get("max_completion_tokens"))
        for p, b in bodies
        if p == "/v1/chat/completions"
    ]
    resp_caps = [
        b["max_output_tokens"] for p, b in bodies if p == "/v1/responses"
    ]
    assert chat_caps == [50_000, 50_000, 50_000, 50_000]
    assert resp_caps == [50_000, 16384, 16384]
    for p, b in bodies:
        if p == "/v1/responses":
            assert "max_tokens" not in b
            assert "max_completion_tokens" not in b
    gc.collect()
    await asyncio.sleep(0)


async def test_unsupported_max_output_tokens_400_never_renamed() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if body["max_output_tokens"] > 2048:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "Unsupported parameter: max_output_tokens is too "
                            "large for this gateway"
                        )
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events()),
        )

    entry = _entry()
    model = ModelEntry(
        alias="m", provider="resp", model_id="m", context_window=32_000
    )
    backend = _default_provider_factory(entry, model, "k")
    assert isinstance(backend, OpenAIResponsesProvider)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._clients._external = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"resp": entry},
            model_alias="m",
        )
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            key = ("openai-responses", entry.base_url, "m")
            assert router._graph.learned_output_limits[key] == (
                "max_output_tokens",
                2048,
            )
        finally:
            await router.close()
    assert [b["max_output_tokens"] for b in calls] == [8000, 4000]
    for body in calls:
        assert "max_completion_tokens" not in body
        assert "max_tokens" not in body


async def test_overlay_clones_share_httpx_pool_and_reasoning_effort() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events()),
        )

    entry = _entry(
        parameters={
            "reasoning": {"effort": "medium", "summary": "auto"},
            "max_tokens": 12000,
        }
    )
    model = ModelEntry(
        alias="m", provider="resp", model_id="m", context_window=128_000
    )
    backend = _default_provider_factory(entry, model, "k")
    assert isinstance(backend, OpenAIResponsesProvider)
    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend._clients._owned = shared

    direct = overlay_backend_params(
        backend, {"max_output_tokens": 4096, "reasoning_effort": "low"}
    )
    assert isinstance(direct, OpenAIResponsesProvider)
    assert direct is not backend
    assert direct.default_parameters["max_output_tokens"] == 4096
    assert direct.default_parameters["reasoning"] == {
        "effort": "low",
        "summary": "auto",
    }
    assert "reasoning_effort" not in direct.default_parameters
    assert await direct._clients.client() is shared

    router = RoutingModelProvider(
        models={"m": model},
        backends={"m": backend},
        providers={"resp": entry},
        model_alias="m",
    )
    wish = router.with_parameters({"reasoning_effort": "low"})
    explicit = router.with_parameters(
        {"reasoning_effort": "low", "reasoning": {"effort": "high"}}
    )
    legacy_budget = router.with_parameters({"max_tokens": 4096})
    try:
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        await wish.complete(_text_request(), attempt=1, cancel=asyncio.Event())
        await explicit.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        await legacy_budget.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        for view in (wish, explicit, legacy_budget):
            for overlay in view._param_overlays.values():
                assert isinstance(overlay, OpenAIResponsesProvider)
                assert await overlay._clients.client() is shared
            await view.close_overlays()
        assert not shared.is_closed
        # Base pool still works after closing overlays.
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert not shared.is_closed
    finally:
        await direct.close()
        await router.close()
    assert shared.is_closed

    assert bodies[0]["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert bodies[0]["max_output_tokens"] == 12000
    assert bodies[1]["reasoning"] == {"effort": "low", "summary": "auto"}
    assert "reasoning_effort" not in bodies[1]
    assert bodies[2]["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "reasoning_effort" not in bodies[2]
    _assert_responses_budget_body(bodies[3], 4096)
    assert bodies[4]["max_output_tokens"] == 12000


async def test_real_sse_preview_tool_pairing_and_proxy_frames() -> None:
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "response.reasoning_summary_text.delta",
            {"delta": "thinking about "},
        ),
        ("response.reasoning_summary_text.delta", {"delta": "weather"}),
        (
            "response.output_item.added",
            {
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_weather",
                    "name": "get_weather",
                },
            },
        ),
        (
            "response.function_call_arguments.delta",
            {
                "output_index": 0,
                "item_id": "fc_1",
                "delta": '{"city":',
            },
        ),
        (
            "response.function_call_arguments.delta",
            {
                "output_index": 0,
                "item_id": "fc_1",
                "delta": '"Paris"}',
            },
        ),
        (
            "response.function_call_arguments.done",
            {
                "output_index": 0,
                "item_id": "fc_1",
                "arguments": '{"city":"Paris"}',
            },
        ),
        ("response.output_text.delta", {"delta": "Checking "}),
        ("response.output_text.delta", {"delta": "Paris."}),
        (
            "response.completed",
            {
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_weather",
                            "name": "get_weather",
                            "arguments": '{"city":"Paris"}',
                        }
                    ],
                    "usage": {
                        "input_tokens": 200,
                        "output_tokens": 40,
                        "input_tokens_details": {"cached_tokens": 128},
                    },
                }
            },
        ),
    ]

    async def run_stream(
        raw: bytes,
    ) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
        seen_bodies: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=raw,
            )

        entry = _entry()
        model = ModelEntry(alias="m", provider="resp", model_id="m")
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIResponsesProvider)
        previews: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            backend._clients._external = client
            router = RoutingModelProvider(
                models={"m": model},
                backends={"m": backend},
                providers={"resp": entry},
                model_alias="m",
            )
            try:
                res = await router.complete_with_preview(
                    _text_request(),
                    attempt=1,
                    cancel=asyncio.Event(),
                    emit=lambda ev: previews.append(dict(ev)),
                )
            finally:
                await router.close()
        return res, previews, seen_bodies

    res, previews, bodies = await run_stream(_responses_sse(events))
    assert res.content == "Checking Paris."
    assert res.finish_reason == FinishReason.TOOL_CALLS
    assert res.tool_calls == (
        ToolCall("call_weather", "get_weather", '{"city":"Paris"}'),
    )
    assert res.usage is not None
    assert res.usage.input_tokens == 200
    assert res.usage.output_tokens == 40
    assert res.usage.cached_input_tokens == 128
    assert res.provider_data["reasoning_summary"] == "thinking about weather"
    channels = [p["channel"] for p in previews]
    assert channels == [
        "reasoning",
        "reasoning",
        "tool_call",
        "tool_call",
        "tool_call",
        "content",
        "content",
    ]
    assert previews[2]["name_delta"] == "get_weather"
    assert previews[2]["call_id"] == "call_weather"
    assert previews[3]["arguments_delta"] == '{"city":'
    assert previews[4]["arguments_delta"] == '"Paris"}'
    assert bodies[0]["stream"] is True

    # Proxy omits output_item.added; done + completed must not duplicate.
    proxy_events: list[tuple[str, dict[str, Any]]] = [
        (
            "response.function_call_arguments.delta",
            {
                "output_index": 1,
                "item_id": "fc_proxy",
                "call_id": "call_proxy",
                "name": "lookup",
                "delta": '{"k":"v"}',
            },
        ),
        (
            "response.function_call_arguments.done",
            {
                "output_index": 1,
                "item_id": "fc_proxy",
                "call_id": "call_proxy",
                "arguments": '{"k":"v"}',
            },
        ),
        (
            "response.completed",
            {
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_proxy",
                            "call_id": "call_proxy",
                            "name": "lookup",
                            "arguments": '{"k":"v"}',
                        }
                    ],
                }
            },
        ),
    ]
    proxy_res, _, _ = await run_stream(_responses_sse(proxy_events))
    assert proxy_res.tool_calls == (
        ToolCall("call_proxy", "lookup", '{"k":"v"}'),
    )

    # Incomplete stream maps max_output_tokens / content_filter accurately.
    for reason, expected in (
        ("max_output_tokens", FinishReason.LENGTH),
        ("content_filter", FinishReason.CONTENT_FILTER),
    ):
        inc: list[tuple[str, dict[str, Any]]] = [
            ("response.output_text.delta", {"delta": "partial"}),
            (
                "response.incomplete",
                {
                    "response": {
                        "status": "incomplete",
                        "incomplete_details": {"reason": reason},
                        "output": [],
                    }
                },
            ),
        ]
        inc_res, _, _ = await run_stream(_responses_sse(inc))
        assert inc_res.content == "partial"
        assert inc_res.finish_reason == expected

    with pytest.raises(ProviderError, match="before a terminal event"):
        await run_stream(
            b'event: response.output_text.delta\ndata: {"delta":"x"}\n\n'
        )
    gc.collect()
    await asyncio.sleep(0)


async def test_vision_responses_multimodal_payload_and_parsing(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    raw_png = b"\x89PNG\r\n\x1a\nfakepng"
    img.write_bytes(raw_png)
    expected_b64 = base64.b64encode(raw_png).decode("ascii")
    bodies: list[dict[str, Any]] = []
    urls: list[str] = []
    mode = "text"

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        body = json.loads(request.content)
        bodies.append(body)
        events: list[tuple[str, dict[str, Any]]] = []
        if mode == "text":
            payload: dict[str, Any] = {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "A red button."}
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 310,
                    "output_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 256},
                },
            }
            events.append(
                ("response.output_text.delta", {"delta": "A red button."})
            )
        elif mode == "tool":
            payload = {
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "id": "fc_9",
                        "call_id": "call_9",
                        "name": "lookup",
                        "arguments": '{"key":"red-button"}',
                    }
                ],
            }
            events.append(
                (
                    "response.function_call_arguments.delta",
                    {
                        "output_index": 0,
                        "call_id": "call_9",
                        "delta": '{"key":"red-button"}',
                    },
                )
            )
        elif mode == "refusal":
            payload = {
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "refusal", "refusal": "Cannot."}],
                    }
                ],
            }
            events.append(
                ("response.refusal.delta", {"delta": "Cannot."})
            )
        else:
            if body["max_output_tokens"] > 4096:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "max_output_tokens must be at most 4096"
                        }
                    },
                )
            payload = {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "clamped"}],
                    }
                ],
            }
            events.append(
                ("response.output_text.delta", {"delta": "clamped"})
            )
        terminal = (
            "response.incomplete"
            if payload["status"] == "incomplete"
            else "response.completed"
        )
        events.append((terminal, {"response": payload}))
        return httpx.Response(
            200,
            content=_responses_sse(events),
            headers={"Content-Type": "text/event-stream"},
        )

    entry = _entry(
        "responses",
        parameters={
            "stream_options": {"include_usage": True},
            "max_tokens": 8192,
        },
    )
    model = ModelEntry(
        alias="vis",
        provider="resp",
        model_id="gpt-vis",
        vision=True,
        context_window=128_000,
    )
    backend = _build_backend(entry, model, "k", _default_provider_factory)
    assert isinstance(backend, VisionModelProvider)
    assert isinstance(backend._inner, OpenAIResponsesProvider)
    assert backend.default_parameters == {"max_output_tokens": 8192}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._http = client
        backend._inner._clients._external = client
        router = RoutingModelProvider(
            models={"vis": model},
            backends={"vis": backend},
            providers={"resp": entry},
            model_alias="vis",
        )
        try:
            r_text = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert r_text.content == "A red button."
            assert r_text.finish_reason == FinishReason.STOP
            assert r_text.usage is not None
            assert r_text.usage.cached_input_tokens == 256
            assert r_text.usage.input_tokens == 310

            mode = "tool"
            r_tool = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert r_tool.finish_reason == FinishReason.TOOL_CALLS
            assert r_tool.tool_calls == (
                ToolCall("call_9", "lookup", '{"key":"red-button"}'),
            )

            mode = "refusal"
            r_ref = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert r_ref.refusal == "Cannot."
            assert r_ref.finish_reason == FinishReason.CONTENT_FILTER

            # 400 clamp on vision /responses shares protocol-isolated cache.
            mode = "clamp"
            r_clamp = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert r_clamp.content == "clamped"
            key = ("openai-responses", entry.base_url, "gpt-vis")
            assert router._graph.learned_output_limits[key] == (
                "max_output_tokens",
                4096,
            )
        finally:
            await router.close()

    assert all(u == "https://gw.example.com/v1/responses" for u in urls)
    first = bodies[0]
    assert first["stream"] is True
    assert first["max_output_tokens"] == 8192
    for forbidden in ("messages", "max_tokens", "stream_options"):
        assert forbidden not in first
    assert first["tools"] == [
        {
            "type": "function",
            "name": "lookup",
            "description": "Look up a record",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        }
    ]
    items = first["input"]
    assert items[0]["role"] == "system"
    assert items[2]["role"] == "assistant"
    assert items[3]["type"] == "function_call"
    assert items[3]["call_id"] == "call_prev"
    assert items[4]["type"] == "function_call"
    assert items[4]["call_id"] == "call_prev2"
    assert items[5] == {
        "type": "function_call_output",
        "call_id": "call_prev",
        "output": "contents",
    }
    assert items[6] == {
        "type": "function_call_output",
        "call_id": "call_prev2",
        "output": "10 bytes",
    }
    target = items[7]
    assert target["role"] == "user"
    assert target["content"][0]["type"] == "input_text"
    assert target["content"][1] == {
        "type": "input_image",
        "image_url": f"data:image/png;base64,{expected_b64}",
    }
    assert [b["max_output_tokens"] for b in bodies[3:]] == [8192, 4096]
    gc.collect()
    await asyncio.sleep(0)


async def test_vision_responses_text_only_delegates_to_streaming_inner() -> (
    None
):
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events("delegated ok")),
        )

    entry = _entry("responses")
    model = ModelEntry(
        alias="vis",
        provider="resp",
        model_id="gpt-vis",
        vision=True,
        max_output_tokens=12_288,
    )
    backend = _build_backend(entry, model, "k", _default_provider_factory)
    assert isinstance(backend, VisionModelProvider)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._inner._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"vis": model},
            backends={"vis": backend},
            providers={"resp": entry},
            model_alias="vis",
        )
        tuned = router.with_parameters(
            {"reasoning_effort": "low", "reasoning": {"summary": "concise"}}
        )
        try:
            previews: list[dict[str, Any]] = []
            res = await tuned.complete_with_preview(
                _text_request(),
                attempt=1,
                cancel=asyncio.Event(),
                emit=lambda ev: previews.append(dict(ev)),
            )
            assert res.content == "delegated ok"
            assert previews == [{"channel": "content", "delta": "delegated ok"}]
        finally:
            await tuned.close_overlays()
            await router.close()
    assert bodies[0]["stream"] is True
    assert bodies[0]["max_output_tokens"] == 12_288
    assert bodies[0]["reasoning"] == {"effort": "low", "summary": "concise"}
    assert "reasoning_effort" not in bodies[0]
    gc.collect()
    await asyncio.sleep(0)


def test_vision_responses_failed_status_and_incomplete_call() -> None:
    with pytest.raises(ProviderError, match="vision failed"):
        _parse_vision_response(
            "openai-responses",
            {
                "status": "failed",
                "error": {"code": "server_error", "message": "boom"},
                "output": [],
            },
        )
    res = _parse_vision_response(
        "openai-responses",
        {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "partial"}],
                },
                {
                    "type": "function_call",
                    "status": "incomplete",
                    "call_id": "c_trunc",
                    "name": "bash",
                    "arguments": '{"command":',
                },
            ],
        },
    )
    assert res.content == "partial"
    assert res.tool_calls == ()
    assert res.finish_reason == FinishReason.LENGTH


async def test_vision_responses_explicit_cap_overrides_learned_and_retries_400(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    img.write_bytes(raw)
    caps: list[int] = []
    image_blocks: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        caps.append(int(body["max_output_tokens"]))
        image_blocks.append(body["input"][-1]["content"][1])
        if body["max_output_tokens"] > 4096:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "max_output_tokens must be at most 4096"
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "vision clamped ok",
                            }
                        ],
                    }
                ],
            },
        )

    entry = _entry("responses", parameters={"max_output_tokens": 16_000})
    model = ModelEntry(
        alias="vis",
        provider="resp",
        model_id="gpt-vis",
        vision=True,
        context_window=128_000,
    )
    backend = _build_backend(entry, model, "k", _default_provider_factory)
    assert isinstance(backend, VisionModelProvider)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        backend._http = client
        backend._inner._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"vis": model},
            backends={"vis": backend},
            providers={"resp": entry},
            model_alias="vis",
        )
        key = ("openai-responses", entry.base_url, "gpt-vis")
        router._graph.learned_output_limits[key] = ("max_output_tokens", 2048)
        try:
            res = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "vision clamped ok"
            assert caps == [16_000, 4096]
            assert router._graph.learned_output_limits[key] == (
                "max_output_tokens",
                4096,
            )
        finally:
            await router.close()
    expected_b64 = base64.b64encode(raw).decode("ascii")
    for block in image_blocks:
        assert block == {
            "type": "input_image",
            "image_url": f"data:image/png;base64,{expected_b64}",
        }


def test_400_explicit_limit_with_capacity_word_is_cached() -> None:
    import nika.models.models as models_module

    adj = models_module._parse_400_output_adjustment(
        "HTTP 400: max_tokens exceeds model capacity of 8192",
        "max_tokens",
        16384,
    )
    assert adj is not None
    assert adj.cap == 8192
    assert adj.cacheable is True
    assert adj.temporary is False


def test_400_oom_substring_in_normal_word_is_not_temporary() -> None:
    import nika.models.models as models_module

    adj = models_module._parse_400_output_adjustment(
        "HTTP 400: unsupported parameter zoom_level for model",
        "max_tokens",
        16384,
    )
    assert adj is None or adj.temporary is False


def test_responses_vision_failed_server_error_is_retryable() -> None:
    import nika.models.models as models_module

    with pytest.raises(ProviderError) as exc:
        models_module._parse_responses_vision(
            {
                "status": "failed",
                "error": {"code": "server_error", "message": "upstream"},
            }
        )
    assert exc.value.retryable is True
    with pytest.raises(ProviderError) as exc2:
        models_module._parse_responses_vision(
            {
                "status": "failed",
                "error": {
                    "code": "invalid_request_error",
                    "message": "bad",
                },
            }
        )
    assert exc2.value.retryable is False


_ROUTE_UNSUPPORTED_ERROR: dict[str, Any] = {
    "error": {
        "code": "model_unavailable",
        "message": (
            "model unavailable: model gpt-test-responses "
            "does not support route chat_completions"
        ),
    }
}


def _attach_owned_client(
    backend: object, client: httpx.AsyncClient
) -> None:
    target = (
        backend._inner
        if isinstance(backend, VisionModelProvider)
        else backend
    )
    assert isinstance(
        target, (OpenAIProvider, OpenAIResponsesProvider, AnthropicProvider)
    )
    target._clients._owned = client
    if isinstance(backend, VisionModelProvider):
        backend._http = client


async def _drain_asyncgens() -> None:
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


def _route_chat_router(
    *,
    fallback: str = "",
    vision: bool = False,
    extra_params: dict[str, Any] | None = None,
) -> RoutingModelProvider:
    params: dict[str, Any] = {
        "max_completion_tokens": 4096,
        "reasoning_effort": "low",
        "stream_options": {"include_usage": True},
    }
    if extra_params is not None:
        params.update(extra_params)
    entry = _entry("openai", name="gw", parameters=params)
    model = ModelEntry(
        alias="testresp",
        provider="gw",
        model_id="gpt-test-responses",
        fallback=fallback,
        vision=vision,
    )
    backend = _build_backend(entry, model, "gw-key", _default_provider_factory)
    models: dict[str, ModelEntry] = {"testresp": model}
    backends: dict[str, Any] = {"testresp": backend}
    if fallback:
        backup = ModelEntry(
            alias=fallback, provider="gw", model_id="gpt-backup"
        )
        models[fallback] = backup
        backends[fallback] = _default_provider_factory(entry, backup, "gw-key")
    return RoutingModelProvider(
        models=models,
        backends=backends,
        providers={"gw": entry},
        env={"TEST_KEY": "gw-key"},
        model_alias="testresp",
    )


def _tool_request() -> CandidateRequest:
    return CandidateRequest(
        session_id="s_route",
        turn=1,
        step=1,
        messages=(Message(role="user", content="Weather in Paris?"),),
        tools=(
            ToolSpec(
                "get_weather",
                "Get weather",
                {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                },
            ),
        ),
    )


def _tool_call_events() -> list[tuple[str, dict[str, Any]]]:
    item: dict[str, Any] = {
        "id": "fc_1",
        "type": "function_call",
        "call_id": "call_weather",
        "name": "get_weather",
        "arguments": '{"city":"Paris"}',
    }
    return [
        ("response.output_item.done", {"output_index": 0, "item": item}),
        (
            "response.completed",
            {
                "response": {
                    "id": "resp_route",
                    "status": "completed",
                    "output": [item],
                    "usage": {"input_tokens": 42, "output_tokens": 11},
                }
            },
        ),
    ]


async def test_chat_route_unsupported_falls_back_to_responses_and_caches() -> (
    None
):
    paths: list[str] = []
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        bodies.append(json.loads(req.content))
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_tool_call_events()),
        )

    router = _route_chat_router()
    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    _attach_owned_client(router._backends["testresp"], shared)
    try:
        res = await router.complete(
            _tool_request(), attempt=1, cancel=asyncio.Event()
        )
        assert res.tool_calls == (
            ToolCall("call_weather", "get_weather", '{"city":"Paris"}'),
        )
        assert paths == ["/v1/chat/completions", "/v1/responses"]
        assert bodies[0]["model"] == "gpt-test-responses"
        _assert_responses_budget_body(bodies[1], 4096)
        assert bodies[1]["reasoning"] == {"effort": "low"}
        assert bodies[1]["tools"][0]["type"] == "function"
        assert bodies[1]["tools"][0]["name"] == "get_weather"

        # Learned route is shared across specialist views and param overlays.
        view = router.for_specialist("coder", "testresp").with_parameters(
            {"max_tokens": 2048}
        )
        res2 = await view.complete(
            _tool_request(), attempt=1, cancel=asyncio.Event()
        )
        assert res2.tool_calls == res.tool_calls
        assert paths == [
            "/v1/chat/completions",
            "/v1/responses",
            "/v1/responses",
        ]
        _assert_responses_budget_body(bodies[2], 2048)
        await view.close_overlays()
        assert not shared.is_closed
    finally:
        await router.close()
    await _drain_asyncgens()
    assert shared.is_closed


async def test_chat_route_unsupported_streams_preview_via_responses() -> None:
    paths: list[str] = []
    chunks: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events("streamed ok")),
        )

    router = _route_chat_router()
    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    _attach_owned_client(router._backends["testresp"], shared)
    try:
        res = await router.complete_with_preview(
            _text_request(),
            attempt=1,
            cancel=asyncio.Event(),
            emit=lambda c: chunks.append(dict(c)),
        )
        assert res.content == "streamed ok"
        text = "".join(
            str(c.get("delta", ""))
            for c in chunks
            if c.get("channel") == "content"
        )
        assert text == "streamed ok"
        assert paths == ["/v1/chat/completions", "/v1/responses"]

        chunks.clear()
        res2 = await router.complete_with_preview(
            _text_request(),
            attempt=1,
            cancel=asyncio.Event(),
            emit=lambda c: chunks.append(dict(c)),
        )
        assert res2.content == "streamed ok"
        assert paths == [
            "/v1/chat/completions",
            "/v1/responses",
            "/v1/responses",
        ]
        text2 = "".join(
            str(c.get("delta", ""))
            for c in chunks
            if c.get("channel") == "content"
        )
        assert text2 == "streamed ok"
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_chat_route_unsupported_upgrades_vision_wrapper(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    paths: list[str] = []
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        body = json.loads(req.content)
        bodies.append(body)
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_responses_sse(_completed_events("vision via resp")),
            )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "vision via resp"}
                        ],
                    }
                ],
                "usage": {"input_tokens": 12, "output_tokens": 4},
            },
        )

    router = _route_chat_router(vision=True)
    assert isinstance(router._backends["testresp"], VisionModelProvider)
    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    _attach_owned_client(router._backends["testresp"], shared)
    try:
        res = await router.complete(
            _image_request(img), attempt=1, cancel=asyncio.Event()
        )
        assert res.content == "vision via resp"
        assert paths == ["/v1/chat/completions", "/v1/responses"]
        _assert_responses_budget_body(bodies[1], 4096)
        content = bodies[1]["input"][-1]["content"]
        assert any(p["type"] == "input_image" for p in content)

        # Text-only second call delegates through the upgraded vision wrapper.
        res2 = await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert res2.content == "vision via resp"
        assert paths == [
            "/v1/chat/completions",
            "/v1/responses",
            "/v1/responses",
        ]
    finally:
        await router.close()
    await _drain_asyncgens()
    assert shared.is_closed


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (503, {"error": {"message": "model unavailable: overloaded"}}),
        (503, {"error": {"message": "upstream connection error"}}),
        (401, {"error": {"code": "invalid_api_key", "message": "bad key"}}),
        (429, {"error": {"message": "rate limit exceeded"}}),
        (
            400,
            {
                "error": {
                    "message": (
                        "Unsupported parameter 'temperature' "
                        "for route chat_completions"
                    )
                }
            },
        ),
    ],
)
async def test_non_route_errors_do_not_switch_to_responses(
    status: int, payload: dict[str, Any]
) -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(status, json=payload)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events()),
        )

    router = _route_chat_router()
    _attach_owned_client(
        router._backends["testresp"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        with pytest.raises(ProviderError) as exc:
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        assert exc.value.code == str(status)
        assert paths == ["/v1/chat/completions"]
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_route_fallback_skipped_when_cancelled() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)

    router = _route_chat_router()
    _attach_owned_client(
        router._backends["testresp"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    cancel = asyncio.Event()
    cancel.set()
    try:
        with pytest.raises(ProviderError, match="does not support route"):
            await router.complete(
                _text_request(), attempt=1, cancel=cancel
            )
        assert paths == ["/v1/chat/completions"]
    finally:
        await router.close()
    await _drain_asyncgens()


@pytest.mark.parametrize(
    ("resp_status", "resp_payload"),
    [
        (404, {"error": {"message": "Not Found"}}),
        (501, {"error": {"message": "Responses API not implemented"}}),
        (
            403,
            {
                "error": {
                    "code": "codex_harness_needed",
                    "message": "native codex clients only",
                }
            },
        ),
    ],
)
async def test_responses_unusable_not_cached_and_falls_back(
    resp_status: int, resp_payload: dict[str, Any]
) -> None:
    requests: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model = str(json.loads(req.content).get("model", ""))
        requests.append((req.url.path, model))
        if req.url.path.endswith("/responses"):
            return httpx.Response(resp_status, json=resp_payload)
        if model == "gpt-test-responses":
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_sse("backup ok"),
        )

    router = _route_chat_router(fallback="backup")
    for backend in router._backends.values():
        _attach_owned_client(
            backend,
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
    try:
        res = await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert res.content == "backup ok"
        assert requests == [
            ("/v1/chat/completions", "gpt-test-responses"),
            ("/v1/responses", "gpt-test-responses"),
            ("/v1/chat/completions", "gpt-backup"),
        ]
        # Unusable /responses must not be pinned: next call retries chat first.
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert requests[3] == ("/v1/chat/completions", "gpt-test-responses")
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_responses_codex_only_without_fallback_raises_clearly() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/responses"):
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": "codex_harness_needed",
                        "message": "native codex clients only",
                    }
                },
            )
        return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)

    router = _route_chat_router()
    _attach_owned_client(
        router._backends["testresp"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        with pytest.raises(ProviderError) as exc:
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        msg = str(exc.value)
        assert "Responses fallback failed" in msg
        assert "codex_harness_needed" in msg
        assert exc.value.retryable is True
        assert exc.value.code == "403"
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_responses_overload_keeps_route_cache_and_falls_back() -> None:
    requests: list[tuple[str, str]] = []
    resp_calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model = str(json.loads(req.content).get("model", ""))
        requests.append((req.url.path, model))
        if req.url.path.endswith("/responses"):
            resp_calls.append(1)
            if len(resp_calls) == 1:
                return httpx.Response(
                    429, json={"error": {"message": "rate limited"}}
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_responses_sse(_completed_events("astra ok")),
            )
        if model == "gpt-test-responses":
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_sse("backup ok"),
        )

    router = _route_chat_router(fallback="backup")
    for backend in router._backends.values():
        _attach_owned_client(
            backend,
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
    try:
        first = await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert first.content == "backup ok"
        second = await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert second.content == "astra ok"
        assert requests[3] == ("/v1/responses", "gpt-test-responses")
    finally:
        await router.close()
    await _drain_asyncgens()


@pytest.mark.parametrize("protocol", ["openai-responses", "anthropic"])
async def test_explicit_non_chat_protocols_do_not_switch(
    protocol: str,
) -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)

    base_url = (
        "https://gw.example.com"
        if protocol == "anthropic"
        else "https://gw.example.com/v1"
    )
    entry = _entry(protocol, name="explicit", base_url=base_url)
    model = ModelEntry(alias="m", provider="explicit", model_id="m")
    backend = _default_provider_factory(entry, model, "k")
    _attach_owned_client(
        backend,
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    router = RoutingModelProvider(
        models={"m": model},
        backends={"m": backend},
        providers={"explicit": entry},
        model_alias="m",
    )
    try:
        with pytest.raises(ProviderError, match="does not support route"):
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        expected = "/v1/responses" if protocol == "openai-responses" else (
            "/v1/messages"
        )
        assert paths == [expected]
        assert not router._graph.upgraded_backends
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_upgraded_responses_400_budget_clamps_and_learns() -> None:
    requests: list[tuple[str, int | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        cap = body.get("max_output_tokens")
        requests.append((req.url.path, cap))
        if cap == 4096:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "max_output_tokens must be at most 2048"
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events("clamped ok")),
        )

    router = _route_chat_router()
    _attach_owned_client(
        router._backends["testresp"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        res = await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert res.content == "clamped ok"
        assert requests == [
            ("/v1/responses", 4096),
            ("/v1/responses", 2048),
        ]
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert requests[-1] == ("/v1/responses", 2048)
    finally:
        await router.close()
    await _drain_asyncgens()


async def test_upsert_model_rebuilds_upgraded_backend() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(503, json=_ROUTE_UNSUPPORTED_ERROR)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_responses_sse(_completed_events("ok")),
        )

    router = _route_chat_router()
    _attach_owned_client(
        router._backends["testresp"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        first_upgraded = router._graph.upgraded_backends.get("testresp")
        assert first_upgraded is not None

        await router.upsert_model(
            "testresp", model_id="gpt-test-responses", provider="gw"
        )
        _attach_owned_client(
            router._backends["testresp"],
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        assert "testresp" not in router._graph.upgraded_backends

        # Learned route still applies to the same (gateway, model) pair.
        await router.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
        assert paths[-1] == "/v1/responses"
        assert router._graph.upgraded_backends["testresp"] is not first_upgraded
    finally:
        await router.close()
    await _drain_asyncgens()
