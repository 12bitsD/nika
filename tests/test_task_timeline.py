"""PR4: Task/thread phase timeline — scheduler-to-API contract tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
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
    TaskStatus,
)
from nika.feishu import FeishuAdapter
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.ledger_records import ChildTaskSpec
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime

_HOTPATH_BASELINE = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "tests"
        / "fixtures"
        / "pr4_hotpath_baseline.json"
    ).read_text()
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


async def test_timeline_adds_zero_hot_path_writes(tmp_path: Path) -> None:
    baseline = _HOTPATH_BASELINE
    storage = build_ledger_store(tmp_path / "hp.db")
    provider = _GatedStreamProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    counts = {"ledger_run_write": 0, "store_append": 0}
    real_rw = storage.ledger._run_write
    real_app = storage.store.append

    async def _rw(fn: Any) -> Any:
        counts["ledger_run_write"] += 1
        return await real_rw(fn)

    async def _counted_append(*a: Any, **k: Any) -> Any:
        counts["store_append"] += 1
        return await real_app(*a, **k)

    storage.ledger._run_write = _rw  # type: ignore[method-assign]
    storage.store.append = _counted_append  # type: ignore[method-assign]
    try:
        tk = "web:hp"
        tid = await sched.ingest(
            IngressEnvelope(
                "ev_hp", "web", tk, "stream", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        await asyncio.wait_for(provider.entered.wait(), timeout=2.0)
        counts["ledger_run_write"] = 0
        counts["store_append"] = 0
        provider.release.set()
        await sched.drain()
        assert counts == baseline, (counts, baseline)
        app = _app(storage, sched)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            before = dict(counts)
            r = await client.get(f"/api/threads/{tk}/tasks/{tid}/timeline")
            assert r.status_code == 200
            assert counts == before, "timeline query must not write to DB"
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
            for i in range(60):
                emit({"channel": "content", "delta": f"tok{i} "})
                await asyncio.sleep(0.003)
        return ModelResponse(
            content="".join(f"tok{i} " for i in range(60)),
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
