"""Stage 3 regression tests: ChatGPT plan wire constraints, revocation, and resilience."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from nextloop import CandidateRequest, Message, ProviderError

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
)
from nika.model_catalog import CatalogProviderEntry, ModelCatalogStore
from nika.models.chatgpt_auth import (
    JWKS_URL,
    OPENAI_ISSUER,
    PLAN_USAGE_SCOPE,
    TOKEN_URL,
    ChatGPTAuthStore,
    ChatGPTCredentials,
    ChatGPTLoginManager,
)
from nika.models.models import RoutingModelProvider

FORBIDDEN_WIRE_KEYS = (
    "max_output_tokens",
    "temperature",
    "top_p",
    "top_logprobs",
    "truncation",
    "metadata",
    "user",
    "background",
    "conversation",
    "max_tool_calls",
    "moderation",
    "multi_agent",
    "prompt",
    "prompt_cache_retention",
    "safety_identifier",
    "previous_response_id",
)

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks() -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_RSA_KEY.public_key()))
    pub.update({"kid": "k_s3", "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _id_token(
    *, sub: str = "user-subject-1", nonce: str = "", aud: str = "oaiapp_issued_1"
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": OPENAI_ISSUER,
        "aud": aud,
        "sub": sub,
        "email": "boss@example.com",
        "iat": now,
        "exp": now + 3600,
    }
    if nonce:
        claims["nonce"] = nonce
    return jwt.encode(claims, _RSA_KEY, algorithm="RS256", headers={"kid": "k_s3"})


def _factory(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., httpx.AsyncClient]:
    def _make(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return _make


def _creds(
    *,
    access: str = "acc_old",
    refresh: str = "ref_old",
    expires_at: float | None = None,
) -> ChatGPTCredentials:
    return ChatGPTCredentials(
        email="boss@example.com",
        subject="user-subject-1",
        issuer=OPENAI_ISSUER,
        client_id="oaiapp_issued_1",
        id_token=_id_token(),
        access_token=access,
        refresh_token=refresh,
        scopes=("openid", PLAN_USAGE_SCOPE),
        expires_at=time.time() + 3600 if expires_at is None else expires_at,
        saved_at=time.time(),
    )


def _sse_ok(text: str = "ok") -> bytes:
    frames = [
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
        f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in frames
    ).encode()


def _router(
    tmp_path: Path,
    store: ChatGPTAuthStore,
    *,
    vision: bool = False,
) -> RoutingModelProvider:
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "n.db",
            memory_dir=tmp_path / "mem",
            extensions_dir=tmp_path / "ext",
            attachments_dir=tmp_path / "att",
            logs_dir=tmp_path / "logs",
        ),
        providers={
            "chatgpt": ProviderEntry(
                name="chatgpt",
                protocol="openai-responses",
                base_url="https://api.openai.com/v1",
                api_key_env="",
                auth="chatgpt",
                parameters={
                    "temperature": 0.2,
                    "top_p": 0.9,
                    "metadata": {"team": "nika"},
                    "reasoning": {"effort": "low"},
                },
            )
        },
        models={
            "codex": ModelEntry(
                alias="codex",
                provider="chatgpt",
                model_id="gpt-5.2-codex",
                context_window=272_000,
                max_output_tokens=8192,
                vision=vision,
            )
        },
    )
    return RoutingModelProvider.from_config(
        cfg,
        {},
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=store,
    )


async def test_text_and_vision_wire_body_obeys_chatgpt_plan_limits(
    tmp_path: Path,
) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=_sse_ok(),
            headers={"Content-Type": "text/event-stream"},
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())

    for vision in (False, True):
        bodies.clear()
        router = _router(tmp_path, store, vision=vision)
        injected = {
            key: ("auto" if key in ("truncation", "user", "conversation") else 1)
            for key in FORBIDDEN_WIRE_KEYS
        }
        tuned = router.with_parameters(injected)
        user_text = "describe"
        if vision:
            user_text += (
                "\n[Attachments]\n- image:shot.png (shot.png, image/png, "
                f"path={img})"
            )
        req = CandidateRequest(
            session_id="s_wire",
            turn=1,
            step=1,
            messages=(
                Message(role="system", content="You are Nika."),
                Message(role="user", content=user_text),
            ),
            tools=(),
        )
        try:
            res = await tuned.complete(req, attempt=1, cancel=asyncio.Event())
            assert res.content == "ok"
        finally:
            await tuned.close_overlays()
            await router.close()
        assert len(bodies) == 1, f"vision={vision} bodies={bodies}"
        body = bodies[0]
        assert "You are Nika." in str(body.get("instructions", ""))
        assert all(
            item.get("role") != "system" for item in body["input"]
        ), f"system leaked into input: {body['input']}"
        for key in FORBIDDEN_WIRE_KEYS:
            assert key not in body, f"forbidden key {key} in body"
        assert body["store"] is False
        assert body["stream"] is True
        assert body["prompt_cache_key"] == "nika:s_wire"
        if vision:
            parts = body["input"][-1]["content"]
            assert any(p.get("type") == "input_image" for p in parts)


async def test_400_unsupported_capability_keeps_param_and_degrades(
    tmp_path: Path,
) -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if "reasoning" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "subscription_sharing_unsupported_capability",
                        "param": "reasoning",
                        "message": "Unsupported parameter: reasoning",
                    }
                },
            )
        return httpx.Response(
            200,
            content=_sse_ok("degraded ok"),
            headers={"Content-Type": "text/event-stream"},
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    router = _router(tmp_path, store)
    try:
        res = await router.complete(
            CandidateRequest(
                session_id="s1",
                turn=1,
                step=1,
                messages=(Message(role="user", content="hi"),),
                tools=(),
            ),
            attempt=1,
            cancel=asyncio.Event(),
        )
        assert res.content == "degraded ok"
    finally:
        await router.close()
    assert len(calls) == 2
    assert "reasoning" in calls[0]
    assert "reasoning" not in calls[1]


async def test_logout_revokes_refresh_token_and_clears(tmp_path: Path) -> None:
    revoked: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "revocation_endpoint": (
                        "https://auth.openai.com/custom/revoke"
                    )
                },
            )
        if url == "https://auth.openai.com/custom/revoke":
            revoked.append(
                (url, dict(parse_qsl(request.content.decode("utf-8"))))
            )
            return httpx.Response(200)
        raise AssertionError(url)

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    result = await store.revoke_and_clear()
    assert result["revocation_confirmed"] is True
    assert not store.path.exists()
    assert revoked == [
        (
            "https://auth.openai.com/custom/revoke",
            {
                "token": "ref_old",
                "token_type_hint": "refresh_token",
                "client_id": "oaiapp_issued_1",
            },
        )
    ]


async def test_logout_network_error_still_clears_local(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ConnectError("offline")

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    result = await store.revoke_and_clear()
    assert result["revocation_confirmed"] is False
    assert not store.path.exists()
    assert result.get("message")


async def test_reauth_has_host_id_and_rejects_subject_mismatch(
    tmp_path: Path,
) -> None:
    sub_holder = {"sub": "different-subject"}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_new",
                    "refresh_token": "ref_new",
                    "id_token": _id_token(
                        sub=sub_holder["sub"], nonce=mgr._nonce
                    ),
                    "expires_in": 3600,
                    "scope": "openid",
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks())
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    mgr = ChatGPTLoginManager(store)
    url = mgr.build_authorize_url(
        redirect_uri="http://127.0.0.1:1455/auth/callback",
        state="s",
        nonce="n",
        code_challenge="c",
    )
    q = dict(parse_qsl(urlsplit(url).query))
    assert q["ext_agent_host_id"].startswith("urn:uuid:")

    await mgr.start(preferred_port=0)
    try:
        state = dict(parse_qsl(urlsplit(mgr._authorize_url).query))["state"]
        res = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=ok&state={state}"
            "&client_id=oaiapp_issued_1"
        )
        assert res["ok"] is False
        saved = store.load()
        assert saved is not None
        assert saved.access_token == "acc_old", "must not overwrite account"

        sub_holder["sub"] = "user-subject-1"
        await mgr.start(preferred_port=0)
        state2 = dict(parse_qsl(urlsplit(mgr._authorize_url).query))["state"]
        res2 = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=ok&state={state2}"
            "&client_id=oaiapp_issued_1"
        )
        assert res2["ok"] is True
        assert store.load().access_token == "acc_new"  # type: ignore[union-attr]
    finally:
        await mgr.cancel()


async def test_loopback_bad_state_returns_400_without_killing_login(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_new",
                    "refresh_token": "ref_new",
                    "id_token": _id_token(nonce=mgr._nonce),
                    "expires_in": 3600,
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks())
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    mgr = ChatGPTLoginManager(store)
    await mgr.start(preferred_port=0)
    try:
        async with httpx.AsyncClient() as browser:
            r1 = await browser.get(
                f"{mgr._redirect_uri}?error=access_denied"
            )
            r2 = await browser.get(
                f"{mgr._redirect_uri}?code=bad&state=wrong"
            )
            assert r1.status_code == 400
            assert r2.status_code == 400
            assert mgr.snapshot()["status"] == "waiting"
            good_state = mgr._state
            r3 = await browser.get(
                f"{mgr._redirect_uri}?code=good&state={good_state}"
                "&client_id=oaiapp_issued_1"
            )
            assert r3.status_code == 200
        done = await asyncio.shield(mgr._done_future)  # type: ignore[arg-type]
        assert done["ok"] is True
    finally:
        await mgr.cancel()


async def test_responses_401_refreshes_and_retries_once(tmp_path: Path) -> None:
    seen_auth: list[str] = []
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if str(request.url) == TOKEN_URL:
            refresh_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_refreshed",
                    "refresh_token": "ref_rotated",
                    "expires_in": 3600,
                },
            )
        if request.url.path == "/v1/responses":
            auth = request.headers.get("Authorization", "")
            seen_auth.append(auth)
            if auth == "Bearer acc_old":
                return httpx.Response(
                    401, json={"error": {"code": "invalid_token"}}
                )
            return httpx.Response(
                200,
                content=_sse_ok("after refresh"),
                headers={"Content-Type": "text/event-stream"},
            )
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() + 3600))
    router = _router(tmp_path, store)
    try:
        res = await router.complete(
            CandidateRequest(
                session_id="s1",
                turn=1,
                step=1,
                messages=(Message(role="user", content="hi"),),
                tools=(),
            ),
            attempt=1,
            cancel=asyncio.Event(),
        )
        assert res.content == "after refresh"
    finally:
        await router.close()
    assert seen_auth == ["Bearer acc_old", "Bearer acc_refreshed"]
    assert refresh_calls == 1


@pytest.mark.parametrize("mode", ["429", "500", "network"])
async def test_refresh_transient_errors_are_retryable(
    tmp_path: Path, mode: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "network":
            raise httpx.ConnectError("connection reset")
        return httpx.Response(
            int(mode), json={"error": {"message": "temporary"}}
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() - 10))
    router = _router(tmp_path, store)
    try:
        with pytest.raises(ProviderError) as exc:
            await router.complete(
                CandidateRequest(
                    session_id="s1",
                    turn=1,
                    step=1,
                    messages=(Message(role="user", content="hi"),),
                    tools=(),
                ),
                attempt=1,
                cancel=asyncio.Event(),
            )
        assert exc.value.retryable is True
    finally:
        await router.close()


async def test_vision_stream_tool_args_count_as_partial_output(
    tmp_path: Path,
) -> None:
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    partial = (
        b'event: response.output_item.added\n'
        b'data: {"output_index":0,"item":{"type":"function_call","call_id":"c1","name":"bash"}}\n\n'
        b'event: response.function_call_arguments.delta\n'
        b'data: {"output_index":0,"call_id":"c1","delta":"{\\"command\\":"}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=partial,
            headers={"Content-Type": "text/event-stream"},
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    router = _router(tmp_path, store, vision=True)
    try:
        with pytest.raises(ProviderError) as exc:
            await router.complete(
                CandidateRequest(
                    session_id="s1",
                    turn=1,
                    step=1,
                    messages=(
                        Message(
                            role="user",
                            content=(
                                "[Attachments]\n"
                                f"- image:pic.png (pic.png, image/png, path={img})"
                            ),
                        ),
                    ),
                    tools=(),
                ),
                attempt=1,
                cancel=asyncio.Event(),
            )
        assert exc.value.partial_output is True
    finally:
        await router.close()


async def test_http_logout_reports_unconfirmed_revocation(
    tmp_path: Path,
) -> None:
    from typing import cast

    from nika.im.feishu import FeishuAdapter
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/openid-configuration"):
            return httpx.Response(503)
        return httpx.Response(503, json={"error": "unavailable"})

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    router = _router(tmp_path, store)
    auth = SingleUserAuth.from_plaintext("secret-pass")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=cast(FeishuAdapter, None),
            auth=auth,
            model_router=lambda: router,
            home_dir=tmp_path,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "secret-pass").token
            )
            resp = await client.post("/api/auth/chatgpt/logout")
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            assert data["connected"] is False
            assert data["revocation_confirmed"] is False
            assert "ChatGPT" in data["message"]
            assert not store.path.exists()
    finally:
        await router.close()


def test_catalog_provider_nested_parameters_roundtrip(tmp_path: Path) -> None:
    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    store.upsert_provider(
        CatalogProviderEntry(
            name="custom",
            protocol="openai-responses",
            base_url="https://gw.example.com/v1",
            parameters={
                "store": False,
                "reasoning": {"effort": "medium", "summary": "concise"},
                "include": ["reasoning.encrypted_content"],
            },
        )
    )
    loaded = store.load().providers["custom"]
    assert isinstance(loaded.parameters, dict)
    assert loaded.parameters["reasoning"] == {
        "effort": "medium",
        "summary": "concise",
    }
    assert loaded.parameters["include"] == ["reasoning.encrypted_content"]
