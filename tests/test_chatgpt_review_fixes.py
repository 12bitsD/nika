"""RED regression tests for the 7 review bugs + measurable I/O reductions."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, cast

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
    load_secrets_env,
)
from nika.im.feishu import FeishuAdapter
from nika.model_catalog import ModelCatalogStore
from nika.model_routes import ModelRouteStore
from nika.models.chatgpt_auth import (
    JWKS_URL,
    OPENAI_ISSUER,
    PLAN_USAGE_SCOPE,
    TOKEN_URL,
    ChatGPTAuthStore,
    ChatGPTCredentials,
)
from nika.models.models import RoutingModelProvider
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks() -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_RSA_KEY.public_key()))
    pub.update({"kid": "k_rev", "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _id_token(nonce: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": OPENAI_ISSUER,
            "aud": "oaiapp_rev",
            "sub": "u-rev",
            "email": "rev@example.com",
            "iat": now,
            "exp": now + 3600,
            "nonce": nonce,
        },
        _RSA_KEY,
        algorithm="RS256",
        headers={"kid": "k_rev"},
    )


def _make_config(tmp_path: Path) -> NikaConfig:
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
            "primary": ProviderEntry(
                name="primary",
                protocol="openai",
                base_url="https://gw.example.com/v1",
                api_key_env="PRIMARY_KEY",
            )
        },
        models={
            "fast": ModelEntry(
                alias="fast", provider="primary", model_id="gpt-4.1-mini"
            )
        },
    )


def _make_router(tmp_path: Path, store: ChatGPTAuthStore | None = None) -> RoutingModelProvider:
    return RoutingModelProvider.from_config(
        _make_config(tmp_path),
        {"PRIMARY_KEY": "k-primary"},
        route_store=ModelRouteStore(tmp_path / "model_routes.toml"),
        catalog_store=ModelCatalogStore(tmp_path / "model_catalog.toml"),
        auth_store=store or ChatGPTAuthStore(tmp_path),
    )


async def test_bug1_provider_env_key_names_do_not_collide(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    try:
        for name, key in (
            ("foo-bar", "key-dash"),
            ("foo_bar", "key-underscore"),
            ("---", "key-symbols"),
        ):
            await router.upsert_provider(
                name,
                protocol="openai",
                base_url=f"https://{name}.example.com/v1",
                api_key=key,
            )
        envs = {
            router._graph.providers[n].api_key_env
            for n in ("foo-bar", "foo_bar", "---")
        }
        assert len(envs) == 3
        secrets = load_secrets_env(tmp_path / "secrets.env")
        for name, expected in (
            ("foo-bar", "key-dash"),
            ("foo_bar", "key-underscore"),
            ("---", "key-symbols"),
        ):
            env_key = router._graph.providers[name].api_key_env
            assert secrets[env_key] == expected
            assert router._provider_and_key(name)[1] == expected
    finally:
        await router.close()


async def test_bug2_concurrent_login_start_is_single_flight(tmp_path: Path) -> None:
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "id_token": _id_token(mgr._nonce),
                    "expires_in": 3600,
                    "scope": f"openid {PLAN_USAGE_SCOPE}",
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks())
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(
        tmp_path,
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
    )
    from nika.models.chatgpt_auth import ChatGPTLoginManager

    mgr = ChatGPTLoginManager(store)
    try:
        r1, r2 = await asyncio.gather(
            mgr.start(preferred_port=0), mgr.start(preferred_port=0)
        )
        assert r1["authorize_url"] == r2["authorize_url"]
        state = mgr._state
        done = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=abc&state={state}&client_id=oaiapp_rev"
        )
        assert done["ok"] is True
        assert mgr.snapshot()["status"] == "connected"
        assert token_calls == 1
    finally:
        await mgr.cancel()


async def test_bug3_loopback_login_registers_provider_without_polling(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "id_token": _id_token(mgr._nonce),
                    "expires_in": 3600,
                    "scope": f"openid {PLAN_USAGE_SCOPE}",
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks())
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "gpt-5.2-codex"}]}
            )
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(
        tmp_path,
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
    )
    router = _make_router(tmp_path, store)
    mgr = router.chatgpt_login_manager()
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
        started = await mgr.start(preferred_port=0)
        async with httpx.AsyncClient() as browser:
            cb = await browser.get(
                f"{started['redirect_uri']}?code=ok&state={mgr._state}"
                "&client_id=oaiapp_rev"
            )
            assert cb.status_code == 200
        await asyncio.shield(mgr._done_future)  # type: ignore[arg-type]
        # User closed dialog before any /login/status poll; add model directly.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "secret-pass").token
            )
            put = await client.put(
                "/api/models/codex",
                json={
                    "model_id": "gpt-5.2-codex",
                    "provider": "chatgpt",
                    "context_window": 272000,
                },
            )
            assert put.status_code == 200, put.text

        # Also verify restart fallback: creds on disk, catalog missing provider.
        cat = tmp_path / "model_catalog.toml"
        cat.write_text(
            'default = "fast"\n\n'
            '[models."codex"]\n'
            'provider = "chatgpt"\n'
            'model_id = "gpt-5.2-codex"\n'
            "fallback = \"\"\n"
            "vision = true\n"
            "input_cost_per_1m = 0.0\n"
            "output_cost_per_1m = 0.0\n"
            "context_window = 272000\n\n"
            "[removed]\n"
            'aliases = ["fast"]\n'
            "providers = []\n",
            encoding="utf-8",
        )
        router2 = RoutingModelProvider.from_config(
            _make_config(tmp_path),
            {"PRIMARY_KEY": "k-primary"},
            catalog_store=ModelCatalogStore(cat),
            auth_store=store,
        )
        try:
            assert any(
                p["auth_mode"] == "chatgpt" for p in router2.list_providers()
            )
        finally:
            await router2.close()
    finally:
        await mgr.cancel()
        await router.close()


async def test_bug4_auth_api_uses_current_router_after_reload(
    tmp_path: Path,
) -> None:
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    home_a.mkdir()
    home_b.mkdir()
    store_a, store_b = ChatGPTAuthStore(home_a), ChatGPTAuthStore(home_b)
    router_a, router_b = _make_router(home_a, store_a), _make_router(home_b, store_b)
    current = {"router": router_a}
    auth = SingleUserAuth.from_plaintext("secret-pass")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=cast(FeishuAdapter, None),
            auth=auth,
            model_router=lambda: current["router"],
            home_dir=home_a,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "secret-pass").token
            )
            await client.post("/api/auth/chatgpt/login", json={})
            assert router_a.chatgpt_login_manager().snapshot()["status"] == "waiting"
            # Simulate SIGHUP swapping the active router.
            current["router"] = router_b
            resp = await client.post("/api/auth/chatgpt/login", json={})
            assert resp.status_code == 200
            assert router_b.chatgpt_login_manager().snapshot()["status"] == "waiting"
    finally:
        await router_a.chatgpt_login_manager().cancel()
        await router_b.chatgpt_login_manager().cancel()
        await router_a.close()
        await router_b.close()


async def test_bug5_provider_key_update_preserves_timeout_and_parameters(
    tmp_path: Path,
) -> None:
    router = _make_router(tmp_path)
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
        await router.upsert_provider(
            "custom",
            protocol="openai-responses",
            base_url="https://c.example.com/v1",
            api_key="old-key",
            timeout_seconds=42.0,
            parameters={"reasoning": {"effort": "low"}},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "secret-pass").token
            )
            resp = await client.put(
                "/api/providers/custom",
                json={
                    "protocol": "openai-responses",
                    "base_url": "https://c.example.com/v1",
                    "api_key": "new-key",
                },
            )
            assert resp.status_code == 200
        entry = router._graph.providers["custom"]
        assert entry.timeout_seconds == 42.0
        assert entry.parameters == {"reasoning": {"effort": "low"}}
    finally:
        await router.close()


async def test_bug6_oauth_login_avoids_clobbering_api_key_chatgpt_provider(
    tmp_path: Path,
) -> None:
    router = _make_router(tmp_path)
    try:
        await router.upsert_provider(
            "chatgpt",
            protocol="openai",
            base_url="https://my-gw.example.com/v1",
            api_key="user-existing-api-key",
        )
        store = router.auth_store
        store.save(
            ChatGPTCredentials(
                email="u@e.com",
                subject="u",
                client_id="oaiapp_rev",
                access_token="oauth-token",
                refresh_token="oauth-refresh",
                scopes=("openid", PLAN_USAGE_SCOPE),
                expires_at=time.time() + 3600,
                saved_at=time.time(),
            )
        )
        await router.ensure_chatgpt_provider()
        api_entry = router._graph.providers["chatgpt"]
        assert api_entry.auth == ""
        assert api_entry.base_url == "https://my-gw.example.com/v1"
        assert router._provider_and_key("chatgpt")[1] == "user-existing-api-key"
        oauth_names = [
            p["name"]
            for p in router.list_providers()
            if p["auth_mode"] == "chatgpt"
        ]
        assert oauth_names == ["chatgpt-oauth"]
        await router.upsert_model(
            "codex", model_id="gpt-5.2-codex", provider="chatgpt-oauth"
        )
        assert "codex" in router._backends
    finally:
        await router.close()


def test_bug7_remote_added_badge_is_scoped_to_selected_provider() -> None:
    out = _run_node(
        f"import {{ ModelSettingsController }} from '{_STATIC}model_settings.js';\n"
        "const api = async (url) => {\n"
        "  if (url === '/api/providers') return { ok: true, status: 200, json: async () => ([\n"
        "    { name: 'provA', protocol: 'openai', base_url: 'https://a.example.com/v1', auth_mode: 'api_key', has_api_key: true, connected: true, source: 'config', editable: true },\n"
        "    { name: 'provB', protocol: 'openai', base_url: 'https://b.example.com/v1', auth_mode: 'api_key', has_api_key: true, connected: true, source: 'config', editable: true },\n"
        "  ]) };\n"
        "  if (url.startsWith('/api/models/remote')) return { ok: true, status: 200, json: async () => ({ ok: true, models: ['gpt-4o'], details: [{ id: 'gpt-4o', display_name: 'GPT-4o', context_window: 128000, vision: true }] }) };\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true, default: '4o', models: [{ alias: '4o', model_id: 'gpt-4o', provider: 'provA', context_window: 128000, usable: true }], providers: [{ name: 'provA' }, { name: 'provB' }], routes: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.refresh();\n"
        "await ctl.selectPickerProvider('provB');\n"
        "const onB = ctl.els.remoteList.textContent;\n"
        "await ctl.selectPickerProvider('provA');\n"
        "const onA = ctl.els.remoteList.textContent;\n"
        "process.stdout.write(JSON.stringify({ onA, onB }));"
    )
    assert "已添加" not in out["onB"]
    assert "已添加" in out["onA"]


async def test_efficiency_fresh_token_hot_path_zero_disk_reads(
    tmp_path: Path, monkeypatch: Any
) -> None:
    store = ChatGPTAuthStore(tmp_path)
    store.save(
        ChatGPTCredentials(
            email="u@e.com",
            client_id="oaiapp_rev",
            access_token="fresh-tok",
            refresh_token="ref",
            expires_at=time.time() + 3600,
            saved_at=time.time(),
        )
    )
    store.load()  # warm in-memory cache
    reads = 0
    real_read = Path.read_text

    def _spy(self: Path, *a: Any, **kw: Any) -> str:
        nonlocal reads
        if self.name == "chatgpt_auth.json":
            reads += 1
        return real_read(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _spy)
    for _ in range(5):
        assert await store.get_valid_access_token() == "fresh-tok"
    assert reads == 0
    store.path.unlink()
    try:
        await store.get_valid_access_token()
        raise AssertionError("deleted credentials must not resurrect")
    except ValueError as exc:
        assert getattr(exc, "code", "") == "not_connected"


def test_efficiency_status_and_snapshot_single_load(tmp_path: Path) -> None:
    from nika.models.chatgpt_auth import ChatGPTLoginManager

    store = ChatGPTAuthStore(tmp_path)
    store.save(ChatGPTCredentials(access_token="a", expires_at=time.time() + 3600))
    mgr = ChatGPTLoginManager(store)
    loads = 0
    real_load = store.load

    def _spy() -> Any:
        nonlocal loads
        loads += 1
        return real_load()

    store.load = _spy  # type: ignore[method-assign]
    store.status()
    assert loads == 1
    loads = 0
    mgr.snapshot()
    assert loads == 1


def test_efficiency_routes_info_reads_route_file_once(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    loads = 0
    store = router._route_store
    assert store is not None
    real_load = store.all

    def _spy() -> Any:
        nonlocal loads
        loads += 1
        return real_load()

    store.all = _spy  # type: ignore[method-assign]
    info = router.routes_info(("main", "coder", "eval", "doc_research", "top_talent", "dreaming"))
    assert len(info) == 6
    assert loads == 1


def test_efficiency_frontend_open_and_quick_add_request_fanout() -> None:
    out = _run_node(
        f"import {{ ModelSettingsController }} from '{_STATIC}model_settings.js';\n"
        "const requests = [];\n"
        "const models = [];\n"
        "const api = async (url, opt = {}) => {\n"
        "  const method = opt.method || 'GET';\n"
        "  requests.push(method + ' ' + url);\n"
        "  if (method === 'PUT') {\n"
        "    const body = JSON.parse(opt.body);\n"
        "    models.push({ alias: body.model_id, model_id: body.model_id, provider: 'chatgpt', context_window: 272000, usable: true });\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt') return { ok: true, status: 200, json: async () => ({ ok: true, connected: true, email: 'u@e.com', plan_usage_enabled: true, login_status: 'idle' }) };\n"
        "  if (url === '/api/providers') return { ok: true, status: 200, json: async () => ([{ name: 'chatgpt', protocol: 'openai-responses', base_url: 'https://api.openai.com/v1', auth_mode: 'chatgpt', connected: true, source: 'overlay', editable: false }]) };\n"
        "  if (url.startsWith('/api/models/remote')) return { ok: true, status: 200, json: async () => ({ ok: true, models: ['m1', 'm2', 'm3'], details: [{ id: 'm1', display_name: 'M1', context_window: 272000 }, { id: 'm2', display_name: 'M2', context_window: 272000 }, { id: 'm3', display_name: 'M3', context_window: 272000 }] }) };\n"
        "  if (url === '/api/models/routes') return { ok: true, status: 200, json: async () => ({ ok: true, routes: [{ specialist: 'dreaming', alias: '', configured_alias: 'default', effective_alias: 'm1', model_id: 'm1' }] }) };\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true, default: models[0]?.alias || '', models: [...models], providers: [{ name: 'chatgpt', auth: 'chatgpt' }], routes: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.open();\n"
        "const openGets = requests.length;\n"
        "await ctl.openModelPicker('chatgpt');\n"
        "requests.length = 0;\n"
        "for (const d of ctl.remoteDetails) await ctl.quickAddRemote(d);\n"
        "process.stdout.write(JSON.stringify({ openGets, addRequests: requests, count: ctl.data.models.length }));"
    )
    assert out["openGets"] == 4
    assert out["count"] == 3
    assert len(out["addRequests"]) == 3
    assert all(r.startswith("PUT ") for r in out["addRequests"])
