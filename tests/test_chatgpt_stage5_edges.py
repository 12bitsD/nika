"""Stage 5 edge tests: double-cancel, logout/refresh generation race, lock timeout."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import CandidateRequest, Message, ProviderError

from nika.config import (
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
)
from nika.models.chatgpt_auth import (
    TOKEN_URL,
    ChatGPTAuthError,
    ChatGPTAuthStore,
    ChatGPTCredentials,
    _CrossProcessLock,
)
from nika.models.models import RoutingModelProvider


def _factory(handler: Any) -> Callable[..., httpx.AsyncClient]:
    def _make(**kwargs: Any) -> httpx.AsyncClient:
        del kwargs
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return _make


def _creds(*, expired: bool = True) -> ChatGPTCredentials:
    now = time.time()
    return ChatGPTCredentials(
        email="boss@example.com",
        subject="u1",
        client_id="oaiapp_1",
        access_token="acc_0",
        refresh_token="ref_0",
        scopes=("openid",),
        expires_at=now - 10 if expired else now + 3600,
        saved_at=now,
    )


async def test_double_cancel_while_waiting_for_lock_releases_fd(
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
    opened: list[int] = []
    real_open = os.open

    def _track(path: Any, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", _track)
    store = ChatGPTAuthStore(tmp_path)
    store.save(_creds())
    try:
        task = asyncio.create_task(store.get_valid_access_token())
        await asyncio.to_thread(entered.wait, 3.0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # Second cancellation during cleanup must not skip release.
        await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        waiter_fd = opened[-1]
        with pytest.raises(OSError):
            import fcntl

            fcntl.fcntl(waiter_fd, fcntl.F_GETFD)
    finally:
        holder.release()
    probe = _CrossProcessLock(lock_path, timeout_seconds=0.5)
    await asyncio.to_thread(probe.acquire)
    probe.release()


async def test_double_cancel_during_refresh_keeps_lock_until_persisted(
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
                "access_token": "acc_new",
                "refresh_token": "ref_new",
                "expires_in": 3600,
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    task = asyncio.create_task(store.get_valid_access_token())
    await asyncio.wait_for(in_endpoint.wait(), timeout=3.0)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # Second cancel must not release the lock mid-refresh.
    await asyncio.sleep(0)
    contender = _CrossProcessLock(
        store.path.with_suffix(".lock"), timeout_seconds=0.05
    )
    with pytest.raises(TimeoutError):
        await asyncio.to_thread(contender.acquire)
    release_response.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert disk["refresh_token"] == "ref_new"
    after = _CrossProcessLock(
        store.path.with_suffix(".lock"), timeout_seconds=0.5
    )
    await asyncio.to_thread(after.acquire)
    after.release()


async def test_sync_clear_during_inflight_refresh_discards_result(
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
                "access_token": "acc_late",
                "refresh_token": "ref_late",
                "expires_in": 3600,
            },
        )

    store = ChatGPTAuthStore(tmp_path, client_factory=_factory(handler))
    store.save(_creds())
    task = asyncio.create_task(store.get_valid_access_token())
    await asyncio.wait_for(in_endpoint.wait(), timeout=3.0)
    store.clear()  # Sync clear racing with the in-flight refresh.
    release_response.set()
    with pytest.raises(ChatGPTAuthError) as exc:
        await task
    assert exc.value.code == "not_connected"
    assert not store.path.exists()
    assert store.load() is None


async def test_lock_timeout_becomes_retryable_provider_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_init = _CrossProcessLock.__init__

    def _fast_timeout(
        self: _CrossProcessLock, path: Path, timeout_seconds: float = 0.05
    ) -> None:
        orig_init(self, path, timeout_seconds)

    monkeypatch.setattr(_CrossProcessLock, "__init__", _fast_timeout)
    holder = _CrossProcessLock(tmp_path / "chatgpt_auth.lock")
    holder.acquire()
    store = ChatGPTAuthStore(tmp_path)
    store.save(_creds())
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
        holder.release()


def test_windows_lock_init_ignores_contended_byte_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "win.lock"
    target.touch()
    fd = os.open(target, os.O_RDWR)

    def _denied(*args: Any, **kwargs: Any) -> int:
        raise PermissionError(33, "Lock violation")

    monkeypatch.setattr(os, "write", _denied)
    try:
        _CrossProcessLock._init_lock_file(fd)
    finally:
        os.close(fd)
