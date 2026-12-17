from __future__ import annotations

import asyncio
import contextlib
import json
import multiprocessing
import os
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from nika.timing import set_timing_hook, set_turn_trace_hook
from tests.support import REPO_ROOT
from tests.support.chain_timing import (
    ChainTimingCollector,
    compare_baseline,
    merge_shards,
    top_stages,
)

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@pytest.fixture(autouse=True)
def _isolate_process_sampler() -> Iterator[None]:
    from nika import proc as _proc
    from nika.workspace import memory_gate as _gate

    _proc._stop_process_sampler()
    _gate.get_memory_gate().stop()
    yield
    _proc._stop_process_sampler()
    _gate.get_memory_gate().stop()


@pytest.fixture(autouse=True)
def _isolate_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host proxy settings from hijacking local loopback HTTP tests."""
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _short_tmp_base() -> Path:
    """Prefer a short base directory for AF_UNIX socket path limits."""
    if os.name != "nt":
        posix_tmp = Path("/tmp")
        return posix_tmp if posix_tmp.is_dir() else Path(tempfile.gettempdir())
    drive_tmp = Path(os.environ.get("SYSTEMDRIVE", "C:")) / "Temp"
    if drive_tmp.is_dir() and os.access(drive_tmp, os.W_OK):
        return drive_tmp
    return Path(tempfile.gettempdir())


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    """Short temp dir for AF_UNIX sockets (<=104 chars on macOS, short on Windows)."""
    with tempfile.TemporaryDirectory(prefix="nk-", dir=_short_tmp_base()) as raw:
        yield Path(raw).resolve()


@pytest.fixture(autouse=True)
async def _assert_no_leaked_tasks_or_children() -> AsyncIterator[None]:
    before_tasks = {task for task in asyncio.all_tasks() if not task.done()}
    before_children = {proc.pid for proc in multiprocessing.active_children()}
    yield
    await asyncio.sleep(0)
    current = asyncio.current_task()
    leaked_tasks = [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task not in before_tasks and task is not current
    ]
    leaked_children = [
        proc
        for proc in multiprocessing.active_children()
        if proc.pid not in before_children and proc.is_alive()
    ]
    assert not leaked_tasks, f"Leaked background tasks: {leaked_tasks}"
    assert not leaked_children, f"Leaked child processes: {leaked_children}"


_CHAIN_COLLECTOR = ChainTimingCollector()
_CHAIN_SESSION_ID = ""
_CHAIN_SHARD_DIR = REPO_ROOT / ".local" / "chain_timings.d"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--chain-timing-baseline",
        default=None,
        help="Path to a previous chain_timings.json for p95 comparison",
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    del session
    global _CHAIN_SESSION_ID
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "")
    inherited = os.environ.get("NIKA_CHAIN_TIMING_SESSION", "")
    if worker_id and inherited:
        _CHAIN_SESSION_ID = inherited
    else:
        _CHAIN_SESSION_ID = f"{int(time.time())}-{os.getpid()}"
        os.environ["NIKA_CHAIN_TIMING_SESSION"] = _CHAIN_SESSION_ID
    set_timing_hook(_CHAIN_COLLECTOR.record)
    set_turn_trace_hook(_CHAIN_COLLECTOR.record_turn)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del exitstatus
    set_timing_hook(None)
    set_turn_trace_hook(None)
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", f"main-{os.getpid()}")
    if _CHAIN_SESSION_ID:
        _CHAIN_COLLECTOR.write_shard(
            _CHAIN_SHARD_DIR, f"{_CHAIN_SESSION_ID}-{worker_id}"
        )
        shards = list(_CHAIN_SHARD_DIR.glob(f"{_CHAIN_SESSION_ID}-*.json"))
        summary = merge_shards(
            shards, REPO_ROOT / ".local" / "chain_timings.json"
        )
        if not os.environ.get("PYTEST_XDIST_WORKER"):
            for shard in shards:
                shard.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                _CHAIN_SHARD_DIR.rmdir()
    else:
        summary = _CHAIN_COLLECTOR.summary()
    cast(Any, session.config)._chain_timing_summary = summary


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    summary = getattr(
        terminalreporter.config, "_chain_timing_summary", None
    ) or _CHAIN_COLLECTOR.summary()
    if not summary:
        return
    terminalreporter.write_sep("-", "chain stage timings (ms)")
    for stage, stats in top_stages(summary, limit=10):
        terminalreporter.write_line(
            f"  {stage:<20} count={stats['count']:<6} "
            f"p50={stats['p50_ms']:<8} p95={stats['p95_ms']:<8} max={stats['max_ms']}"
        )
    baseline_raw = terminalreporter.config.getoption("--chain-timing-baseline")
    if baseline_raw:
        base_path = Path(baseline_raw)
        if base_path.is_file():
            baseline = json.loads(base_path.read_text(encoding="utf-8"))
            for note in compare_baseline(summary, baseline):
                terminalreporter.write_line(note)
