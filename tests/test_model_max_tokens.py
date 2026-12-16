"""Default max_tokens wiring and gateway-budget compaction regression tests."""

from __future__ import annotations

import asyncio
import gc
import json
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nextloop import (
    AgentLoop,
    AnthropicProvider,
    CandidateRequest,
    Event,
    EventType,
    InMemoryEventStore,
    LoopConfig,
    MemoryDeliveryOwner,
    Message,
    ModelProvider,
    OpenAIProvider,
    ProviderError,
    ToolCall,
    ToolRegistry,
    ToolSpec,
    TurnContext,
    TurnOutcome,
    TurnStatus,
)

from nika.config import (
    DEFAULT_MAX_TOKENS,
    ModelEntry,
    ProviderEntry,
    default_max_output_tokens,
    load_nika_config,
)
from nika.contracts import EXPECTED_NEXTLOOP_API
from nika.eval.runner import LiveProviderSettings, build_openai_provider
from nika.model_catalog import CatalogEntry, ModelCatalogStore
from nika.models.models import (
    RoutingModelProvider,
    VisionModelProvider,
    _build_backend,
    _default_provider_factory,
    _default_remote_fetcher,
    overlay_backend_params,
)

COMPACTION_PROMPT = "Summarize the conversation so far into a compact brief."
SUMMARY_TEXT = "User pasted filler text and has not asked a question yet."


def _openai_sse(chunks: list[dict[str, Any]]) -> bytes:
    frames = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    frames.append("data: [DONE]\n\n")
    return "".join(frames).encode()


def _openai_chunk(
    delta: dict[str, Any], finish_reason: str | None = None
) -> dict[str, Any]:
    return {
        "choices": [{"delta": delta, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 32, "completion_tokens": 8},
    }


def _anthropic_sse(text: str) -> bytes:
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 9}},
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
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 4},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in events
    ).encode()


def _stream_mock(bodies: list[dict[str, Any]]) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if request.url.path.endswith("/v1/messages"):
            payload = _anthropic_sse("ok")
        else:
            payload = _openai_sse([_openai_chunk({"content": "ok"}, "stop")])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=payload,
        )

    return httpx.MockTransport(_handler)


def _vision_mock(bodies: list[dict[str, Any]]) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if request.url.path.endswith("/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "image ok"}],
                    "stop_reason": "end_turn",
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "image ok"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    return httpx.MockTransport(_handler)


def _image_request(img: Path) -> CandidateRequest:
    prompt = (
        "Describe this screenshot\n\n[Attachments]\n"
        f"- image:att_1 (shot.png, image/png, path={img})"
    )
    return CandidateRequest(
        session_id="s_img",
        turn=1,
        step=1,
        messages=(Message(role="user", content=prompt),),
        tools=(),
    )


def _text_request() -> CandidateRequest:
    return CandidateRequest(
        session_id="s_txt",
        turn=1,
        step=1,
        messages=(Message(role="user", content="hello"),),
        tools=(),
    )


def test_default_factory_sets_max_tokens_and_provider_overrides() -> None:
    oai_entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://oai.example.com/v1",
        api_key_env="TEST_KEY",
    )
    ant_entry = ProviderEntry(
        name="ant",
        protocol="anthropic",
        base_url="https://ant.example.com",
        api_key_env="TEST_KEY",
    )
    model = ModelEntry(alias="fast", provider="oai", model_id="m")

    oai = _default_provider_factory(oai_entry, model, "test-key")
    ant = _default_provider_factory(ant_entry, model, "test-key")
    assert isinstance(oai, OpenAIProvider)
    assert isinstance(ant, AnthropicProvider)
    assert oai.default_parameters == {"max_tokens": 65536}
    assert ant.default_parameters == {"max_tokens": 65536}

    custom = ProviderEntry(
        name="custom",
        protocol="openai",
        base_url="https://oai.example.com/v1",
        api_key_env="TEST_KEY",
        parameters={"max_tokens": 8192, "temperature": 0.2},
    )
    tuned = _default_provider_factory(custom, model, "test-key")
    assert isinstance(tuned, OpenAIProvider)
    assert tuned.default_parameters == {"max_tokens": 8192, "temperature": 0.2}


