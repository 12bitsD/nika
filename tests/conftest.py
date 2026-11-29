from __future__ import annotations

import asyncio
import multiprocessing
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from support import (
    InMemoryFeishuDocStore,
    LedgerStore,
    LocalPocketContractServer,
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
    pocket_http_client,
)

from nika.feishu import RecordedFeishuTransport
from nika.scheduler import SchedulerDeps
from nika.tools import NikaToolRuntime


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


@pytest.fixture
async def ledger_store(tmp_path: Path) -> AsyncIterator[LedgerStore]:
    storage = build_ledger_store(tmp_path / "nika.db")
    try:
        yield storage
    finally:
        await storage.close()


@pytest.fixture
def tool_runtime() -> NikaToolRuntime:
    return NikaToolRuntime()


@pytest.fixture
def recorded_feishu_transport() -> RecordedFeishuTransport:
    return RecordedFeishuTransport()


@pytest.fixture
def feishu_doc_store() -> InMemoryFeishuDocStore:
    return InMemoryFeishuDocStore()


@pytest.fixture
def static_model_provider() -> StaticModelProvider:
    return StaticModelProvider()


@pytest.fixture
def scheduler_deps_factory() -> Callable[..., SchedulerDeps]:
    return make_scheduler_deps


@pytest.fixture
def pocket_server() -> LocalPocketContractServer:
    return LocalPocketContractServer(agent_token="tok")


@pytest.fixture
async def pocket_client(
    pocket_server: LocalPocketContractServer,
) -> AsyncIterator[httpx.AsyncClient]:
    async with pocket_http_client(pocket_server) as client:
        yield client
