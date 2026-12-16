"""P1 Slice 1 T7-T9: decouple maintenance/dreaming from cron and SIGHUP."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from nextloop import SQLiteEventStore

from nika.config import load_nika_config
from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.core.attachments import AttachmentStore
from nika.daemon.lifecycle import ServeSpec, _ServeHooks, serve_async
from nika.daemon.maintenance import _ServeMaintenance
from nika.storage.db import NikaLedger
from nika.watch.watches import WatchRunner
from nika.web.http_app import NikaHttpServer
from tests.support import (
    RecordedFeishuTransport,
    StaticModelProvider,
    wait_for_condition,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_cfg(path: Path, home: Path, *, idle_seconds: int = 0) -> None:
    path.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        '[feishu]\ncredentials_source = "recorded"\n'
        '[providers.primary]\nprotocol = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\napi_key = "test"\n'
        '[models.fast]\nprovider = "primary"\nmodel_id = "m-fast"\n'
        '[specialists.main]\nmodel = "fast"\n'
        "[dreaming]\n"
        'nightly_time = "23:59"\n'
        f"idle_trigger_seconds = {idle_seconds}\n"
        "catchup_max_age_hours = 24\n",
        encoding="utf-8",
    )


async def _seed_undreamed(db_path: Path, key: str) -> None:
    ledger = NikaLedger(db_path)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"ev_{key}",
                source="web",
                thread_key=f"web:{key}",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.settle_delivered(dec.task.task_id, f"fm_{key}", "done")
    finally:
        await ledger.close()


class _SlowDreaming:
    def __init__(self, *, sleep_s: float = 5.0) -> None:
        self.sleep_s = sleep_s
        self.started = asyncio.Event()
        self.run_calls: list[str] = []

    async def run_if_catchup_due(self, *, now: datetime, max_age_hours: int):
        del now, max_age_hours
        return None

    async def run_once(self, *, now_iso: str | None = None) -> None:
        self.run_calls.append(now_iso or "")
        self.started.set()
        await asyncio.sleep(self.sleep_s)


def _fast_poll_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def _sleep(delay: float, result: Any = None) -> Any:
        if delay >= 10.0:
            return await real_sleep(0.05, result)
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", _sleep)


async def test_t7_dreaming_does_not_block_cron_poll_or_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "extensions").mkdir()
    db_path = home / "serve.db"
    await _seed_undreamed(db_path, "t7")
    cfg_path = home / "config.toml"
    _write_cfg(cfg_path, home, idle_seconds=0)

    _fast_poll_sleep(monkeypatch)
    stop_event = asyncio.Event()
    dreamer = _SlowDreaming(sleep_s=5.0)
    build_calls: list[int] = []
    cron_ticks: list[float] = []
    real_poll_due = WatchRunner.poll_due

    async def _spy_poll_due(self: Any, *args: Any, **kwargs: Any) -> Any:
        cron_ticks.append(time.perf_counter())
        return await real_poll_due(self, *args, **kwargs)

    monkeypatch.setattr(WatchRunner, "poll_due", _spy_poll_due)

    def _build_dreaming(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        build_calls.append(1)
        return dreamer

    def _build_graph(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        provider = StaticModelProvider()
        return provider, lambda _spec: provider

    async def _fake_start(
        self: Any, host: str = "127.0.0.1", port: int = 0
    ) -> int:
        del self, host, port
        return 0

    hooks = _ServeHooks(
        select_transport=lambda _cfg, _env=None: (
            RecordedFeishuTransport(),
            None,
        ),
        build_provider_graph=_build_graph,
        build_dreaming=_build_dreaming,
        lark_cli_available=lambda: False,
        wait_stop=stop_event.wait,
    )
    spec = ServeSpec(
        repo=_REPO_ROOT,
        db_path=db_path,
        cfg_path=home / "provider.json",
        config_path=cfg_path,
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    monkeypatch.setattr(NikaHttpServer, "start", _fake_start)
    task = asyncio.create_task(serve_async(spec, {}, hooks=hooks))
    try:
        await asyncio.wait_for(dreamer.started.wait(), timeout=3.0)
        ticks_at_block = len(cron_ticks)
        await asyncio.sleep(0.22)
        ticks_during = len(cron_ticks) - ticks_at_block
        assert ticks_during >= 2, (
            f"cron stalled behind dreaming: only {ticks_during} ticks"
        )

        t0 = time.perf_counter()
        os.kill(os.getpid(), signal.SIGHUP)
        await wait_for_condition(lambda: len(build_calls) >= 2, attempts=100)
        reload_s = time.perf_counter() - t0
        assert reload_s < 0.5, f"SIGHUP blocked {reload_s:.3f}s behind dreaming"
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=10.0)


async def test_t8_maintenance_non_reentrant_and_reconfigure_swap_safe(
    tmp_path: Path,
) -> None:
    home = tmp_path / "maint"
    home.mkdir()
    cfg_path = home / "config.toml"
    _write_cfg(cfg_path, home, idle_seconds=0)
    cfg = load_nika_config(cfg_path)
    db_path = home / "maint.db"
    await _seed_undreamed(db_path, "t8")
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))

    class _GatedDreaming:
        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def run_if_catchup_due(
            self, *, now: datetime, max_age_hours: int
        ):
            del now, max_age_hours
            return None

        async def run_once(self, *, now_iso: str | None = None) -> None:
            del now_iso
            self.calls += 1
            self.entered.set()
            await self.release.wait()

    dreamer = _GatedDreaming()
    maint = _ServeMaintenance(
        cfg=cfg,
        ledger=ledger,
        store=store,
        attachments=AttachmentStore(home / "atts"),
        dreaming=dreamer,  # type: ignore[arg-type]
    )
    try:
        first = asyncio.create_task(maint.poll())
        await asyncio.wait_for(dreamer.entered.wait(), timeout=2.0)
        await asyncio.wait_for(maint.poll(), timeout=0.2)
        assert dreamer.calls == 1, "concurrent poll re-entered dreaming"

        maint.reconfigure(cfg, None)
        dreamer.release.set()
        await asyncio.wait_for(first, timeout=2.0)
        assert dreamer.calls == 1
    finally:
        dreamer.release.set()
        await asyncio.gather(first, return_exceptions=True)
        store.close()
        await ledger.close()


async def test_t9_background_exception_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "iso"
    home.mkdir()
    (home / "extensions").mkdir()
    cfg_path = home / "config.toml"
    _write_cfg(cfg_path, home, idle_seconds=999999)

    _fast_poll_sleep(monkeypatch)
    stop_event = asyncio.Event()
    cron_attempts: list[int] = []
    maint_attempts: list[int] = []
    real_poll = _ServeMaintenance.poll

    async def _flaky_cron(self: Any, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        cron_attempts.append(1)
        if len(cron_attempts) == 1:
            raise RuntimeError("cron boom")
        return []

    async def _flaky_maint(self: Any, *args: Any, **kwargs: Any) -> Any:
        maint_attempts.append(1)
        if len(maint_attempts) == 1:
            raise RuntimeError("dream boom")
        return await real_poll(self, *args, **kwargs)

    monkeypatch.setattr(WatchRunner, "poll_due", _flaky_cron)
    monkeypatch.setattr(_ServeMaintenance, "poll", _flaky_maint)

    def _build_graph(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        provider = StaticModelProvider()
        return provider, lambda _spec: provider

    async def _fake_start(
        self: Any, host: str = "127.0.0.1", port: int = 0
    ) -> int:
        del self, host, port
        return 0

    hooks = _ServeHooks(
        select_transport=lambda _cfg, _env=None: (
            RecordedFeishuTransport(),
            None,
        ),
        build_provider_graph=_build_graph,
        build_dreaming=lambda *a, **kw: None,
        lark_cli_available=lambda: False,
        wait_stop=stop_event.wait,
    )
    spec = ServeSpec(
        repo=_REPO_ROOT,
        db_path=home / "iso.db",
        cfg_path=home / "provider.json",
        config_path=cfg_path,
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    monkeypatch.setattr(NikaHttpServer, "start", _fake_start)
    task = asyncio.create_task(serve_async(spec, {}, hooks=hooks))
    try:
        await wait_for_condition(
            lambda: len(cron_attempts) >= 2 and len(maint_attempts) >= 2,
            attempts=100,
        )
        assert not task.done()
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=10.0)