def test_config_parses_provider_parameters_tables(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[providers.gw]
protocol = "openai"
base_url = "https://gw.example.com/v1"
api_key_env = "TEST_KEY"

[providers.gw.parameters]
max_tokens = 8192

[providers.ant]
protocol = "anthropic"
base_url = "https://ant.example.com"
api_key_env = "TEST_KEY"
default_parameters = { max_tokens = 12288 }

[models.fast]
provider = "gw"
model_id = "m"
""",
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    assert cfg.providers["gw"].parameters == {"max_tokens": 8192}
    assert cfg.providers["ant"].parameters == {"max_tokens": 12288}


async def test_openai_and_anthropic_wire_max_tokens_and_overrides() -> None:
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=_stream_mock(bodies)) as client:
        for cls in (OpenAIProvider, AnthropicProvider):
            base_url = (
                "https://ant.example.com"
                if cls is AnthropicProvider
                else "https://oai.example.com/v1"
            )
            provider = cls(
                model_id="m",
                base_url=base_url,
                api_key="test-key",
                default_parameters={"max_tokens": DEFAULT_MAX_TOKENS},
                http_client=client,
            )
            await provider.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            tuned = cls(
                model_id="m",
                base_url=base_url,
                api_key="test-key",
                default_parameters={"max_tokens": 8192},
                http_client=client,
            )
            await tuned.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )

    assert [b["max_tokens"] for b in bodies] == [16384, 8192, 16384, 8192]

    oai_bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=_stream_mock(oai_bodies)) as client:
        base = _default_provider_factory(
            ProviderEntry(
                name="oai",
                protocol="openai",
                base_url="https://oai.example.com/v1",
                api_key_env="TEST_KEY",
            ),
            ModelEntry(alias="fast", provider="oai", model_id="m"),
            "test-key",
        )
        assert isinstance(base, OpenAIProvider)
        base.http_client = client
        overlaid = overlay_backend_params(base, {"max_tokens": 4096})
        assert isinstance(overlaid, OpenAIProvider)
        await overlaid.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
    assert oai_bodies[0]["max_tokens"] == 4096
    assert isinstance(base, OpenAIProvider)
    assert base.default_parameters == {"max_tokens": 65536}
    gc.collect()
    await asyncio.sleep(0)


async def test_vision_payloads_send_max_tokens_without_hardcoded_cap(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    for protocol in ("openai", "anthropic"):
        bodies: list[dict[str, Any]] = []
        base_url = (
            "https://ant.example.com"
            if protocol == "anthropic"
            else "https://oai.example.com/v1"
        )
        async with httpx.AsyncClient(transport=_vision_mock(bodies)) as client:
            entry = ProviderEntry(
                name="gw",
                protocol=protocol,
                base_url=base_url,
                api_key_env="TEST_KEY",
            )
            model = ModelEntry(
                alias="vis", provider="gw", model_id="m-vis", vision=True
            )
            backend = _build_backend(
                entry, model, "test-key", _default_provider_factory
            )
            assert isinstance(backend, VisionModelProvider)
            expected_default = 65536
            assert backend.default_parameters == {
                "max_tokens": expected_default
            }
            backend = VisionModelProvider(
                backend._inner,
                vision=True,
                protocol=protocol,
                base_url=base_url,
                api_key="test-key",
                model_id="m-vis",
                http=client,
                default_parameters=backend.default_parameters,
            )
            resp = await backend.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert resp.content == "image ok"

            tuned_entry = ProviderEntry(
                name="gw",
                protocol=protocol,
                base_url=base_url,
                api_key_env="TEST_KEY",
                parameters={"max_tokens": 8192},
            )
            tuned = _build_backend(
                tuned_entry, model, "test-key", _default_provider_factory
            )
            assert isinstance(tuned, VisionModelProvider)
            assert tuned.default_parameters == {"max_tokens": 8192}
            tuned = VisionModelProvider(
                tuned._inner,
                vision=True,
                protocol=protocol,
                base_url=base_url,
                api_key="test-key",
                model_id="m-vis",
                http=client,
                default_parameters=tuned.default_parameters,
            )
            await tuned.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            if protocol == "openai":
                overlaid = overlay_backend_params(
                    backend, {"max_tokens": 4096}
                )
                assert isinstance(overlaid, VisionModelProvider)
                overlaid._http = client
                await overlaid.complete(
                    _image_request(img), attempt=1, cancel=asyncio.Event()
                )

        expected = (
            [65536, 8192, 4096]
            if protocol == "openai"
            else [65536, 8192]
        )
        assert [b["max_tokens"] for b in bodies] == expected


async def test_build_openai_provider_sends_default_max_tokens() -> None:
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=_stream_mock(bodies)) as client:
        settings = LiveProviderSettings(
            base_url="https://oai.example.com/v1", api_key="test-key"
        )
        provider = build_openai_provider(settings, client)
        await provider.complete(
            _text_request(), attempt=1, cancel=asyncio.Event()
        )
    assert bodies[0]["max_tokens"] == 16384
    assert bodies[0]["temperature"] == 1
    gc.collect()
    await asyncio.sleep(0)


class _TinyBudgetGateway:
    """Fake gateway: tiny default budget burns all tokens on reasoning."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self._server: asyncio.Server | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        sock = self._server.sockets[0]
        return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"

    async def __aenter__(self) -> _TinyBudgetGateway:
        self._server = await asyncio.start_server(
            self._handle, host="127.0.0.1", port=0
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    def _reply(self, body: dict[str, Any]) -> bytes:
        is_compaction = (
            body["messages"][-1].get("content") == COMPACTION_PROMPT
        )
        budget = body.get("max_tokens")
        effective = 512 if budget is None else int(budget)
        if is_compaction:
            if effective < 2048:
                return _openai_sse(
                    [
                        _openai_chunk({"reasoning_content": "thinking " * 64}),
                        _openai_chunk({}, "length"),
                    ]
                )
            return _openai_sse(
                [
                    _openai_chunk({"reasoning_content": "condensing context"}),
                    _openai_chunk({"content": SUMMARY_TEXT}, "stop"),
                ]
            )
        if not body.get("stream"):
            return json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "vision ok",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }
            ).encode()
        return _openai_sse([_openai_chunk({"content": "Ready."}, "stop")])

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            raw = await reader.readexactly(length)
            body = json.loads(raw)
            self.bodies.append(body)
            payload = self._reply(body)
            is_stream = bool(body.get("stream"))
            content_type = (
                b"text/event-stream" if is_stream else b"application/json"
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: "
                + content_type
                + b"\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


def _write_gateway_config(tmp_path: Path, base_url: str) -> Path:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[providers.gw]
protocol = "openai"
base_url = "{base_url}"
api_key_env = "TEST_GW_KEY"

[models.fast]
provider = "gw"
model_id = "reasoning-model"
""",
        encoding="utf-8",
    )
    return cfg_path


def _loop_config() -> LoopConfig:
    return LoopConfig(
        system_prompt="You are terse.",
        compaction_prompt=COMPACTION_PROMPT,
        context_window=2000,
        output_reserve=200,
        retry_backoff_seconds=0.0,
    )


async def _run_compaction_turn(
    provider: ModelProvider, session_id: str
) -> tuple[TurnOutcome, list[Event]]:
    store = InMemoryEventStore()
    context = TurnContext(
        session_id=session_id,
        initial_input="Remember token ZEBRA-42. " + ("filler " * 1200),
        config=_loop_config(),
        store=store,
        provider=provider,
        tools=ToolRegistry(),
        delivery=MemoryDeliveryOwner(),
    )
    outcome = await AgentLoop().run(context)
    events = list(await store.load_surface(session_id))
    return outcome, events


async def test_routing_and_upserted_models_send_default_max_tokens(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    async with _TinyBudgetGateway() as gw:
        cfg = load_nika_config(_write_gateway_config(tmp_path, gw.base_url))
        router = RoutingModelProvider.from_config(
            cfg, {"TEST_GW_KEY": "test-key"}
        )
        try:
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            tuned = router.with_parameters({"max_tokens": 8192})
            await tuned.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            await router.upsert_model("added", model_id="m-added")
            added = router.for_specialist("main", "added")
            await added.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )

            await router.upsert_model("vis", model_id="m-vis", vision=True)
            vis = router.for_specialist("main", "vis")
            await vis.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            vis_tuned = vis.with_parameters({"max_tokens": 4096})
            await vis_tuned.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            await vis_tuned.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            await router.close_overlays()
            await tuned.close_overlays()
            await vis_tuned.close_overlays()
        finally:
            await router.close()
        gc.collect()
        await asyncio.sleep(0)

    sent = [b["max_tokens"] for b in gw.bodies]
    assert sent == [65536, 8192, 65536, 65536, 4096, 4096]


async def test_compaction_succeeds_with_default_max_tokens_and_failed_without(
    tmp_path: Path,
) -> None:
    async with _TinyBudgetGateway() as gw:
        cfg = load_nika_config(_write_gateway_config(tmp_path, gw.base_url))
        router = RoutingModelProvider.from_config(
            cfg, {"TEST_GW_KEY": "test-key"}
        )
        try:
            ok_outcome, ok_events = await _run_compaction_turn(
                router, "s_fixed"
            )
            compacted = [
                e for e in ok_events if e.event_type == EventType.COMPACTION
            ]
            assert ok_outcome.status == TurnStatus.SUCCEEDED, ok_outcome.error
            assert len(compacted) == 1
            assert compacted[0].payload["summary"] == SUMMARY_TEXT
            assert len(gw.bodies) == 2
            assert gw.bodies[0]["messages"][-1]["content"] == (
                COMPACTION_PROMPT
            )
            assert gw.bodies[0]["max_tokens"] == 65536

            gw.bodies.clear()
            legacy = OpenAIProvider(
                model_id="reasoning-model",
                base_url=gw.base_url,
                api_key="test-key",
            )
            try:
                bad_outcome, _ = await _run_compaction_turn(legacy, "s_legacy")
            finally:
                await legacy.close()
            assert bad_outcome.status == TurnStatus.FAILED
            assert (
                bad_outcome.error
                == "Compaction returned an empty or non-shrinking summary"
            )
            assert "max_tokens" not in gw.bodies[0]

            gw.bodies.clear()
            tiny = router.with_parameters({"max_tokens": 512})
            tiny_outcome, _ = await _run_compaction_turn(tiny, "s_tiny")
            assert tiny_outcome.status == TurnStatus.FAILED
            assert tiny_outcome.error == (
                "Compaction returned an empty or non-shrinking summary"
            )
            assert gw.bodies[0]["max_tokens"] == 512
        finally:
            await router.close()
        gc.collect()
        await asyncio.sleep(0)


async def test_vision_payload_pins_non_streaming(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=_vision_mock(bodies)) as client:
        entry = ProviderEntry(
            name="gw",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
            parameters={"stream": True, "stream_options": {"include_usage": True}},
        )
        model = ModelEntry(
            alias="vis", provider="gw", model_id="m-vis", vision=True
        )
        backend = _build_backend(
            entry, model, "test-key", _default_provider_factory
        )
        assert isinstance(backend, VisionModelProvider)
        backend._http = client
        await backend.complete(
            _image_request(img), attempt=1, cancel=asyncio.Event()
        )
    assert bodies[0]["stream"] is False
    assert "stream_options" not in bodies[0]
    assert bodies[0]["max_tokens"] == 65536


def test_default_max_output_tokens_scales_with_context_window() -> None:
    assert default_max_output_tokens(8_192) == 4_096
    assert default_max_output_tokens(16_384) == 4_096
    assert default_max_output_tokens(32_768) == 8_192
    assert default_max_output_tokens(65_536) == 16_384
    assert default_max_output_tokens(128_000) == 32_000
    assert default_max_output_tokens(200_000) == 50_000
    assert default_max_output_tokens(970_000) == 65_536
    assert default_max_output_tokens(2_000_000) == 65_536


def test_model_and_catalog_max_output_tokens_override(tmp_path: Path) -> None:
    entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://oai.example.com/v1",
        api_key_env="TEST_KEY",
    )
    small = ModelEntry(
        alias="c128",
        provider="oai",
        model_id="m128",
        context_window=128_000,
    )
    capped = ModelEntry(
        alias="c970",
        provider="oai",
        model_id="m970",
        context_window=970_000,
        max_output_tokens=32_768,
    )
    b_small = _default_provider_factory(entry, small, "k")
    b_capped = _default_provider_factory(entry, capped, "k")
    assert isinstance(b_small, OpenAIProvider)
    assert isinstance(b_capped, OpenAIProvider)
    assert b_small.default_parameters == {"max_tokens": 32_000}
    assert b_capped.default_parameters == {"max_tokens": 32_768}

    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    cat = store.load()
    store._write(
        type(cat)(
            entries={
                "custom": CatalogEntry(
                    alias="custom",
                    provider="oai",
                    model_id="m-custom",
                    context_window=200_000,
                    max_output_tokens=16_384,
                )
            }
        )
    )
    raw: dict[str, Any] = {"models": {}}
    store.apply_to_raw(raw)
    assert raw["models"]["custom"]["max_output_tokens"] == 16_384
    cfg = load_nika_config(
        _write_gateway_config(tmp_path, "https://oai.example.com/v1")
    )
    assert cfg.models["fast"].max_output_tokens is None


def _strict_gateway(
    bodies: list[dict[str, Any]], mode: str
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        cap = int(body.get("max_tokens", 0))
        if mode == "cap16k" and cap > 16_384 and "capped" not in body:
            body["capped"] = True
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            f"max_tokens is too large: {cap}. This model "
                            "supports at most 16384 completion tokens."
                        )
                    }
                },
            )
        if mode == "o_series" and "max_tokens" in body:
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
            content=_openai_sse(
                [_openai_chunk({"content": "ok"}, "stop")]
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    return httpx.MockTransport(handler)


async def test_strict_provider_400_clamps_and_caches_output_limit(
    tmp_path: Path,
) -> None:
    for mode in ("cap16k", "o_series"):
        bodies: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=_strict_gateway(bodies, mode)
        ) as client:
            entry = ProviderEntry(
                name="strict",
                protocol="openai",
                base_url="https://strict.example.com/v1",
                api_key_env="TEST_KEY",
            )
            model = ModelEntry(
                alias="s",
                provider="strict",
                model_id="m-strict",
                context_window=200_000,
            )
            backend = _default_provider_factory(entry, model, "test-key")
            assert isinstance(backend, OpenAIProvider)
            backend.http_client = client
            router = RoutingModelProvider(
                models={"s": model},
                backends={"s": backend},
                providers={"strict": entry},
                model_alias="s",
            )
            try:
                r1 = await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
                r2 = await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
                assert r1.content == "ok"
                assert r2.content == "ok"
                gc.collect()
                await asyncio.sleep(0)
            finally:
                await router.close_overlays()
                await router.close()
        if mode == "cap16k":
            assert [b.get("max_tokens") for b in bodies] == [
                50_000,
                16_384,
                16_384,
            ]
        else:
            assert len(bodies) == 3
            assert "max_tokens" in bodies[0]
            assert "max_tokens" not in bodies[1]
            assert bodies[1]["max_completion_tokens"] == 50_000
            assert bodies[2]["max_completion_tokens"] == 50_000
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


async def test_remaining_context_window_clamps_output_budget() -> None:
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        transport=_stream_mock(bodies)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="big",
            provider="oai",
            model_id="m-big",
            context_window=970_000,
        )
        backend = _default_provider_factory(entry, model, "test-key")
        assert isinstance(backend, OpenAIProvider)
        backend.http_client = client
        router = RoutingModelProvider(
            models={"big": model},
            backends={"big": backend},
            providers={"oai": entry},
            model_alias="big",
        )
        try:
            big_request = CandidateRequest(
                session_id="s",
                turn=1,
                step=1,
                messages=(
                    Message(role="user", content="x" * (945_000 * 3)),
                ),
                tools=(),
            )
            await router.complete(
                big_request, attempt=1, cancel=asyncio.Event()
            )
        finally:
            await router.close_overlays()
            await router.close()
    sent = bodies[0]["max_tokens"]
    assert 2048 <= sent < 65_536
    est_in = max(2048, len(big_request.canonical_bytes()) // 3)
    raw_remaining = 970_000 - est_in - 512
    assert sent == max(2048, (raw_remaining // 2048) * 2048)
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


async def test_overlay_supports_nested_dict_params_and_shares_client() -> None:
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=_stream_mock(bodies)) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(alias="m", provider="oai", model_id="m")
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIProvider)
        backend.http_client = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            tuned = router.with_parameters(
                {"response_format": {"type": "json_object"}}
            )
            res = await tuned.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content
            overlays = list(tuned._param_overlays.values())
            assert len(overlays) == 1
            overlay = overlays[0]
            assert isinstance(overlay, OpenAIProvider)
            assert overlay.default_parameters["response_format"] == {
                "type": "json_object"
            }
            await tuned.close_overlays()
        finally:
            await router.close_overlays()
            await router.close()
    assert bodies[0]["response_format"] == {"type": "json_object"}
    gc.collect()
    await asyncio.sleep(0)


async def test_vision_o_series_retry_drops_max_tokens_on_text_and_image(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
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
        if body.get("stream"):
            return httpx.Response(
                200,
                content=_openai_sse(
                    [_openai_chunk({"content": "vision ok"}, "stop")]
                ),
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": "m-vis",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "vision ok",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
            parameters={"temperature": 0.3},
        )
        model = ModelEntry(
            alias="vis",
            provider="oai",
            model_id="m-vis",
            vision=True,
            context_window=200_000,
        )
        backend = _build_backend(
            entry, model, "k", _default_provider_factory
        )
        assert isinstance(backend, VisionModelProvider)
        assert isinstance(backend._inner, OpenAIProvider)
        backend._http = client
        backend._inner.http_client = client
        router = RoutingModelProvider(
            models={"vis": model},
            backends={"vis": backend},
            providers={"oai": entry},
            model_alias="vis",
        )
        try:
            r_text = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            r_img = await router.complete(
                _image_request(img), attempt=1, cancel=asyncio.Event()
            )
            assert r_text.content == "vision ok"
            assert r_img.content == "vision ok"
        finally:
            await router.close()
    assert len(bodies) == 3
    assert "max_tokens" in bodies[0]
    for retry_body in bodies[1:]:
        assert "max_tokens" not in retry_body
        assert retry_body["max_completion_tokens"] == 50_000
        assert retry_body["temperature"] == 0.3
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


async def test_prompt_too_long_400_is_not_cached_as_output_limit() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "This model's maximum context length is 128000 "
                        "tokens. However, your messages resulted in 135000 "
                        "tokens. Please reduce the length of the messages."
                    )
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(alias="m", provider="oai", model_id="m")
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIProvider)
        backend.http_client = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert router._graph.learned_output_limits == {}
        finally:
            await router.close()
    assert calls == 1
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


def test_small_window_pack_defaults_output_reserve_safely(
    tmp_path: Path,
) -> None:
    from nika.skills.packs import load_specialist_packs

    root = tmp_path / "specialists"
    (root / "_shared").mkdir(parents=True)
    (root / "SYSTEM.md").write_text("sys", encoding="utf-8")
    (root / "_shared" / "COMPACTION.md").write_text("cmp", encoding="utf-8")
    role = root / "main"
    role.mkdir()
    (role / "AGENTS.md").write_text("agent", encoding="utf-8")
    (role / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\n'
        'name = "main"\n'
        f'min_nextloop = "{EXPECTED_NEXTLOOP_API}"\n'
        'event_schema = "1.1"\n'
        "tools = []\n"
        "[loop]\n"
        "context_window = 8192\n",
        encoding="utf-8",
    )
    packs = load_specialist_packs(root, available_tools=[])
    assert packs["main"].loop_config.output_reserve == 2048


async def test_growing_context_bounds_overlays_and_shares_client_pool() -> None:
    from nika.models.models import _OVERLAY_CACHE_MAX

    entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://pool.example.com/v1",
        api_key_env="TEST_KEY",
    )
    model = ModelEntry(
        alias="m",
        provider="oai",
        model_id="m-ctx",
        context_window=128_000,
    )
    backend = _default_provider_factory(entry, model, "k")
    assert isinstance(backend, OpenAIProvider)
    assert backend.http_client is None
    bodies: list[dict[str, Any]] = []
    shared = httpx.AsyncClient(transport=_stream_mock(bodies))
    backend._clients._owned = shared
    router = RoutingModelProvider(
        models={"m": model},
        backends={"m": backend},
        providers={"oai": entry},
        model_alias="m",
    )
    try:
        short = _text_request()
        short_budget = router._output_budget_params(model, backend, short)
        assert router._target_with_params(backend, short_budget) is backend
        assert len(router._param_overlays) == 0

        for idx in range(30):
            size = (96_000 + idx * 777) * 3
            req = CandidateRequest(
                session_id="s",
                turn=1,
                step=idx + 1,
                messages=(Message(role="user", content="x" * size),),
                tools=(),
            )
            res = await router.complete(req, attempt=1, cancel=asyncio.Event())
            assert res.content == "ok"
            assert len(router._param_overlays) <= _OVERLAY_CACHE_MAX
        assert len(router._param_overlays) <= 30
        for overlay in router._param_overlays.values():
            assert isinstance(overlay, OpenAIProvider)
            pooled = await overlay._clients.client()
            assert pooled is shared
        # Evicting overlays or closing them must not close the shared pool.
        await router.close_overlays()
        assert not shared.is_closed
    finally:
        await router.close()
        if not shared.is_closed:
            await shared.aclose()
    gc.collect()
    await asyncio.sleep(0.05)


async def test_explicit_provider_token_parameters_preserved_on_wire() -> None:
    bodies: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        transport=_stream_mock(bodies)
    ) as client:
        mt_entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
            parameters={"max_tokens": 4096},
        )
        mct_entry = ProviderEntry(
            name="reason",
            protocol="openai",
            base_url="https://reason.example.com/v1",
            api_key_env="TEST_KEY",
            parameters={"max_completion_tokens": 8192},
        )
        m1 = ModelEntry(
            alias="m1", provider="oai", model_id="m1", context_window=200_000
        )
        m2 = ModelEntry(
            alias="m2", provider="reason", model_id="m2", context_window=200_000
        )
        b1 = _default_provider_factory(mt_entry, m1, "k")
        b2 = _default_provider_factory(mct_entry, m2, "k")
        assert isinstance(b1, OpenAIProvider) and isinstance(b2, OpenAIProvider)
        b1._clients._external = client
        b2._clients._external = client
        router = RoutingModelProvider(
            models={"m1": m1, "m2": m2},
            backends={"m1": b1, "m2": b2},
            providers={"oai": mt_entry, "reason": mct_entry},
            model_alias="m1",
        )
        try:
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert len(router._param_overlays) == 0
            switched = router.for_specialist("coder", "m2")
            await switched.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
        finally:
            await router.close()
    assert bodies[0]["max_tokens"] == 4096
    assert bodies[1]["max_completion_tokens"] == 8192
    assert "max_tokens" not in bodies[1]
    gc.collect()
    await asyncio.sleep(0.05)


@pytest.mark.parametrize(
    ("protocol", "err_message", "initial_cap"),
    [
        (
            "anthropic",
            "max_tokens: 50000 > 8192, which is the maximum allowed number "
            "of output tokens for claude-3-5-sonnet-20241022",
            50_000,
        ),
        (
            "openai",
            "Invalid max_tokens value, the valid range of max_tokens is "
            "[1, 8192]",
            65_536,
        ),
    ],
)
async def test_real_world_400_formats_clamp_once_and_cache(
    protocol: str, err_message: str, initial_cap: int
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        cap = int(body["max_tokens"])
        sent.append(cap)
        if cap > 8192:
            if protocol == "anthropic":
                return httpx.Response(
                    400,
                    json={
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": err_message,
                        },
                    },
                )
            return httpx.Response(
                400, json={"error": {"message": err_message}}
            )
        if protocol == "anthropic":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_anthropic_sse("ok"),
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="p",
            protocol=protocol,
            base_url=f"https://{protocol}.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m",
            provider="p",
            model_id="claude-3-5-sonnet-20241022"
            if protocol == "anthropic"
            else "deepseek-chat",
            context_window=200_000 if protocol == "anthropic" else 970_000,
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"p": entry},
            model_alias="m",
        )
        try:
            r1 = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            r2 = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert r1.content == "ok" and r2.content == "ok"
            key = (protocol, entry.base_url, model.model_id)
            assert router._graph.learned_output_limits[key] == (
                "max_tokens",
                8192,
            )
        finally:
            await router.close()
    assert sent == [initial_cap, 8192, 8192]
    gc.collect()
    await asyncio.sleep(0.05)


async def test_double_guessed_400_records_tighter_cap_without_loop() -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cap = int(json.loads(request.content)["max_tokens"])
        sent.append(cap)
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "max_tokens is too large for this model"
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=200_000
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert sent == [50_000, 25_000]
            key = ("openai", entry.base_url, "m")
            assert router._graph.learned_output_limits[key] == (
                "max_tokens",
                12_500,
            )
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert sent[2] == 12_500
        finally:
            await router.close()


async def test_context_prompt_and_temporary_400s_never_poison_cache() -> None:
    bodies: list[dict[str, Any]] = []
    mode = "vllm_context"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if mode == "vllm_context":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "This model's maximum context length is 32768 "
                            "tokens. However, you requested 40000 tokens "
                            "(35000 in the messages, 5000 in the completion "
                            "tokens)."
                        )
                    }
                },
            )
        if mode == "per_request" and body["max_tokens"] > 2768:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "max_tokens must be at most 2768 "
                            "(context 32768, prompt 30000)"
                        )
                    }
                },
            )
        if mode == "temporary" and body["max_tokens"] > 4096:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "Temporary capacity limit: max_tokens must be "
                            "at most 4096 right now"
                        )
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=128_000
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert len(bodies) == 1
            assert router._graph.learned_output_limits == {}

            mode = "per_request"
            res = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "ok"
            assert [b["max_tokens"] for b in bodies[1:]] == [32_000, 2768]
            assert router._graph.learned_output_limits == {}

            mode = "temporary"
            res2 = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res2.content == "ok"
            assert [b["max_tokens"] for b in bodies[3:]] == [32_000, 4096]
            assert router._graph.learned_output_limits == {}
        finally:
            await router.close()
    gc.collect()
    await asyncio.sleep(0.05)


async def test_double_context_400_retry_never_poisons_output_limit_cache() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        mt = int(body["max_tokens"])
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        f"max_tokens must be at most {mt - 100} "
                        f"(context 32768, prompt {30000 + len(bodies) * 268})"
                    )
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=128_000
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert len(bodies) == 2
            assert router._graph.learned_output_limits == {}
        finally:
            await router.close()


async def test_sse_error_frame_without_400_status_triggers_clamp() -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cap = int(json.loads(request.content)["max_tokens"])
        sent.append(cap)
        if cap > 8192:
            err = {
                "error": {
                    "type": "invalid_request_error",
                    "message": (
                        f"max_tokens: {cap} > 8192, which is the maximum "
                        "allowed for this model."
                    ),
                }
            }
            frame = f"event: error\ndata: {json.dumps(err)}\n\n".encode()
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frame,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=200_000
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            res = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "ok"
            assert sent == [50_000, 8192]
        finally:
            await router.close()
    gc.collect()
    await asyncio.sleep(0.05)


async def test_anthropic_never_drops_or_renames_max_tokens() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("max_tokens", 0) > 4096:
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": (
                            "max_tokens is not supported above 4096; "
                            "use max_completion_tokens on OpenAI instead"
                        ),
                    },
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_anthropic_sse("ok"),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="ant",
            protocol="anthropic",
            base_url="https://ant.example.com",
            api_key_env="TEST_KEY",
            parameters={"max_completion_tokens": 8192},
        )
        model = ModelEntry(
            alias="c", provider="ant", model_id="claude-3-haiku",
            context_window=200_000,
        )
        backend = _default_provider_factory(entry, model, "k")
        backend._clients._external = client  # type: ignore[attr-defined]
        router = RoutingModelProvider(
            models={"c": model},
            backends={"c": backend},
            providers={"ant": entry},
            model_alias="c",
        )
        try:
            res = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "ok"
        finally:
            await router.close()
    for body in bodies:
        assert "max_tokens" in body
        assert "max_completion_tokens" not in body
    assert [b["max_tokens"] for b in bodies] == [50_000, 4096]
    gc.collect()
    await asyncio.sleep(0.05)


def test_input_estimate_counts_tools_tool_calls_and_cjk() -> None:
    from nika.models.models import _estimate_input_tokens

    spec = ToolSpec(
        "big_tool",
        "desc " * 500,
        {"type": "object", "properties": {"x": {"type": "string"}}},
    )
    req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(
            Message(role="user", content="中文字符" * 500),
            Message(
                role="assistant",
                content="",
                tool_calls=(
                    ToolCall(
                        "c1", "big_tool", '{"x": "' + "y" * 4000 + '"}'
                    ),
                ),
            ),
        ),
        tools=(spec,),
    )
    est = _estimate_input_tokens(req)
    assert est == max(2048, len(req.canonical_bytes()) // 3)
    assert est > 3000


def test_loop_output_reserve_scales_modestly_and_shared_validator() -> None:
    from nika.config import default_loop_output_reserve
    from nika.model_catalog import normalize_max_output_tokens
    from nika.skills.packs import _build_loop_config

    assert default_loop_output_reserve(32_768) == 4_096
    assert default_loop_output_reserve(128_000) == 8_192
    assert default_loop_output_reserve(970_000) == 8_192
    assert default_loop_output_reserve(8_192) == 2_048
    assert default_loop_output_reserve(1_024) == 512
    cfg = _build_loop_config(
        {"loop": {"context_window": 32_768}}, "sys", "cmp"
    )
    assert cfg.output_reserve == 4_096

    assert normalize_max_output_tokens(None) is None
    assert normalize_max_output_tokens("") is None
    assert normalize_max_output_tokens(8192) == 8192
    assert normalize_max_output_tokens("8192") == 8192
    for bad in (True, False, 0, -4, 1.5, "abc"):
        with pytest.raises(ValueError, match="max_output_tokens"):
            normalize_max_output_tokens(bad)


async def test_explicit_cap_not_suppressed_by_guessed_learned_limit() -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cap = int(json.loads(request.content)["max_tokens"])
        sent.append(cap)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
            parameters={"max_tokens": 16_000},
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=200_000
        )
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIProvider)
        backend._clients._external = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        key = ("openai", entry.base_url, "m")
        router._graph.learned_output_limits[key] = ("max_tokens", 2048)
        try:
            res = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "ok"
            assert sent == [16_000]
        finally:
            await router.close()
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


async def test_guessed_learned_limit_expires_but_explicit_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(
        "nika.models.models.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    sent: list[int] = []
    mode = "guessed"

    def handler(request: httpx.Request) -> httpx.Response:
        cap = int(json.loads(request.content)["max_tokens"])
        sent.append(cap)
        if mode == "guessed":
            return httpx.Response(
                400,
                json={"error": {"message": "max_tokens is too large"}},
            )
        if mode == "explicit" and cap > 8192:
            return httpx.Response(
                400,
                json={"error": {"message": "max_tokens > 8192"}},
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=200_000
        )
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIProvider)
        backend._clients._external = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        key = ("openai", entry.base_url, "m")
        try:
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert sent == [50_000, 25_000]
            assert router._graph.learned_output_limits[key] == (
                "max_tokens",
                12_500,
            )
            # Within 30 min the guessed cap is reused.
            now[0] += 600
            with pytest.raises(ProviderError):
                await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
            assert sent[2] == 12_500
            # After 30 min since the last guessed learning, relearn default.
            now[0] += 1_801
            mode = "ok"
            res = await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert res.content == "ok"
            assert sent[-1] == 50_000
            assert key not in router._graph.learned_output_limits

            # Explicitly parsed numeric caps stay valid beyond 30 min.
            mode = "explicit"
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert router._graph.learned_output_limits[key] == (
                "max_tokens",
                8192,
            )
            now[0] += 86_400
            await router.complete(
                _text_request(), attempt=1, cancel=asyncio.Event()
            )
            assert sent[-1] == 8192
        finally:
            await router.close()
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


class _SlotOpenAIProvider(OpenAIProvider):
    pass


async def test_param_overlay_cache_pins_backend_against_id_reuse() -> None:
    entry = ProviderEntry(
        name="oai",
        protocol="openai",
        base_url="https://one.example/v1",
        api_key_env="TEST_KEY",
    )
    model = ModelEntry(alias="m", provider="oai", model_id="m")
    base = _default_provider_factory(entry, model, "k")
    router = RoutingModelProvider(
        models={"m": model},
        backends={"m": base},
        providers={"oai": entry},
        model_alias="m",
    )
    try:
        b1 = _SlotOpenAIProvider(
            model_id="m",
            base_url="https://one.example/v1",
            api_key="k1",
            default_parameters={"temperature": 0.1},
        )
        ref = weakref.ref(b1)
        old_id = id(b1)
        overlay1 = router._target_with_params(b1, {"max_tokens": 4096})
        assert overlay1 is not b1
        del b1
        gc.collect()

        candidates: list[_SlotOpenAIProvider] = []
        b2: _SlotOpenAIProvider | None = None
        if ref() is None:
            for _ in range(64):
                cand = _SlotOpenAIProvider(
                    model_id="m",
                    base_url="https://two.example/v2",
                    api_key="k2",
                    default_parameters={"temperature": 0.9},
                )
                candidates.append(cand)
                if id(cand) == old_id:
                    b2 = cand
                    break
            assert b2 is not None, "expected CPython slot reuse when unpinned"
        else:
            b2 = _SlotOpenAIProvider(
                model_id="m",
                base_url="https://two.example/v2",
                api_key="k2",
                default_parameters={"temperature": 0.9},
            )
            candidates.append(b2)
            assert id(b2) != old_id

        out = router._target_with_params(b2, {"max_tokens": 4096})
        assert isinstance(out, OpenAIProvider)
        assert out.base_url == "https://two.example/v2"
        assert out.default_parameters["temperature"] == 0.9
        assert ref() is not None
        await router.close_overlays()
        gc.collect()
        assert ref() is None
    finally:
        await router.close()


@pytest.mark.parametrize(
    "base_url",
    [
        "https://gw.example.com/v1/responses",
        "https://gw.example.com/v1/responses/",
        "https://gw.example.com/v1/",
    ],
)
async def test_remote_fetcher_strips_responses_suffix(base_url: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    transport = httpx.MockTransport(handler)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport, **kwargs)

    entry = ProviderEntry(
        name="resp",
        protocol="openai-responses",
        base_url=base_url,
        api_key_env="TEST_KEY",
    )
    models = await _default_remote_fetcher(entry, "k", client_factory=factory)
    assert models == ["m1"]
    assert seen == ["https://gw.example.com/v1/models"]


@pytest.mark.parametrize(
    "hint",
    ["out of memory", "oom", "busy", "try again"],
)
@pytest.mark.parametrize("explicit_msg", [False, True])
async def test_temporary_engine_400_hints_never_poison_learned_cap(
    hint: str, explicit_msg: bool
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cap = int(json.loads(request.content)["max_tokens"])
        sent.append(cap)
        msg = (
            f"max_tokens must be at most 4096 ({hint})"
            if explicit_msg
            else f"Engine error ({hint}): max_tokens rejected"
        )
        if cap > 4096:
            return httpx.Response(400, json={"error": {"message": msg}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_openai_sse([_openai_chunk({"content": "ok"}, "stop")]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        entry = ProviderEntry(
            name="oai",
            protocol="openai",
            base_url="https://oai.example.com/v1",
            api_key_env="TEST_KEY",
        )
        model = ModelEntry(
            alias="m", provider="oai", model_id="m", context_window=128_000
        )
        backend = _default_provider_factory(entry, model, "k")
        assert isinstance(backend, OpenAIProvider)
        backend._clients._external = client
        router = RoutingModelProvider(
            models={"m": model},
            backends={"m": backend},
            providers={"oai": entry},
            model_alias="m",
        )
        try:
            if explicit_msg:
                res = await router.complete(
                    _text_request(), attempt=1, cancel=asyncio.Event()
                )
                assert res.content == "ok"
            else:
                with pytest.raises(ProviderError):
                    await router.complete(
                        _text_request(), attempt=1, cancel=asyncio.Event()
                    )
            assert router._graph.learned_output_limits == {}
        finally:
            await router.close()
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)
