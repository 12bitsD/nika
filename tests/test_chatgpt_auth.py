"""Sign in with ChatGPT OAuth, token rotation, and Responses wiring tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import multiprocessing
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from nextloop import CandidateRequest, FinishReason, Message

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
)
from nika.model_catalog import ModelCatalogStore
from nika.models.chatgpt_auth import (
    AUTHORIZE_URL,
    CODEX_DEFAULT_CONTEXT_WINDOW,
    JWKS_URL,
    OPENAI_ISSUER,
    PLAN_USAGE_SCOPE,
    TOKEN_URL,
    ChatGPTAuthError,
    ChatGPTAuthStore,
    ChatGPTCredentials,
    ChatGPTLoginManager,
    ChatGPTResponsesProvider,
    _CrossProcessLock,
    fetch_chatgpt_models,
    parse_chatgpt_models,
    translate_chatgpt_error,
)
from nika.models.models import RoutingModelProvider, VisionModelProvider

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(key: rsa.RSAPrivateKey, kid: str = "k_test") -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    pub.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _id_token(
    key: rsa.RSAPrivateKey = _RSA_KEY,
    *,
    aud: str = "oaiapp_issued_1",
    iss: str = OPENAI_ISSUER,
    nonce: str = "",
    exp_delta: int = 3600,
    kid: str = "k_test",
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "sub": "user-subject-1",
        "email": "boss@example.com",
        "iat": now,
        "exp": now + exp_delta,
    }
    if nonce:
        claims["nonce"] = nonce
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def _sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return "".join(
        f"event: {ev}\ndata: {json.dumps(data)}\n\n" for ev, data in events
    ).encode()


def _creds(
    *,
    access: str = "acc_initial",
    refresh: str = "ref_initial",
    expires_at: float | None = None,
    scopes: tuple[str, ...] = ("openid", PLAN_USAGE_SCOPE),
) -> ChatGPTCredentials:
    now = time.time()
    return ChatGPTCredentials(
        email="boss@example.com",
        subject="user-subject-1",
        issuer=OPENAI_ISSUER,
        client_id="oaiapp_issued_1",
        id_token=_id_token(),
        access_token=access,
        refresh_token=refresh,
        scopes=scopes,
        expires_at=now + 3600 if expires_at is None else expires_at,
        saved_at=now,
    )


def _mock_factory(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., httpx.AsyncClient]:
    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return _factory


def test_authorize_url_pkce_and_dynamic_registration(tmp_path: Path) -> None:
    store = ChatGPTAuthStore(tmp_path)
    mgr = ChatGPTLoginManager(store)
    verifier, challenge = "v" * 64, ""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    url = mgr.build_authorize_url(
        redirect_uri="http://127.0.0.1:1455/auth/callback",
        state="s" * 32,
        nonce="n" * 32,
        code_challenge=challenge,
    )
    parsed = urlsplit(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == AUTHORIZE_URL
    q = dict(parse_qsl(parsed.query))
    assert q["client_id"] == "dynamic_agent_client"
    assert q["agent_name_hint"] == "Nika"
    assert q["ext_agent_host_id"].startswith("urn:uuid:")
    assert q["response_type"] == "code"
    assert q["redirect_uri"] == "http://127.0.0.1:1455/auth/callback"
    assert q["scope"] == (
        "openid profile email offline_access resource.invoke "
        "chatgpt.tokens.use.direct"
    )
    assert q["resource"] == "https://api.openai.com/v1"
    assert q["state"] == "s" * 32
    assert q["nonce"] == "n" * 32
    assert q["code_challenge_method"] == "S256"
    assert q["code_challenge"] == challenge
    assert "prompt" not in q
    # Host id is stable across calls.
    url2 = mgr.build_authorize_url(
        redirect_uri="http://127.0.0.1:1455/auth/callback",
        state="s" * 32,
        nonce="n" * 32,
        code_challenge=challenge,
    )
    assert (
        dict(parse_qsl(urlsplit(url2).query))["ext_agent_host_id"]
        == q["ext_agent_host_id"]
    )


def test_authorize_url_reauth_and_force_consent(tmp_path: Path) -> None:
    store = ChatGPTAuthStore(tmp_path)
    store.save(_creds())
    mgr = ChatGPTLoginManager(store)
    url = mgr.build_authorize_url(
        redirect_uri="http://127.0.0.1:1455/auth/callback",
        state="s",
        nonce="n",
        code_challenge="c",
        force_consent=True,
    )
    q = dict(parse_qsl(urlsplit(url).query))
    assert q["client_id"] == "oaiapp_issued_1"
    assert q["id_token_hint"]
    assert q["login_hint"] == "boss@example.com"
    assert q["prompt"] == "consent"
    assert "agent_name_hint" not in q
    assert q["ext_agent_host_id"].startswith("urn:uuid:")


async def test_loopback_login_exchange_and_jwt_verification(
    tmp_path: Path,
) -> None:
    token_forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            form = dict(parse_qsl(request.content.decode("utf-8")))
            token_forms.append(form)
            mgr = holder["mgr"]
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_live",
                    "refresh_token": "ref_live",
                    "id_token": _id_token(nonce=mgr._nonce),
                    "expires_in": 3600,
                    "scope": (
                        "openid profile email offline_access "
                        "resource.invoke chatgpt.tokens.use.direct"
                    ),
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks(_RSA_KEY))
        raise AssertionError(f"unexpected URL {request.url}")

    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    mgr = ChatGPTLoginManager(store)
    holder = {"mgr": mgr}
    started = await mgr.start(preferred_port=0)
    try:
        assert started["redirect_uri"].startswith("http://127.0.0.1:")
        assert started["redirect_uri"].endswith("/auth/callback")
        q = dict(parse_qsl(urlsplit(started["authorize_url"]).query))
        port = int(urlsplit(started["redirect_uri"]).port or 0)
        assert port > 0
        cb_url = (
            f"{started['redirect_uri']}?code=auth_code_1"
            f"&state={q['state']}&client_id=oaiapp_issued_1"
        )
        async with httpx.AsyncClient() as browser:
            resp = await browser.get(cb_url)
        assert resp.status_code == 200
        done = await asyncio.shield(mgr._done_future)  # type: ignore[arg-type]
        assert done["ok"] is True
        assert done["plan_usage_enabled"] is True
        assert mgr.snapshot()["status"] == "connected"
    finally:
        await mgr.cancel()

    assert len(token_forms) == 1
    form = token_forms[0]
    assert form["grant_type"] == "authorization_code"
    assert form["client_id"] == "oaiapp_issued_1"
    assert form["code"] == "auth_code_1"
    assert form["code_verifier"] == mgr._verifier
    assert form["redirect_uri"] == started["redirect_uri"]
    assert form["resource"] == "https://api.openai.com/v1"
    saved = store.load()
    assert saved is not None
    assert saved.email == "boss@example.com"
    assert saved.client_id == "oaiapp_issued_1"
    assert saved.plan_usage_enabled is True
    assert (tmp_path / "chatgpt_auth.json").stat().st_mode & 0o777 == 0o600


async def test_callback_port_fallback_and_pasted_url(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_live",
                    "refresh_token": "ref_live",
                    "id_token": _id_token(nonce=mgr._nonce),
                    "expires_in": 3600,
                    "scope": "openid email",
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks(_RSA_KEY))
        raise AssertionError(str(request.url))

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = int(blocker.getsockname()[1])
    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    mgr = ChatGPTLoginManager(store)
    try:
        started = await mgr.start(preferred_port=busy_port)
        used_port = int(urlsplit(started["redirect_uri"]).port or 0)
        assert used_port != busy_port
        with pytest.raises(ChatGPTAuthError) as bad_state:
            await mgr.complete_callback_url(
                f"{started['redirect_uri']}?code=x&state=wrong"
            )
        assert bad_state.value.code == "state_mismatch"
        assert mgr.snapshot()["status"] == "waiting"
        assert store.load() is None

        q2 = dict(parse_qsl(urlsplit(started["authorize_url"]).query))
        good = await mgr.complete_callback_url(
            f"{started['redirect_uri']}?code=ok&state={q2['state']}"
            "&client_id=oaiapp_issued_1"
        )
        assert good["ok"] is True
        assert good["plan_usage_enabled"] is False
        saved = store.load()
        assert saved is not None
        assert saved.plan_usage_enabled is False
    finally:
        blocker.close()
        await mgr.cancel()


async def test_access_denied_and_cancel(tmp_path: Path) -> None:
    store = ChatGPTAuthStore(tmp_path)
    mgr = ChatGPTLoginManager(store)
    started = await mgr.start(preferred_port=0)
    q = dict(parse_qsl(urlsplit(started["authorize_url"]).query))
    res = await mgr.complete_callback_url(
        f"{started['redirect_uri']}?error=access_denied&state={q['state']}"
    )
    assert res["ok"] is False
    assert "取消" in res["error"]
    await mgr.start(preferred_port=0)
    assert mgr.snapshot()["status"] == "waiting"
    await mgr.cancel()
    assert mgr.snapshot()["status"] == "idle"


@pytest.mark.parametrize(
    ("aud", "iss", "nonce", "exp_delta", "wrong_key"),
    [
        ("oaiapp_other", OPENAI_ISSUER, "expected_nonce", 3600, False),
        ("oaiapp_issued_1", "https://evil.example.com", "expected_nonce", 3600, False),
        ("oaiapp_issued_1", OPENAI_ISSUER, "wrong_nonce", 3600, False),
        ("oaiapp_issued_1", OPENAI_ISSUER, "expected_nonce", -60, False),
        ("oaiapp_issued_1", OPENAI_ISSUER, "expected_nonce", 3600, True),
    ],
)
async def test_id_token_validation_rejects_tampered_claims(
    tmp_path: Path,
    aud: str,
    iss: str,
    nonce: str,
    exp_delta: int,
    wrong_key: bool,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == JWKS_URL
        return httpx.Response(200, json=_jwks(_RSA_KEY))

    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    signing_key = _OTHER_KEY if wrong_key else _RSA_KEY
    token = _id_token(
        signing_key,
        aud=aud,
        iss=iss,
        nonce=nonce,
        exp_delta=exp_delta,
    )
    with pytest.raises(ChatGPTAuthError):
        await store.verify_id_token(
            token, audience="oaiapp_issued_1", nonce="expected_nonce"
        )


async def test_rolling_refresh_and_concurrent_single_flight(
    tmp_path: Path,
) -> None:
    refresh_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_URL
        refresh_calls.append(
            dict(parse_qsl(request.content.decode("utf-8")))
        )
        return httpx.Response(
            200,
            json={
                "access_token": "acc_rotated",
                "refresh_token": "ref_rotated",
                "expires_in": 3600,
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    store.save(_creds(expires_at=time.time() + 30))
    other_store = ChatGPTAuthStore(
        tmp_path, client_factory=_mock_factory(handler)
    )
    tokens = await asyncio.gather(
        store.get_valid_access_token(),
        other_store.get_valid_access_token(),
        store.get_valid_access_token(),
    )
    assert list(tokens) == ["acc_rotated"] * 3
    assert len(refresh_calls) == 1
    form = refresh_calls[0]
    assert form["grant_type"] == "refresh_token"
    assert form["client_id"] == "oaiapp_issued_1"
    assert form["refresh_token"] == "ref_initial"
    assert form["resource"] == "https://api.openai.com/v1"
    assert "scope" not in form
    disk = store.load()
    assert disk is not None
    assert disk.refresh_token == "ref_rotated"
    assert disk.access_token == "acc_rotated"


def _rotate_inside_lock(
    lock_path: str, auth_path: str, ready: Any
) -> None:
    lock = _CrossProcessLock(Path(lock_path))
    lock.acquire()
    try:
        rotated = _creds(
            access="acc_from_other_process",
            refresh="ref_from_other_process",
            expires_at=time.time() + 3600,
        )
        Path(auth_path).write_text(
            json.dumps(rotated.to_dict()), encoding="utf-8"
        )
        ready.set()
        time.sleep(0.15)
    finally:
        lock.release()


async def test_cross_process_lock_adopts_rotated_refresh_token(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(
            f"must not replay stale refresh token: {request.url}"
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    store.save(_creds(expires_at=time.time() + 10))
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_rotate_inside_lock,
        args=(str(store.path.with_suffix(".lock")), str(store.path), ready),
    )
    proc.start()
    try:
        await asyncio.to_thread(ready.wait, 5.0)
        token = await store.get_valid_access_token()
        assert token == "acc_from_other_process"
    finally:
        proc.join(timeout=5)
        if proc.is_alive():
            proc.terminate()
    assert store.load() is not None
    assert store.load().refresh_token == "ref_from_other_process"  # type: ignore[union-attr]


def test_symlink_credentials_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "chatgpt_auth.json"
    link.symlink_to(real)
    store = ChatGPTAuthStore(tmp_path)
    with pytest.raises(PermissionError):
        store.save(_creds())
    with pytest.raises(PermissionError):
        store.load()


def test_parse_chatgpt_models_visibility_and_fallback() -> None:
    items = parse_chatgpt_models(
        {
            "models": [
                {
                    "slug": "gpt-5.2-codex",
                    "display_name": "GPT-5.2 Codex",
                    "visibility": "list",
                },
                {
                    "slug": "gpt-5-hidden",
                    "display_name": "Hidden",
                    "visibility": "stealth",
                },
                {
                    "slug": "codex-big",
                    "display_name": "Codex Big",
                    "visibility": "list",
                    "context_window": 400_000,
                },
            ]
        }
    )
    assert [m.id for m in items] == ["codex-big", "gpt-5.2-codex"]
    by_id = {m.id: m for m in items}
    assert by_id["gpt-5.2-codex"].context_window == CODEX_DEFAULT_CONTEXT_WINDOW
    assert by_id["codex-big"].context_window == 400_000
    fallback = parse_chatgpt_models(
        {"data": [{"id": "codex-mini-latest"}, {"id": "gpt-5.2"}]}
    )
    assert [m.id for m in fallback] == ["codex-mini-latest", "gpt-5.2"]
    assert fallback[0].context_window == CODEX_DEFAULT_CONTEXT_WINDOW


async def test_fetch_chatgpt_models_http(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["Authorization"] == "Bearer acc_initial"
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "slug": "gpt-5.1-codex-max",
                        "display_name": "GPT-5.1 Codex Max",
                        "visibility": "list",
                    }
                ]
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    store.save(_creds())
    models = await fetch_chatgpt_models(store)
    assert len(models) == 1
    assert models[0].id == "gpt-5.1-codex-max"
    assert models[0].context_window == 272_000


def _chatgpt_config(tmp_path: Path, *, vision: bool = False) -> NikaConfig:
    return NikaConfig(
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
            )
        },
        models={
            "codex": ModelEntry(
                alias="codex",
                provider="chatgpt",
                model_id="gpt-5.2-codex",
                context_window=272_000,
                vision=vision,
            )
        },
        specialists={},
    )


async def test_chatgpt_responses_provider_streams_store_false_and_cache_key(
    tmp_path: Path,
) -> None:
    seen: list[tuple[httpx.Request, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request, body))
        return httpx.Response(
            200,
            content=_sse(
                [
                    ("response.output_text.delta", {"delta": "ok"}),
                    (
                        "response.completed",
                        {
                            "response": {
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "content": [
                                            {"type": "output_text", "text": "ok"}
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                ]
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    cfg = _chatgpt_config(tmp_path)
    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    store.save(_creds())
    router = RoutingModelProvider.from_config(
        cfg,
        {},
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=store,
    )
    try:
        assert router.has_usable_backend()
        req = CandidateRequest(
            session_id="sess_abc",
            turn=1,
            step=1,
            messages=(Message(role="user", content="hi"),),
            tools=(),
        )
        res = await router.complete(req, attempt=1, cancel=asyncio.Event())
        assert res.content == "ok"
        assert res.finish_reason == FinishReason.STOP
    finally:
        await router.close()
    assert len(seen) == 1
    request, body = seen[0]
    assert request.url.path == "/v1/responses"
    assert request.headers["Authorization"] == "Bearer acc_initial"
    assert body["store"] is False
    assert body["stream"] is True
    assert body["prompt_cache_key"] == "nika:sess_abc"


async def test_chatgpt_vision_streaming_and_subscription_errors(
    tmp_path: Path,
) -> None:
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    bodies: list[dict[str, Any]] = []
    mode = "ok"

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if mode == "limit":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": "subscription_sharing_usage_limit_exceeded",
                        "message": "limit exceeded",
                    }
                },
            )
        return httpx.Response(
            200,
            content=_sse(
                [
                    ("response.output_text.delta", {"delta": "see image"}),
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
                                                "text": "see image",
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                ]
            ),
            headers={"Content-Type": "text/event-stream"},
        )

    cfg = _chatgpt_config(tmp_path, vision=True)
    store = ChatGPTAuthStore(tmp_path, client_factory=_mock_factory(handler))
    store.save(_creds())
    router = RoutingModelProvider.from_config(
        cfg,
        {},
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=store,
    )
    backend = router._backends["codex"]
    assert isinstance(backend, VisionModelProvider)
    assert isinstance(backend._inner, ChatGPTResponsesProvider)
    req = CandidateRequest(
        session_id="sess_vis",
        turn=1,
        step=1,
        messages=(
            Message(
                role="user",
                content=(
                    "[Attachments]\n"
                    f"- image:att_1 (pic.png, image/png, path={img})"
                ),
            ),
        ),
        tools=(),
    )
    try:
        res = await router.complete(req, attempt=1, cancel=asyncio.Event())
        assert res.content == "see image"
        assert bodies[0]["stream"] is True
        assert bodies[0]["store"] is False
        assert bodies[0]["prompt_cache_key"] == "nika:sess_vis"
        parts = bodies[0]["input"][-1]["content"]
        assert any(p["type"] == "input_image" for p in parts)

        mode = "limit"
        probe = await router.test_model("codex")
        assert probe["ok"] is False
        assert "用量" in probe["error"]
    finally:
        await router.close()

    for code, status in (
        ("subscription_sharing_usage_limit_exceeded", 429),
        ("subscription_sharing_user_not_eligible", 403),
        ("subscription_sharing_unsupported_capability", 400),
    ):
        msg = translate_chatgpt_error(
            status, json.dumps({"error": {"code": code}})
        )
        assert code not in msg
        assert len(msg) > 10


async def test_assembly_chatgpt_backend_without_api_key_env(
    tmp_path: Path,
) -> None:
    from nika.config import SpecialistRouteConfig
    from nika.daemon.assembly import (
        _build_routing_provider_graph,
        _unusable_backend_reason,
    )
    from nika.storage.db import NikaLedger

    cfg = _chatgpt_config(tmp_path)
    cfg = NikaConfig(
        runtime=cfg.runtime,
        providers=cfg.providers,
        models=cfg.models,
        specialists={
            "main": SpecialistRouteConfig(name="main", model="codex")
        },
    )
    assert "ChatGPT" in _unusable_backend_reason(cfg, {})
    ChatGPTAuthStore(tmp_path).save(_creds())
    ledger = NikaLedger(str(tmp_path / "test.db"))
    try:
        router, _ = _build_routing_provider_graph(cfg, {}, ledger)
        assert router.has_usable_backend()
        await router.close()
    finally:
        await ledger.close()
