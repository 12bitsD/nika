"""Stage 4 concurrency/cancellation hardening tests for ChatGPT OAuth."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from nextloop import CandidateRequest, Message

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
)
from nika.models import chatgpt_auth as auth_mod
from nika.models.chatgpt_auth import (
    JWKS_URL,
    OPENAI_ISSUER,
    PLAN_USAGE_SCOPE,
    TOKEN_URL,
    ChatGPTAuthError,
    ChatGPTAuthStore,
    ChatGPTCredentials,
    ChatGPTLoginManager,
    _CrossProcessLock,
)
from nika.models.models import RoutingModelProvider

_RSA_A = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_RSA_B = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    pub.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _token(
    key: rsa.RSAPrivateKey,
    *,
    kid: str,
    sub: str = "user-subject-1",
    nonce: str = "",
    aud: str = "oaiapp_issued_1",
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
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def _creds(
    *,
    access: str = "acc_0",
    refresh: str = "ref_0",
    expires_at: float | None = None,
) -> ChatGPTCredentials:
    return ChatGPTCredentials(
        email="boss@example.com",
        subject="user-subject-1",
        issuer=OPENAI_ISSUER,
        client_id="oaiapp_issued_1",
        id_token=_token(_RSA_A, kid="k_a"),
        access_token=access,
        refresh_token=refresh,
        scopes=("openid", PLAN_USAGE_SCOPE),
        expires_at=time.time() + 3600 if expires_at is None else expires_at,
        saved_at=time.time(),
    )


def _factory(handler: Any) -> Callable[..., httpx.AsyncClient]:
    def _make(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return _make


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


def _fd_open(fd: int) -> bool:
    try:
        fcntl.fcntl(fd, fcntl.F_GETFD)
        return True
    except OSError:
        return False


async def test_lock_waiter_cancellation_closes_fd_and_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "chatgpt_auth.lock"
    holder = _CrossProcessLock(lock_path, timeout_seconds=5.0)
    holder.acquire()
    entered_poll = threading.Event()
    real_sleep = time.sleep

    def _watch_sleep(seconds: float) -> None:
        entered_poll.set()
        real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", _watch_sleep)
    opened_fds: list[int] = []
    real_open = os.open

    def _track_open(path: Any, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        opened_fds.append(fd)
        return fd

    monkeypatch.setattr(os, "open", _track_open)
    store = ChatGPTAuthStore(tmp_path)
    store.save(_creds(expires_at=time.time() - 5))
    try:
        task = asyncio.create_task(store.get_valid_access_token())
        await asyncio.to_thread(entered_poll.wait, 3.0)
        assert opened_fds, "worker should have opened the lock fd"
        waiter_fd = opened_fds[-1]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not _fd_open(waiter_fd), "cancelled waiter leaked lock FD"
    finally:
        holder.release()
    # Lock must be immediately acquirable again (no orphan flock).
    again = _CrossProcessLock(lock_path, timeout_seconds=0.5)
    await asyncio.to_thread(again.acquire)
    again.release()


def test_posix_lock_timeout_closes_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "a.lock"
    holder = _CrossProcessLock(lock_path)
    holder.acquire()
    opened: list[int] = []
    real_open = os.open

    def _track(path: Any, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", _track)
    try:
        contender = _CrossProcessLock(lock_path, timeout_seconds=0.15)
        with pytest.raises(TimeoutError):
            contender.acquire()
        assert opened and not _fd_open(opened[-1])
    finally:
        holder.release()


async def test_concurrent_401_refreshes_only_once(tmp_path: Path) -> None:
    refresh_calls = 0
    old_401_count = 0
    first_refresh_done = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls, old_401_count
        if str(request.url) == TOKEN_URL:
            refresh_calls += 1
            first_refresh_done.set()
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_1",
                    "refresh_token": "ref_1",
                    "expires_in": 3600,
                },
            )
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer acc_0":
            old_401_count += 1
            if old_401_count > 1:
                # Second request's 401 arrives after request A already rotated AT.
                await asyncio.wait_for(first_refresh_done.wait(), timeout=3.0)
                await asyncio.sleep(0)
            return httpx.Response(401, json={"error": {"code": "invalid_token"}})
        assert auth == "Bearer acc_1"
        return httpx.Response(
            200, content=_sse_ok("ok"), headers={"Content-Type": "text/event-stream"}
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() + 3600))
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "n.db",
            memory_dir=tmp_path / "m",
            extensions_dir=tmp_path / "e",
            attachments_dir=tmp_path / "a",
            logs_dir=tmp_path / "l",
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
                alias="codex", provider="chatgpt", model_id="gpt-5.2-codex"
            )
        },
    )
    router = RoutingModelProvider.from_config(cfg, {}, auth_store=store)
    req = CandidateRequest(
        session_id="s1",
        turn=1,
        step=1,
        messages=(Message(role="user", content="hi"),),
        tools=(),
    )
    try:
        results = await asyncio.gather(
            router.complete(req, attempt=1, cancel=asyncio.Event()),
            router.complete(req, attempt=1, cancel=asyncio.Event()),
        )
        assert [r.content for r in results] == ["ok", "ok"]
    finally:
        await router.close()
    assert old_401_count == 2
    assert refresh_calls == 1


async def test_cancel_during_refresh_still_persists_new_refresh_token(
    tmp_path: Path,
) -> None:
    in_endpoint = asyncio.Event()
    release_response = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_URL
        in_endpoint.set()
        await asyncio.wait_for(release_response.wait(), timeout=3.0)
        return httpx.Response(
            200,
            json={
                "access_token": "acc_saved",
                "refresh_token": "ref_saved",
                "expires_in": 3600,
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() - 10))
    task = asyncio.create_task(store.get_valid_access_token())
    await asyncio.wait_for(in_endpoint.wait(), timeout=3.0)
    task.cancel()
    await asyncio.sleep(0)
    release_response.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = store.load()
    assert saved is not None
    assert saved.refresh_token == "ref_saved"
    assert saved.access_token == "acc_saved"
    disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert disk["refresh_token"] == "ref_saved"


async def test_save_failure_after_refresh_keeps_new_token_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        return httpx.Response(
            200,
            json={
                "access_token": "acc_mem",
                "refresh_token": "ref_mem",
                "expires_in": 3600,
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() - 10))

    def _broken_write(path: Path, content: str, *, mode: int = 0o600) -> None:
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(auth_mod, "_atomic_write", _broken_write)
    tok = await store.get_valid_access_token()
    assert tok == "acc_mem"
    monkeypatch.undo()
    other = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    # Disk still holds ref_0, but in-memory cache must win to avoid RT replay.
    assert other.load() is not None
    assert other.load().refresh_token == "ref_mem"  # type: ignore[union-attr]
    tok2 = await other.get_valid_access_token()
    assert tok2 == "acc_mem"
    assert refresh_calls == 1


async def test_logout_in_other_process_does_not_resurrect_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "chatgpt_auth.lock"
    holder = _CrossProcessLock(lock_path)
    holder.acquire()
    entered = threading.Event()
    real_sleep = time.sleep

    def _watch_sleep(seconds: float) -> None:
        entered.set()
        real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", _watch_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"must not refresh after logout: {request.url}")

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds(expires_at=time.time() - 10))
    task = asyncio.create_task(store.get_valid_access_token())
    await asyncio.to_thread(entered.wait, 3.0)
    # Another process logs out while we wait for the lock.
    ChatGPTAuthStore(tmp_path).clear()
    holder.release()
    with pytest.raises(ChatGPTAuthError) as exc:
        await task
    assert exc.value.code == "not_connected"
    assert not store.path.exists()


async def test_non_ascii_and_bad_state_do_not_hijack_pending_login(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_ok",
                    "refresh_token": "ref_ok",
                    "id_token": _token(_RSA_A, kid="k_a", nonce=mgr._nonce),
                    "expires_in": 3600,
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks(_RSA_A, "k_a"))
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    mgr = ChatGPTLoginManager(store)
    await mgr.start(preferred_port=0)
    try:
        with pytest.raises(ChatGPTAuthError) as exc:
            await mgr.complete_callback_url(
                f"{mgr._redirect_uri}?code=x&state=%C3%A9"
            )
        assert exc.value.code == "state_mismatch"
        assert mgr.snapshot()["status"] == "waiting"
        async with httpx.AsyncClient() as browser:
            resp = await browser.get(
                f"{mgr._redirect_uri}?code=x&state=%C3%A9"
            )
            assert resp.status_code == 400
        assert mgr.snapshot()["status"] == "waiting"
        good = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=ok&state={mgr._state}"
            "&client_id=oaiapp_issued_1"
        )
        assert good["ok"] is True
    finally:
        await mgr.cancel()


async def test_jwks_rotation_refreshes_cache_on_unknown_kid(
    tmp_path: Path,
) -> None:
    jwks_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal jwks_hits
        assert str(request.url) == JWKS_URL
        jwks_hits += 1
        if jwks_hits == 1:
            return httpx.Response(200, json=_jwks(_RSA_A, "k_old"))
        return httpx.Response(200, json=_jwks(_RSA_B, "k_new"))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    # Warm cache with the old key set.
    old_claims = await store.verify_id_token(
        _token(_RSA_A, kid="k_old"), audience="oaiapp_issued_1"
    )
    assert old_claims["sub"] == "user-subject-1"
    assert jwks_hits == 1
    # Rotated key with a new kid must trigger one forced JWKS refresh.
    new_claims = await store.verify_id_token(
        _token(_RSA_B, kid="k_new"), audience="oaiapp_issued_1"
    )
    assert new_claims["sub"] == "user-subject-1"
    assert jwks_hits == 2


async def test_first_login_missing_callback_client_id_fails_cleanly(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(
            f"must not call token endpoint without issued client_id: {request.url}"
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    mgr = ChatGPTLoginManager(store)
    await mgr.start(preferred_port=0)
    try:
        res = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=abc&state={mgr._state}"
        )
        assert res["ok"] is False
        assert "缺少" in res["error"] and "client_id" in res["error"]
        assert store.load() is None
    finally:
        await mgr.cancel()


async def test_reauth_client_id_mismatch_rejected_and_saved_id_preferred(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            form = dict(parse_qsl(request.content.decode("utf-8")))
            assert form["client_id"] == "oaiapp_saved"
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_reauth",
                    "refresh_token": "ref_reauth",
                    "id_token": _token(
                        _RSA_A, kid="k_a", nonce=mgr._nonce, aud="oaiapp_saved"
                    ),
                    "expires_in": 3600,
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks(_RSA_A, "k_a"))
        raise AssertionError(str(request.url))

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    saved = _creds()
    saved = ChatGPTCredentials(
        **{**saved.to_dict(), "client_id": "oaiapp_saved"}
    )
    store.save(saved)
    mgr = ChatGPTLoginManager(store)
    await mgr.start(preferred_port=0)
    try:
        bad = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=abc&state={mgr._state}"
            "&client_id=oaiapp_other"
        )
        assert bad["ok"] is False
        assert "client_id" in bad["error"]
        assert store.load().access_token == "acc_0"  # type: ignore[union-attr]

        await mgr.start(preferred_port=0)
        good = await mgr.complete_callback_url(
            f"{mgr._redirect_uri}?code=abc&state={mgr._state}"
        )
        assert good["ok"] is True
        assert store.load().client_id == "oaiapp_saved"  # type: ignore[union-attr]
    finally:
        await mgr.cancel()
