"""PR4: Task/thread phase timeline — scheduler-to-API contract tests."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import traceback
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    ProviderError,
    ToolCall,
)
from support import StaticModelProvider, build_ledger_store, make_scheduler_deps

from nika.auth import SingleUserAuth
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    TaskKind,
    TaskStatus,
)
from nika.feishu import FeishuAdapter
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.http_timeline import TimelineApi
from nika.ledger_records import ChildTaskSpec
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime

_HOTPATH_WRITE_SOURCES = frozenset(
    {
        ("ledger_run_write", "NikaLedger.append_output_events_batch"),
        ("ledger_run_write", "NikaLedger.consume_task_grant_on_close"),
        ("ledger_run_write", "NikaLedger.archive_checkpoint"),
        ("ledger_write_tx", "NikaLedger._settle_delivered_sync"),
        ("ledger_write_tx", "_index_one_search_batch"),
        ("store_append", "run_queue:_execute"),
    }
)

EXPECTED_PHASES = frozenset(
    {
        "queued",
        "model_ttft",
        "model_generating",
        "tool_exec",
        "peer_wait",
        "unobserved",
    }
)


class _TimelineProvider(StaticModelProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        return await self.complete_with_preview(
            request, attempt=attempt, cancel=cancel, emit=None
        )

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Any = None,
    ) -> ModelResponse:
        del request, attempt, cancel
        self.calls += 1
        if self.calls == 1:
            raise ProviderError("429 rate limit", retryable=True)
        await asyncio.sleep(0.025)
        if self.calls == 2:
            if emit is not None:
                emit(
                    {
                        "channel": "tool_call",
                        "index": 0,
                        "name_delta": "team_ctl",
                        "arguments_delta": '{"action":"roster"}',
                    }
                )
            return ModelResponse(
                content="",
                tool_calls=(ToolCall("c1", "team_ctl", '{"action":"roster"}'),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if emit is not None:
            emit({"channel": "content", "delta": "hello "})
            await asyncio.sleep(0.02)
            emit({"channel": "content", "delta": "world"})
        return ModelResponse(
            content="hello world", finish_reason=FinishReason.STOP
        )


def _app(storage: Any, sched: NikaScheduler) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    adapter = FeishuAdapter(scheduler=sched, allowlist=frozenset())
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            pocket_adapter=None,
            feishu_verification_token="",
            auth=auth,
            ledger=storage.ledger,
            event_bus=sched._deps.event_bus,
            model_router=None,
        )
    )


def _assert_partition(body: dict[str, Any]) -> None:
    assert set(body["phases"]) == EXPECTED_PHASES
    total = sum(p["wall_ms"] for p in body["phases"].values())
    span_ms = body["span"]["wall_ms"]
    assert abs(total - span_ms) <= 2.0, (total, span_ms)
    assert total <= span_ms + 2.0
    for name, phase in body["phases"].items():
        prev_end = ""
        for seg in phase["segments"]:
            assert seg["start"] >= prev_end, name
            prev_end = seg["end"]
            assert seg["duration_ms"] >= 0


async def test_timeline_end_to_end_retry_ttft_tool_and_partition(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "tl1.db")
    provider = _TimelineProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        tk = "web:tl1"
        tid = await sched.ingest(
            IngressEnvelope(
                "ev_tl1",
                "web",
                tk,
                "run timeline",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r = await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
            assert r.status_code == 200, r.text
            body = r.json()
            _assert_partition(body)
            assert body["phases"]["model_ttft"]["wall_ms"] > 0
            assert body["phases"]["model_generating"]["wall_ms"] > 0
            assert body["phases"]["tool_exec"]["wall_ms"] > 0
            reasons = {
                s.get("reason")
                for s in body["phases"]["unobserved"]["segments"]
            }
            assert "retry_backoff" in reasons, body["phases"]["unobserved"]
            assert any(
                "429" in str(x.get("error", "")) for x in body["retries"]
            )
            assert body["explanation"]["termination"] == "completed"
    finally:
        await sched.close()
        await storage.close()


async def test_timeline_parallel_tools_union_and_peer_wait_thread_view(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "tl2.db")
    runtime = NikaToolRuntime()

    child_holder: dict[str, Any] = {}

    async def _slow(args: Mapping[str, Any], ctx: Any) -> Any:
        from nextloop import Completed

        if "child" not in child_holder and "tid" in child_holder:
            child = await storage.ledger.create_child_task(
                ChildTaskSpec(
                    parent_task_id=child_holder["tid"],
                    origin_event_id="ev_tl2",
                    origin_call_id="call_child_1",
                    thread_key="web:tl2",
                    specialist="coder",
                    kind=__import__(
                        "nika.contracts", fromlist=["TaskKind"]
                    ).TaskKind.DISPATCH,
                    depth=1,
                    prompt="subtask",
                )
            )
            await storage.ledger._run_write(
                lambda c: c.execute(
                    "UPDATE tasks SET async_wait = 1 WHERE task_id = ?",
                    (child.task_id,),
                )
            )
            await storage.ledger.mark_task_running(child.task_id)
            child_holder["child"] = child
        await asyncio.sleep(0.09)
        if "child" in child_holder:
            child_holder["settle_child"] = True
        return Completed("done")

    from nextloop import ToolEffect, ToolSpec

    runtime.register(
        ToolSpec(
            name="slow_probe",
            description="probe",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.READ_ONLY,
        ),
        _slow,
        roles=("main", "coder"),
    )

    class _ParallelProvider(StaticModelProvider):
        def __init__(self) -> None:
            super().__init__()
            self.n = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.n += 1
            if self.n == 1:
                return ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall("p1", "slow_probe", "{}"),
                        ToolCall("p2", "slow_probe", "{}"),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    deps = make_scheduler_deps(storage, _ParallelProvider(), runtime)
    sched = NikaScheduler(deps)
    try:
        tk = "web:tl2"
        tid = await sched.ingest(
            IngressEnvelope(
                "ev_tl2", "web", tk, "parallel", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        child_holder["tid"] = tid
        drain_task = asyncio.create_task(sched.drain())
        for _ in range(200):
            if child_holder.get("settle_child"):
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.04)
        if "child" in child_holder:
            await storage.ledger.set_task_status(
                child_holder["child"].task_id, TaskStatus.DONE
            )
        await drain_task

        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            task_tl = (
                await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
            ).json()
            tool_ms = task_tl["phases"]["tool_exec"]["wall_ms"]
            assert 50 < tool_ms < 260, tool_ms
            assert task_tl["phases"]["peer_wait"]["wall_ms"] > 0
            thread_r = await client.get(f"/api/threads/{tk}/timeline?limit=5")
            assert thread_r.status_code == 200
            thread_tl = thread_r.json()
            assert len(thread_tl["tasks"]) >= 2
            # Phase unions must never exceed thread wall-clock span.
            assert (
                thread_tl["phases"]["tool_exec"]["wall_ms"]
                <= thread_tl["span"]["wall_ms"] + 2.0
            )
    finally:
        await sched.close()
        await storage.close()


async def test_timeline_explains_stop_restart_and_legacy_missing_data(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "tl3.db")
    deps = make_scheduler_deps(
        storage, StaticModelProvider("ok"), NikaToolRuntime()
    )
    sched = NikaScheduler(deps)
    try:
        tk = "web:tl3"
        gate = asyncio.Event()
        entered = asyncio.Event()

        class _Gated(StaticModelProvider):
            async def complete(
                self, request: Any, *, attempt: int, cancel: asyncio.Event
            ) -> ModelResponse:
                del request, attempt, cancel
                entered.set()
                await gate.wait()
                return ModelResponse(
                    content="done", finish_reason=FinishReason.STOP
                )

        sched._deps.provider = _Gated("ok")
        stopped_id = await sched.ingest(
            IngressEnvelope(
                "ev_s", "web", tk, "stop", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await sched.apply_control(
            ControlAction(
                action=ControlActionKind.STOP, thread_key=tk, source="web"
            )
        )
        gate.set()
        await sched.drain()
        sched._deps.provider = StaticModelProvider("ok")

        legacy_id = await sched.ingest(
            IngressEnvelope(
                "ev_l", "web", tk, "legacy", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await sched.drain()
        legacy_task = await storage.ledger.get_task(legacy_id)
        assert legacy_task is not None
        # Simulate a purged legacy task with no session/output events.
        await storage.ledger._run_write(
            lambda c: (
                c.execute(
                    "DELETE FROM output_events WHERE task_id = ?", (legacy_id,)
                ),
                c.execute(
                    "DELETE FROM session_events WHERE session_id = ?",
                    (legacy_task.session_id,),
                ),
            )
        )
        await storage.ledger._run_write(
            lambda c: c.execute(
                "UPDATE tasks SET status = 'interrupted', "
                "updated_at = '2099-01-01T00:00:05+00:00', "
                "created_at = '2099-01-01T00:00:00+00:00' WHERE task_id = ?",
                (legacy_id,),
            )
        )

        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            unauth = await client.get(
                f"/api/threads/{tk}/tasks/{stopped_id}/timeline"
            )
            assert unauth.status_code == 401
            await client.post("/auth/login", json={"password": "pw"})
            idor = await client.get(
                f"/api/threads/web:other/tasks/{stopped_id}/timeline"
            )
            assert idor.status_code == 404

            stopped = (
                await client.get(
                    f"/api/threads/{tk}/tasks/{stopped_id}/timeline"
                )
            ).json()
            assert stopped["explanation"]["termination"] == "user_stopped"
            _assert_partition(stopped)

            legacy = (
                await client.get(
                    f"/api/threads/{tk}/tasks/{legacy_id}/timeline"
                )
            ).json()
            assert legacy["explanation"]["termination"] == "process_interrupted"
            assert legacy["explanation"]["coverage"]["level"] == "task_row_only"
            assert legacy["phases"]["unobserved"]["wall_ms"] > 0
            assert legacy["explanation"]["notes"]
            _assert_partition(legacy)
    finally:
        await sched.close()
        await storage.close()


def _outer_nika_caller() -> str:
    marker = f"{os.sep}src{os.sep}nika{os.sep}"
    for frame in traceback.extract_stack():
        if marker in frame.filename:
            return f"{Path(frame.filename).stem}:{frame.name}"
    return "<external>"


def _qual_owner(fn: Any) -> str:
    target = fn
    while isinstance(target, functools.partial):
        target = target.func
    return str(getattr(target, "__qualname__", type(target).__name__)).split(
        ".<locals>"
    )[0]


class _StorageWriteProbe:
    """Attribute every ledger write tx and event-store append to its origin."""

    def __init__(self, storage: Any) -> None:
        self._storage = storage
        self._real_rw = storage.ledger._run_write
        self._real_tx = storage.ledger._write_tx
        self._real_submit = storage.ledger._submit
        self._real_append = storage.store.append
        self._submit_owner = ""
        self._in_rw = False
        self.events: list[tuple[str, str]] = []
        self.counts = {
            "ledger_run_write": 0,
            "ledger_write_tx": 0,
            "store_append": 0,
        }

    def install(self) -> None:
        real_tx = self._real_tx

        @contextlib.contextmanager
        def _tx() -> Iterator[Any]:
            if self._storage.ledger._conn.in_transaction:
                with real_tx() as conn:
                    yield conn
                return
            self.counts["ledger_write_tx"] += 1
            if not self._in_rw:
                self.events.append(("ledger_write_tx", self._submit_owner))
            with real_tx() as conn:
                yield conn

        async def _submit(fn: Any) -> Any:
            prev = self._submit_owner
            self._submit_owner = _qual_owner(fn)
            try:
                return await self._real_submit(fn)
            finally:
                self._submit_owner = prev

        async def _rw(fn: Any) -> Any:
            self.counts["ledger_run_write"] += 1
            self.events.append(("ledger_run_write", _qual_owner(fn)))
            self._in_rw = True
            try:
                return await self._real_rw(fn)
            finally:
                self._in_rw = False

        async def _app(*a: Any, **k: Any) -> Any:
            self.counts["store_append"] += 1
            self.events.append(("store_append", _outer_nika_caller()))
            return await self._real_append(*a, **k)

        self._storage.ledger._run_write = _rw
        self._storage.ledger._write_tx = _tx
        self._storage.ledger._submit = _submit
        self._storage.store.append = _app

    def reset(self) -> None:
        self.events.clear()
        for k in self.counts:
            self.counts[k] = 0

    async def snapshot(self) -> tuple[dict[str, int], int, int]:
        ledger_changes = await self._storage.ledger._locked(
            lambda: self._storage.ledger._conn.total_changes
        )
        with self._storage.store._lock:
            store_changes = self._storage.store._connection.total_changes
        return dict(self.counts), ledger_changes, store_changes


async def _quiesce_turn_background(sched: NikaScheduler) -> None:
    """Wait for turn-end search indexing kicked outside sched.drain()."""
    idx = sched._search_index_task
    if idx is not None:
        await idx
    await asyncio.sleep(0)


async def _assert_timeline_reads_write_zero(
    storage: Any, sched: NikaScheduler, tk: str, tid: str, probe: Any
) -> None:
    app = _app(storage, sched)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        before = await probe.snapshot()
        task_r = await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
        assert task_r.status_code == 200
        body = task_r.json()
        _assert_partition(body)
        assert set(body["phases"]) <= EXPECTED_PHASES
        assert body["explanation"]["termination"] == "completed"
        thread_r = await client.get(f"/api/threads/{tk}/timeline?limit=8")
        assert thread_r.status_code == 200
        assert thread_r.json()["tasks"], thread_r.json()
        after = await probe.snapshot()
    assert after == before, (
        f"timeline reads wrote to storage: {before} -> {after}"
    )


async def _run_hotpath_turn(
    db_path: Path, tk: str, *, observe: bool
) -> list[tuple[str, str]]:
    storage = build_ledger_store(db_path)
    provider = _GatedStreamProvider()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    probe = _StorageWriteProbe(storage)
    probe.install()
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                f"ev_{tk}", "web", tk, "stream", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await asyncio.wait_for(provider.entered.wait(), timeout=2.0)
        probe.reset()
        provider.release.set()
        await sched.drain()
        await _quiesce_turn_background(sched)
        task = await storage.ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE
        finals = [
            e
            for e in await storage.ledger.list_output_events(tk)
            if e.kind == "final"
        ]
        assert finals and "tok0" in str(finals[-1].payload.get("text", ""))
        hot_events = list(probe.events)
        if observe:
            await _assert_timeline_reads_write_zero(
                storage, sched, tk, tid, probe
            )
        assert Counter(probe.events) == Counter(hot_events)
        return hot_events
    finally:
        await sched.close()
        await storage.close()


async def test_timeline_adds_zero_hot_path_writes(tmp_path: Path) -> None:
    """Execution writes come only from known non-timeline modules, are
    identical with vs without timeline observation, and timeline reads
    produce strictly zero ledger/event-store writes."""
    control = await _run_hotpath_turn(
        tmp_path / "ctl.db", "web:ctl", observe=False
    )
    observed = await _run_hotpath_turn(
        tmp_path / "obs.db", "web:obs", observe=True
    )
    assert any(k == "store_append" for k, _ in observed), observed
    assert Counter(observed) == Counter(control), (observed, control)
    unexpected = set(observed) - _HOTPATH_WRITE_SOURCES
    assert not unexpected, f"unexpected hot-path write sources: {unexpected}"


async def test_timeline_zero_write_guard_catches_single_injected_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single extra ledger write in a timeline endpoint must trip the guard."""
    storage = build_ledger_store(tmp_path / "mut.db")
    provider = _GatedStreamProvider()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    probe = _StorageWriteProbe(storage)
    probe.install()
    try:
        tk = "web:mut"
        tid = await sched.ingest(
            IngressEnvelope(
                "ev_mut", "web", tk, "stream", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await asyncio.wait_for(provider.entered.wait(), timeout=2.0)
        provider.release.set()
        await sched.drain()
        await _quiesce_turn_background(sched)

        orig_get = TimelineApi.get_task_timeline

        async def _writing_get(self: Any, request: Any) -> Any:
            await storage.ledger._run_write(
                lambda c: c.execute(
                    "UPDATE tasks SET status = status WHERE task_id = ?", (tid,)
                )
            )
            return await orig_get(self, request)

        monkeypatch.setattr(TimelineApi, "get_task_timeline", _writing_get)
        with pytest.raises(AssertionError, match="timeline reads wrote"):
            await _assert_timeline_reads_write_zero(
                storage, sched, tk, tid, probe
            )
    finally:
        await sched.close()
        await storage.close()


class _GatedStreamProvider(StaticModelProvider):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        return await self.complete_with_preview(
            request, attempt=attempt, cancel=cancel, emit=None
        )

    async def complete_with_preview(
        self,
        request: Any,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Any = None,
    ) -> ModelResponse:
        del request, attempt, cancel
        self.entered.set()
        await self.release.wait()
        if emit is not None:
            for i in range(6):
                emit({"channel": "content", "delta": f"tok{i} "})
                await asyncio.sleep(0)
        return ModelResponse(
            content="".join(f"tok{i} " for i in range(6)),
            finish_reason=FinishReason.STOP,
        )


async def test_timeline_real_restart_marks_process_interrupted(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "restart_tl.db"
    storage1 = build_ledger_store(db_path)
    gate = asyncio.Event()
    entered = asyncio.Event()

    class _Hang(StaticModelProvider):
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> ModelResponse:
            del request, attempt, cancel
            entered.set()
            await gate.wait()
            return ModelResponse(
                content="never", finish_reason=FinishReason.STOP
            )

    sched1 = NikaScheduler(
        make_scheduler_deps(storage1, _Hang(), NikaToolRuntime())
    )
    tk = "web:restart_tl"
    tid = await sched1.ingest(
        IngressEnvelope(
            "ev_r", "web", tk, "run", ReplyTarget(ReplyKind.WEB_ONLY)
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    # Simulate process crash: mark cancelled on runners without settling final,
    # leave the tasks row RUNNING, then boot a fresh scheduler to recover.
    gate.set()
    await sched1.close()
    # Simulate SIGKILL before final settlement: task row left RUNNING on disk.
    await storage1.ledger._run_write(
        lambda c: c.execute(
            "UPDATE tasks SET status = 'running' WHERE task_id = ?", (tid,)
        )
    )
    await storage1.close()

    storage2 = build_ledger_store(db_path)
    sched2 = NikaScheduler(
        make_scheduler_deps(
            storage2, StaticModelProvider("ok"), NikaToolRuntime()
        )
    )
    try:
        await sched2.recover()
        app = _app(storage2, sched2)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            body = (
                await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
            ).json()
            assert body["status"] == "interrupted"
            assert body["explanation"]["termination"] == "process_interrupted"
            assert any(
                "restart" in n.lower() for n in body["explanation"]["notes"]
            )
            _assert_partition(body)
    finally:
        await sched2.close()
        await storage2.close()


async def test_timeline_long_resident_session_beyond_500_turns(
    tmp_path: Path,
) -> None:
    """A resident main session past turn 500 must still resolve its latest
    task's model/tool spans (blind-review finding #1)."""
    storage = build_ledger_store(tmp_path / "tl600.db")
    provider = StaticModelProvider(*(["ok"] * 610))
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        tk = "web:tl600"
        last_tid = ""
        for i in range(605):
            last_tid = await sched.ingest(
                IngressEnvelope(
                    f"ev_{i}",
                    "web",
                    tk,
                    f"q{i}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            body = (
                await client.get(f"/api/threads/{tk}/tasks/{last_tid}/timeline")
            ).json()
            assert body["explanation"]["coverage"]["level"] in (
                "measured",
                "partial_ttft",
            )
            assert body["explanation"]["coverage"]["model_calls"] == 1
            assert body["phases"]["model_generating"]["wall_ms"] >= 0
    finally:
        await sched.close()
        await storage.close()


def test_async_fire_and_forget_child_does_not_mask_parent_work() -> None:
    """An async_wait=False child running in background must NOT overwrite the
    parent's concurrent model/tool phases with peer_wait (finding #2)."""
    from dataclasses import replace

    from test_task_timeline_properties import _model_trace, _task, _tool_trace

    from nika.timeline import build_task_timeline

    parent = _task("p_async", 0.0, 1000.0)
    child = replace(
        _task("c_bg", 100.0, 900.0),
        parent_task_id="p_async",
        kind=__import__(
            "nika.contracts", fromlist=["TaskKind"]
        ).TaskKind.DISPATCH,
        async_wait=False,
    )
    traces = [
        _model_trace(parent.session_id, 1, 1, 100.0, 400.0),
        _tool_trace(parent.session_id, 1, "t1", "bash", 400.0, 700.0),
        _model_trace(parent.session_id, 2, 1, 700.0, 950.0),
    ]
    tl = build_task_timeline(parent, traces=traces, children=[child])
    assert tl["phases"]["model_generating"]["wall_ms"] >= 540.0
    assert tl["phases"]["tool_exec"]["wall_ms"] >= 295.0
    assert tl["phases"]["peer_wait"]["wall_ms"] == 0.0


def test_waiting_approval_and_final_failure_are_not_mislabeled() -> None:
    """NEED_DECISION is not 'completed'; final failed attempt gap is not
    'retry_backoff' when no retry follows (finding #3)."""
    from test_task_timeline_properties import _model_trace, _task

    from nika.contracts import OutputEvent
    from nika.timeline import build_task_timeline

    nd_task = _task("t_nd", 0.0, 5000.0, status=TaskStatus.NEED_DECISION)
    oe = [
        OutputEvent(
            seq=1,
            thread_key="web:prop",
            task_id="t_nd",
            session_id=nd_task.session_id,
            specialist="main",
            kind="need_decision",
            payload={"approval": {"prompt": "approve?"}},
            created_at=__import__(
                "nika.timeline", fromlist=["format_ts_ms"]
            ).format_ts_ms(1_700_000_001_000.0),
        )
    ]
    traces = [
        _model_trace(nd_task.session_id, 1, 1, 100.0, 300.0),
        _model_trace(
            nd_task.session_id,
            2,
            1,
            400.0,
            600.0,
            status="error",
            error="400 bad request",
        ),
    ]
    tl = build_task_timeline(nd_task, traces=traces, output_events=oe)
    assert tl["explanation"]["termination"] == "waiting_approval"
    reasons = {s.get("reason") for s in tl["phases"]["unobserved"]["segments"]}
    assert "approval_wait" in reasons, reasons
    assert "retry_backoff" not in reasons, reasons


async def test_queued_and_cancelled_tasks_do_not_inherit_other_turns(
    tmp_path: Path,
) -> None:
    """Queued follow-up and queued-cancelled tasks must match turns by
    input_id, never inherit the running turn's model/tool spans."""
    storage = build_ledger_store(tmp_path / "queued_tl.db")
    provider = _GatedStreamProvider()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        tk = "web:queued_tl"
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_run1", "web", tk, "first", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        t1 = dec.task.task_id
        sched._runs.ensure_task(dec.task)
        await asyncio.wait_for(provider.entered.wait(), timeout=2.0)
        task_ids = [t1]
        for ev_id, prompt in (("ev_run2", "second"), ("ev_cancel3", "third")):
            followup = await storage.ledger.enqueue_resident_followup(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id=ev_id,
                    origin_call_id=None,
                    thread_key=tk,
                    kind=TaskKind.INGRESS,
                    specialist="main",
                    depth=0,
                    prompt=prompt,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            task_ids.append(followup.task_id)
            sched._runs.ensure_task(followup)
        _t1, t2, t3 = task_ids
        assert await storage.ledger.cancel_task_if_open(t3)
        await asyncio.sleep(0.08)
        provider.release.set()
        await sched.drain()

        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            b1 = (
                await client.get(f"/api/threads/{tk}/tasks/{t1}/timeline")
            ).json()
            b2 = (
                await client.get(f"/api/threads/{tk}/tasks/{t2}/timeline")
            ).json()
            b3 = (
                await client.get(f"/api/threads/{tk}/tasks/{t3}/timeline")
            ).json()
        assert b1["explanation"]["coverage"]["model_calls"] == 1, b1[
            "explanation"
        ]
        assert b1["phases"]["queued"]["wall_ms"] < 60
        assert b2["explanation"]["coverage"]["model_calls"] == 1, b2[
            "explanation"
        ]
        assert b2["phases"]["queued"]["wall_ms"] >= 40, b2["phases"]["queued"]
        assert b3["explanation"]["coverage"]["level"] == "task_row_only", b3
        assert b3["explanation"]["coverage"]["model_calls"] == 0, b3
        assert b3["phases"]["model_generating"]["wall_ms"] == 0, b3
    finally:
        await sched.close()
        await storage.close()


async def test_thread_timeline_locates_over_50_fast_turns_by_input_id(
    tmp_path: Path,
) -> None:
    """60 turns within a 1s window: thread timeline must locate each task's
    own turn by input_id with a bounded number of indexed SQL queries."""
    storage = build_ledger_store(tmp_path / "fast60.db")

    class _OneToolProvider(StaticModelProvider):
        def __init__(self) -> None:
            super().__init__()
            self.n = 0

        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> ModelResponse:
            self.n += 1
            if self.n == 46:
                return ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall("c46", "team_ctl", '{"action":"roster"}'),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    provider = _OneToolProvider()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        tk = "web:fast60"
        ids: list[str] = []
        for i in range(60):
            tid = await sched.ingest(
                IngressEnvelope(
                    f"ev_f60_{i}",
                    "web",
                    tk,
                    f"q{i}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
            ids.append(tid)
        await storage.ledger._run_write(
            lambda c: c.execute(
                "UPDATE session_events SET occurred_at = printf("
                "'2026-05-01T00:00:%02d.%03d+00:00', "
                "(seq / 120), (seq * 7) % 1000)"
            )
        )
        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            queries: list[str] = []

            def _trace(sql: str) -> None:
                if "session_events" in sql:
                    queries.append(sql)

            snap = storage.ledger._snapshot_conn
            assert snap is not None
            snap.set_trace_callback(_trace)
            try:
                body = (
                    await client.get(f"/api/threads/{tk}/timeline?limit=16")
                ).json()
                t45 = (
                    await client.get(
                        f"/api/threads/{tk}/tasks/{ids[45]}/timeline"
                    )
                ).json()
                t44 = (
                    await client.get(
                        f"/api/threads/{tk}/tasks/{ids[44]}/timeline"
                    )
                ).json()
            finally:
                snap.set_trace_callback(None)
        assert 0 < len(queries) <= 8, (
            f"N+1 session_events scans: {len(queries)}"
        )
        assert len(t45["tool_calls"]) == 1, t45["tool_calls"]
        assert len(t44["tool_calls"]) == 0, t44["tool_calls"]
        assert len(body["tasks"]) == 16
        for item in body["tasks"]:
            assert item["explanation"]["coverage"]["level"] in (
                "measured",
                "partial_ttft",
            ), item
    finally:
        await sched.close()
        await storage.close()


async def test_thread_timeline_aggregates_before_segment_truncation(
    tmp_path: Path,
) -> None:
    """A task with >200 segments must not have its early segments silently
    reclassified as unobserved in the aggregated thread HTTP timeline."""
    storage = build_ledger_store(tmp_path / "many_steps.db")

    class _ManyToolSteps(StaticModelProvider):
        def __init__(self, steps: int) -> None:
            super().__init__()
            self.left = steps

        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> ModelResponse:
            if self.left > 0:
                self.left -= 1
                await asyncio.sleep(0.002)
                return ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            f"c_{self.left}", "team_ctl", '{"action":"roster"}'
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    provider = _ManyToolSteps(212)
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        tk = "web:many_steps"
        tid = await sched.ingest(
            IngressEnvelope(
                "ev_many", "web", tk, "work", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await sched.drain()
        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            task_tl = (
                await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
            ).json()
            thread_tl = (
                await client.get(f"/api/threads/{tk}/timeline?limit=1")
            ).json()
        assert task_tl["phases"]["model_generating"]["segment_count"] > 200
        assert len(task_tl["phases"]["model_generating"]["segments"]) == 200
        task_unobserved_ms = task_tl["phases"]["unobserved"]["wall_ms"]
        thread_unobserved_ms = thread_tl["phases"]["unobserved"]["wall_ms"]
        assert abs(thread_unobserved_ms - task_unobserved_ms) <= 5.0, (
            thread_unobserved_ms,
            task_unobserved_ms,
        )
    finally:
        await sched.close()
        await storage.close()
