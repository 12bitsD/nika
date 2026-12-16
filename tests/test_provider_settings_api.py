"""Provider overlay CRUD, secrets.env persistence, and model settings APIs."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from nextloop import FinishReason, ModelResponse, ModelUsage

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
    SpecialistRouteConfig,
    load_nika_config,
    load_secrets_env,
    upsert_secret_env,
)
from nika.im.feishu import FeishuAdapter
from nika.model_catalog import ModelCatalogStore
from nika.model_routes import ModelRouteStore
from nika.models.chatgpt_auth import (
    JWKS_URL,
    OPENAI_ISSUER,
    TOKEN_URL,
    ChatGPTAuthStore,
    ChatGPTCredentials,
)
from nika.models.models import RoutingModelProvider
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_FAKE_API_KEY = "test-fake-provider-key-1234567890"


def _make_config(tmp_path: Path) -> NikaConfig:
    return NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        providers={
            "primary": ProviderEntry(
                name="primary",
                protocol="openai",
                base_url="https://gw.example.com/v1",
                api_key_env="PRIMARY_TEST_KEY",
            )
        },
        models={
            "fast": ModelEntry(
                alias="fast",
                provider="primary",
                model_id="gpt-4.1-mini",
                context_window=128_000,
            )
        },
        specialists={"main": SpecialistRouteConfig(name="main", model="fast")},
    )


class _StaticBackend:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    async def complete(
        self, request: Any, *, attempt: int, cancel: Any
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(
            content="ok",
            finish_reason=FinishReason.STOP,
            usage=ModelUsage(input_tokens=4, output_tokens=1),
        )

    async def close(self) -> None:
        return None


def test_upsert_secret_env_preserves_lines_and_permissions(
    tmp_path: Path,
) -> None:
    secrets = tmp_path / "secrets.env"
    secrets.write_text(
        "# keep comment\nOTHER_KEY=keep-me\nPRIMARY_TEST_KEY=old\n",
        encoding="utf-8",
    )
    upsert_secret_env(secrets, "PRIMARY_TEST_KEY", _FAKE_API_KEY)
    upsert_secret_env(secrets, "NEW_KEY", "another-value")
    text = secrets.read_text(encoding="utf-8")
    assert "# keep comment" in text
    assert "OTHER_KEY=keep-me" in text
    assert text.count("PRIMARY_TEST_KEY=") == 1
    loaded = load_secrets_env(secrets)
    assert loaded["PRIMARY_TEST_KEY"] == _FAKE_API_KEY
    assert loaded["NEW_KEY"] == "another-value"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600

    link = tmp_path / "linked.env"
    link.symlink_to(secrets)
    try:
        upsert_secret_env(link, "X", "y")
    except PermissionError:
        pass
    else:
        raise AssertionError("expected symlink refusal")


def _build_overlay_router(tmp_path: Path) -> RoutingModelProvider:
    (tmp_path / "config.toml").write_text(
        "[providers.primary]\n"
        'protocol = "openai"\n'
        'base_url = "https://old.example.com/v1"\n'
        'api_key_env = "PRIMARY_TEST_KEY"\n',
        encoding="utf-8",
    )
    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    return RoutingModelProvider.from_config(
        _make_config(tmp_path),
        {"PRIMARY_TEST_KEY": "k"},
        factory=lambda p, m, k: _StaticBackend(m.model_id),
        catalog_store=store,
    )


async def test_provider_overlay_roundtrip_and_hot_apply(tmp_path: Path) -> None:
    router = _build_overlay_router(tmp_path)
    try:
        saved = await router.upsert_provider(
            "primary",
            protocol="openai-responses",
            base_url="https://new.example.com/v1",
            api_key=_FAKE_API_KEY,
            timeout_seconds=45.0,
        )
        assert saved["source"] == "overlay"
        assert saved["connected"] is True
        assert saved["has_api_key"] is True
        assert load_secrets_env(tmp_path / "secrets.env") == {
            "PRIMARY_TEST_KEY": _FAKE_API_KEY
        }
        merged = load_nika_config(tmp_path / "config.toml")
        assert merged.providers["primary"].base_url == (
            "https://new.example.com/v1"
        )
        assert merged.providers["primary"].protocol == "openai-responses"
        await router.upsert_model(
            "resp", model_id="gpt-5.2", provider="primary"
        )
        assert "resp" in router._backends
        blocked = False
        try:
            await router.remove_provider("primary")
        except ValueError as exc:
            blocked = True
            assert "仍被模型" in str(exc)
        assert blocked is True
        await router.upsert_provider(
            "other",
            protocol="openai",
            base_url="https://other.example.com/v1",
            api_key="other-key",
        )
        await router.upsert_model(
            "other_model", model_id="m", provider="other"
        )
        await router.remove_model("resp")
        await router.remove_model("fast")
        await router.remove_provider("primary")
        assert [p["name"] for p in router.list_providers()] == ["other"]
    finally:
        await router.close()


async def test_http_auth_providers_models_test_and_routes(
    tmp_path: Path,
) -> None:
    login_holder: dict[str, Any] = {}
    api_mode = "ok"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == TOKEN_URL:
            nonce = login_holder["nonce"]()
            return httpx.Response(
                200,
                json={
                    "access_token": "chatgpt-access-token",
                    "refresh_token": "chatgpt-refresh-token",
                    "id_token": _make_id_token(nonce),
                    "expires_in": 3600,
                    "scope": "openid email chatgpt.tokens.use.direct",
                },
            )
        if url == JWKS_URL:
            return httpx.Response(200, json=_jwks_payload())
        if url == "https://api.openai.com/v1/models":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "slug": "gpt-5.2-codex",
                            "display_name": "GPT-5.2 Codex",
                            "visibility": "list",
                        },
                        {
                            "slug": "internal-only",
                            "display_name": "Internal",
                            "visibility": "hidden",
                        },
                    ]
                },
            )
        if url.endswith("/responses"):
            if api_mode == "fail":
                return httpx.Response(
                    429,
                    json={
                        "error": {
                            "code": (
                                "subscription_sharing_usage_limit_exceeded"
                            )
                        }
                    },
                )
            body = _sse_completed("ok")
            return httpx.Response(
                200,
                content=body,
                headers={"Content-Type": "text/event-stream"},
            )
        if url == "https://gw.example.com/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "gpt-4.1-mini"}]}
            )
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "revocation_endpoint": (
                        "https://auth.openai.com/api/accounts/oauth/revoke"
                    )
                },
            )
        if url == "https://auth.openai.com/api/accounts/oauth/revoke":
            return httpx.Response(200)
        raise AssertionError(f"unexpected request: {url}")

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    cfg = _make_config(tmp_path)
    store = ChatGPTAuthStore(tmp_path, client_factory=_factory)
    router = RoutingModelProvider.from_config(
        cfg,
        {"PRIMARY_TEST_KEY": "primary-secret-value"},
        factory=lambda p, m, k: (
            _StaticBackend(m.model_id)
            if p.auth != "chatgpt"
            else _default_chatgpt_backend(p, m, store)
        ),
        route_store=ModelRouteStore(tmp_path / "model_routes.toml"),
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=store,
    )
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
            for path in (
                "/api/auth/chatgpt",
                "/api/providers",
                "/api/models/routes",
                "/api/models/remote?provider=chatgpt",
            ):
                assert (await client.get(path)).status_code == 401

            tok = auth.login("127.0.0.1", "secret-pass").token
            client.cookies.set("nika_session", tok)

            st = (await client.get("/api/auth/chatgpt")).json()
            assert st["ok"] is True
            assert st["connected"] is False
            assert st["login_status"] == "idle"

            # Remote models via provider=chatgpt require login first.
            r_pre = await client.get("/api/models/remote?provider=chatgpt")
            assert r_pre.status_code == 401

            login_resp = await client.post(
                "/api/auth/chatgpt/login", json={"force_consent": True}
            )
            assert login_resp.status_code == 200
            login_data = login_resp.json()
            assert "prompt=consent" in login_data["authorize_url"]
            q = dict(parse_qsl(urlsplit(login_data["authorize_url"]).query))
            waiting = (
                await client.get("/api/auth/chatgpt/login/status")
            ).json()
            assert waiting["status"] == "waiting"

            login_holder["nonce"] = lambda: q["nonce"]
            done = await client.post(
                "/api/auth/chatgpt/login/complete",
                json={
                    "callback_url": (
                        f"{login_data['redirect_uri']}?code=abc"
                        f"&state={q['state']}&client_id=oaiapp_test_1"
                    )
                },
            )
            assert done.status_code == 200
            assert done.json()["ok"] is True
            assert done.json()["plan_usage_enabled"] is True

            st2 = (await client.get("/api/auth/chatgpt")).json()
            assert st2["connected"] is True
            assert st2["email"] == "boss@example.com"
            assert st2["plan_usage_enabled"] is True
            assert "chatgpt-access-token" not in json.dumps(st2)

            provs = (await client.get("/api/providers")).json()
            by_name = {p["name"]: p for p in provs}
            assert by_name["chatgpt"]["auth_mode"] == "chatgpt"
            assert by_name["chatgpt"]["connected"] is True
            assert by_name["primary"]["source"] == "config"
            assert _FAKE_API_KEY not in json.dumps(provs)

            remote = await client.get("/api/models/remote?provider=chatgpt")
            assert remote.status_code == 200
            rdata = remote.json()
            assert rdata["models"] == ["gpt-5.2-codex"]
            assert rdata["details"][0]["context_window"] == 272_000

            put_model = await client.put(
                "/api/models/codex",
                json={
                    "model_id": "gpt-5.2-codex",
                    "provider": "chatgpt",
                    "context_window": 272_000,
                    "vision": True,
                },
            )
            assert put_model.status_code == 200

            probe = await client.post(
                "/api/models/test", json={"alias": "codex"}
            )
            assert probe.status_code == 200
            assert probe.json()["ok"] is True
            assert probe.json()["latency_ms"] >= 1

            api_mode = "fail"
            bad_probe = await client.post(
                "/api/models/test", json={"alias": "codex"}
            )
            assert bad_probe.json()["ok"] is False
            assert "用量" in bad_probe.json()["error"]
            api_mode = "ok"

            # Provider CRUD for API-key connections.
            created = await client.put(
                "/api/providers/custom_gw",
                json={
                    "protocol": "openai",
                    "base_url": "https://custom.example.com/v1",
                    "api_key": _FAKE_API_KEY,
                },
            )
            assert created.status_code == 200
            assert created.json()["saved"]["source"] == "overlay"
            assert _FAKE_API_KEY not in created.text
            assert (tmp_path / "secrets.env").is_file()

            still_used = await client.delete("/api/providers/chatgpt")
            assert still_used.status_code == 400
            cfg_prov = await client.delete("/api/providers/primary")
            assert cfg_prov.status_code == 400
            deleted = await client.delete("/api/providers/custom_gw")
            assert deleted.status_code == 200

            # Specialist model routes.
            routes = (await client.get("/api/models/routes")).json()["routes"]
            roles = {r["specialist"] for r in routes}
            assert {
                "main",
                "coder",
                "eval",
                "doc_research",
                "top_talent",
                "dreaming",
            } <= roles
            set_r = await client.post(
                "/api/models/routes",
                json={"specialist": "coder", "alias": "codex"},
            )
            assert set_r.status_code == 200
            coder_route = next(
                r
                for r in set_r.json()["routes"]
                if r["specialist"] == "coder"
            )
            assert coder_route["alias"] == "codex"
            assert coder_route["effective_alias"] == "codex"
            assert ModelRouteStore(tmp_path / "model_routes.toml").get(
                "coder"
            ) == "codex"
            reset_r = await client.post(
                "/api/models/routes",
                json={"specialist": "coder", "alias": "default"},
            )
            assert reset_r.status_code == 200

            await client.post("/api/auth/chatgpt/login", json={})
            cancelled = await client.post("/api/auth/chatgpt/login/cancel")
            assert cancelled.json()["status"] == "idle"

            out = await client.post("/api/auth/chatgpt/logout")
            assert out.status_code == 200
            assert out.json()["revocation_confirmed"] is True
            assert not (tmp_path / "chatgpt_auth.json").exists()
            st3 = (await client.get("/api/auth/chatgpt")).json()
            assert st3["connected"] is False
    finally:
        await router.close()


def _make_id_token(nonce: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": OPENAI_ISSUER,
            "aud": "oaiapp_test_1",
            "sub": "u1",
            "email": "boss@example.com",
            "iat": now,
            "exp": now + 3600,
            "nonce": nonce,
        },
        _RSA_KEY,
        algorithm="RS256",
        headers={"kid": "k_api"},
    )


def _jwks_payload() -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_RSA_KEY.public_key()))
    pub.update({"kid": "k_api", "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _sse_completed(text: str) -> bytes:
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


def _default_chatgpt_backend(
    p: ProviderEntry, m: ModelEntry, store: ChatGPTAuthStore
) -> Any:
    from nika.models.models import _default_provider_factory

    return _default_provider_factory(p, m, "placeholder", auth_store=store)


async def test_loopback_login_status_syncs_chatgpt_provider(
    tmp_path: Path,
) -> None:
    login_holder: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "loopback-access",
                    "refresh_token": "loopback-refresh",
                    "id_token": _make_id_token(login_holder["nonce"]()),
                    "expires_in": 3600,
                    "scope": "openid chatgpt.tokens.use.direct",
                },
            )
        if url == JWKS_URL:
            return httpx.Response(200, json=_jwks_payload())
        raise AssertionError(url)

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    router = RoutingModelProvider.from_config(
        _make_config(tmp_path),
        {"PRIMARY_TEST_KEY": "k"},
        factory=lambda p, m, k: _StaticBackend(m.model_id),
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=ChatGPTAuthStore(tmp_path, client_factory=_factory),
    )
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
            started = (
                await client.post("/api/auth/chatgpt/login", json={})
            ).json()
            q = dict(parse_qsl(urlsplit(started["authorize_url"]).query))
            login_holder["nonce"] = lambda: q["nonce"]
            async with httpx.AsyncClient() as browser:
                cb = await browser.get(
                    f"{started['redirect_uri']}?code=cbcode"
                    f"&state={q['state']}&client_id=oaiapp_test_1"
                )
            assert cb.status_code == 200
            snap = (
                await client.get("/api/auth/chatgpt/login/status")
            ).json()
            assert snap["status"] == "connected"
            provs = (await client.get("/api/providers")).json()
            chatgpt = next(p for p in provs if p["name"] == "chatgpt")
            assert chatgpt["auth_mode"] == "chatgpt"
            assert chatgpt["connected"] is True
    finally:
        await router.chatgpt_login_manager().cancel()
        await router.close()


def test_saved_chatgpt_creds_helper(tmp_path: Path) -> None:
    store = ChatGPTAuthStore(tmp_path)
    store.save(
        ChatGPTCredentials(
            email="a@b.c",
            client_id="oaiapp_x",
            access_token="tok",
            refresh_token="ref",
            scopes=("openid",),
            expires_at=time.time() + 100,
        )
    )
    loaded = store.load()
    assert loaded is not None
    assert loaded.plan_usage_enabled is False
