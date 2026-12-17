"""Production nextloop stores opt into WAL ``synchronous=NORMAL`` explicitly."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

import pytest
from nextloop import EventType, NewEvent, SQLiteEventStore

from nika.storage.db import NEXTLOOP_STORE_SYNCHRONOUS

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sync_mode(store: SQLiteEventStore) -> int:
    row = store._connection.execute("PRAGMA synchronous").fetchone()
    assert row is not None
    return int(row[0])


def _capture_store_pragmas(
    monkeypatch: pytest.MonkeyPatch, module: Any
) -> list[int]:
    recorded: list[int] = []
    real_store = module.SQLiteEventStore

    class _SpyStore(real_store):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            recorded.append(_sync_mode(self))

    monkeypatch.setattr(module, "SQLiteEventStore", _SpyStore)
    return recorded


@pytest.mark.asyncio
async def test_opt_in_store_is_normal_durable_and_nextloop_default_is_full(
    tmp_path: Path,
) -> None:
    assert NEXTLOOP_STORE_SYNCHRONOUS == "NORMAL"
    path = tmp_path / "events.db"
    store = SQLiteEventStore(
        str(path), synchronous=NEXTLOOP_STORE_SYNCHRONOUS
    )
    try:
        assert _sync_mode(store) == 1  # NORMAL
        epoch, seq, _ = await store.attach_writer("s")
        await store.append(
            "s",
            epoch,
            seq + 1,
            [NewEvent(EventType.TURN_START, turn=1, step=0)],
        )
    finally:
        store.close()

    reopened = SQLiteEventStore(
        str(path), synchronous=NEXTLOOP_STORE_SYNCHRONOUS
    )
    try:
        events = await reopened.load_recovery("s")
        assert [e.event_type for e in events] == [EventType.TURN_START]
    finally:
        reopened.close()

    # nextloop's own default stays FULL; Nika opts in explicitly.
    default = SQLiteEventStore(str(tmp_path / "default.db"))
    try:
        assert _sync_mode(default) == 2  # FULL
    finally:
        default.close()


@pytest.mark.asyncio
async def test_ops_recover_offline_opens_normal_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika import ops as ops_mod

    recorded = _capture_store_pragmas(monkeypatch, ops_mod)
    summary = await ops_mod._recover_offline_async(
        REPO_ROOT, tmp_path / "recover.db"
    )
    assert summary["redelivered"] == 0
    assert recorded and set(recorded) == {1}


@pytest.mark.asyncio
async def test_ops_serve_assembly_check_opens_normal_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika import ops as ops_mod

    home = tmp_path / "home"
    home.mkdir()
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        '[feishu]\ncredentials_source = "recorded"\n'
        '[providers.primary]\nprotocol = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'api_key_env = "NIKA_TEST_SERVE_KEY"\n'
        '[models.fast]\nprovider = "primary"\nmodel_id = "m-fast"\n'
        '[specialists.main]\nmodel = "fast"\n',
        encoding="utf-8",
    )
    recorded = _capture_store_pragmas(monkeypatch, ops_mod)
    assembly = await ops_mod._check_serve_assembly(
        REPO_ROOT,
        cfg_path,
        tmp_path / "serve.db",
        {"NIKA_TEST_SERVE_KEY": "test"},
    )
    assert "specialists" in assembly
    assert recorded and set(recorded) == {1}


def test_cli_fork_opens_normal_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika import cli as cli_mod
    from nika.core.history_boundary import ForkNotFoundError

    recorded = _capture_store_pragmas(monkeypatch, cli_mod)
    ns = argparse.Namespace(
        thread_key="web:missing",
        anchor_task_id="",
        title="",
        idempotency_key="",
        db=str(tmp_path / "fork.db"),
        home=str(tmp_path / "home"),
    )
    with pytest.raises(ForkNotFoundError):
        cli_mod._cmd_fork(ns, {})
    assert recorded and set(recorded) == {1}


async def test_daemon_serve_opens_normal_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.daemon import lifecycle as lifecycle_mod
    from nika.daemon.lifecycle import ServeSpec, _ServeHooks, serve_async
    from nika.web.http_app import NikaHttpServer
    from tests.support import RecordedFeishuTransport, StaticModelProvider

    home = tmp_path / "home"
    home.mkdir()
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        '[feishu]\ncredentials_source = "recorded"\n'
        '[providers.primary]\nprotocol = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'api_key_env = "NIKA_TEST_SERVE_KEY"\n'
        '[models.fast]\nprovider = "primary"\nmodel_id = "m-fast"\n'
        '[specialists.main]\nmodel = "fast"\n'
        '[dreaming]\nnightly_time = "23:59"\n'
        "idle_trigger_seconds = 3600\ncatchup_max_age_hours = 24\n",
        encoding="utf-8",
    )
    recorded = _capture_store_pragmas(monkeypatch, lifecycle_mod)
    stop_event = asyncio.Event()

    def _build_graph(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        provider = StaticModelProvider()
        return provider, lambda _spec: provider

    async def _fake_start(
        self: Any, host: str = "127.0.0.1", port: int = 0
    ) -> int:
        del self, host, port
        return 0

    monkeypatch.setattr(NikaHttpServer, "start", _fake_start)
    hooks = _ServeHooks(
        select_transport=lambda _cfg, _env=None: (
            RecordedFeishuTransport(),
            None,
        ),
        build_provider_graph=_build_graph,
        build_dreaming=lambda **_kwargs: None,
        lark_cli_available=lambda: False,
        wait_stop=stop_event.wait,
    )
    spec = ServeSpec(
        repo=REPO_ROOT,
        db_path=tmp_path / "serve.db",
        cfg_path=home / "provider.json",
        config_path=cfg_path,
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    task = asyncio.create_task(
        serve_async(spec, {"NIKA_TEST_SERVE_KEY": "test"}, hooks=hooks)
    )
    try:
        for _ in range(300):
            if recorded:
                break
            await asyncio.sleep(0.01)
        assert recorded, "serve_async never constructed the event store"
        assert set(recorded) == {1}
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=10.0)
