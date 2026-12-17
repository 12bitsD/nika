"""Watermark, TTFT probes, streaming perf redlines, and /context HTTP API."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sqlite3
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Event,
    EventStore,
    EventType,
    FinishReason,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    NewEvent,
    PreviewEvent,
    PreviewKind,
    ProviderError,
    SurfaceOp,
)
from nextloop.events.codec import message_to_data

from nika.config import ModelEntry
from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.core.context_meter import (
    CONTEXT_METERS,
    ContextMeterRegistry,
    cache_hit_rate,
    empty_snapshot,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.models.models import RoutingModelProvider
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
from nika.runtime.history_view import compact_history_events
from nika.runtime.scheduler import NikaScheduler
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import build_ledger_store, make_scheduler_deps


def _pw_hash(password: str) -> str:
    salt = b"\x00" * 16
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 1)
    return f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"


def _msg_ev(
    turn: int,
    step: int,
    role: str,
    content: str,
    *,
    input_id: str = "",
) -> NewEvent:
    payload: dict[str, Any] = {
        "message": message_to_data(Message(role, content))
    }
    if input_id:
        payload["input_id"] = input_id
    return NewEvent(
        (
            EventType.USER_MESSAGE
            if role == "user"
            else EventType.ASSISTANT_MESSAGE
        ),
        turn,
        step,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
    )


def _attempt_ev(
    turn: int,
    step: int,
    inp: int,
    out: int,
    cached: int | None = None,
    *,
    purpose: str = "inference",
    model: str = "k-test",
) -> NewEvent:
    return NewEvent(
        EventType.ASSISTANT_ATTEMPT,
        turn,
        step,
        attempt=1,
        payload={
            "status": "success",
            "purpose": purpose,
            "model": model,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cached_input_tokens": cached,
            },
        },
    )


async def _append(
    store: EventStore, sid: str, events: list[NewEvent]
) -> tuple[Event, ...]:
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    if events:
        await store.append(sid, epoch, seq + 1, events)
    return tuple(await store.load_recovery(sid))


def test_empty_and_estimate_watermark() -> None:
    snap = empty_snapshot(
        specialist="coder", context_window=128_000, output_reserve=4_096
    )
    assert snap["has_session"] is False
    assert snap["used_tokens"] == 0
    assert snap["last_call"] is None
    assert snap["totals"]["total_tokens"] == 0
    assert snap["can_compact"] is False

    reg = ContextMeterRegistry()
    meter = reg.meter_for("s1")
    meter.set_config(
        context_window=128_000,
        output_reserve=4_096,
        base_overhead_bytes=8_000,
    )
    ev = Event(
        session_id="s1",
        seq=1,
        turn=1,
        step=1,
        attempt=0,
        writer_epoch=1,
        event_id="e1",
        event_type=EventType.USER_MESSAGE,
        surface_op=SurfaceOp.APPEND,
        payload=_msg_ev(1, 1, "user", "a" * 4_000).payload,
        occurred_at="2026-01-01T00:00:00Z",
    )
    meter.fold_full([ev], last_seq=1)
    s = meter.snapshot(session_id="s1", specialist="main")
    assert s["source"] == "estimate"
    expected = (8_000 + 96 + 4_000 + 3) // 4
    assert s["used_tokens"] == expected
    assert s["level"] == "normal"


@pytest.mark.parametrize(
    ("inp", "cached", "expected"),
    [
        (0, 0, None),
        (None, None, None),
        (100, None, None),
        (100, 250, 1.0),
        (1000, 910, 0.91),
        (-5, 10, None),
        (100, -20, 0.0),
        (float("nan"), 10, None),
        (True, 10, None),
    ],
)
def test_cache_hit_rate_clamps_dirty_values(
    inp: Any, cached: Any, expected: float | None
) -> None:
    assert cache_hit_rate(inp, cached) == expected


async def test_anchor_plus_delta_never_uses_cumulative_for_watermark(
    tmp_path: Path,
) -> None:
    """AT-05: 6 steps x 20k input (120k total) must read ~20k/128k, not 94%."""
    ls = build_ledger_store(tmp_path / "meter.db")
    try:
        events: list[NewEvent] = [
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            _msg_ev(1, 1, "user", "hello " * 200, input_id="in1"),
        ]
        for step in range(1, 7):
            events.extend(
                [
                    _attempt_ev(1, step, 20_000, 500, 18_000),
                    _msg_ev(1, step, "assistant", f"step {step} reply " * 20),
                ]
            )
        events.append(
            NewEvent(EventType.TURN_END, 1, 6, payload={"status": "succeeded"})
        )
        await _append(ls.store, "s-multi", events)
        snap = await CONTEXT_METERS.snapshot_for(
            ls.store,
            "s-multi",
            specialist="main",
            context_window=128_000,
            output_reserve=4_096,
        )
        assert snap["source"] == "usage+delta"
        assert 20_000 <= snap["used_tokens"] < 23_000
        assert snap["level"] == "normal"
        assert snap["totals"]["input_tokens"] == 120_000
        assert snap["last_call"]["cache_hit_rate"] == 0.9
    finally:
        await ls.close()


async def test_totals_survive_epoch_and_reanchor_after_compaction(
    tmp_path: Path,
) -> None:
    """AT-08: cumulative tokens survive EPOCH; watermark drops on compaction."""
    ls = build_ledger_store(tmp_path / "epoch.db")
    try:
        before: list[NewEvent] = [
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            _msg_ev(1, 1, "user", "x" * 20_000, input_id="i1"),
            _attempt_ev(1, 1, 10_000, 5_000, 9_000),
            _msg_ev(1, 1, "assistant", "y" * 10_000),
            NewEvent(EventType.TURN_END, 1, 1, payload={"status": "succeeded"}),
        ]
        await _append(ls.store, "s-ep", before)
        s1 = await CONTEXT_METERS.snapshot_for(
            ls.store, "s-ep", specialist="main",
            context_window=128_000, output_reserve=4_096,
        )
        assert s1["used_tokens"] >= 10_000
        surface = await ls.store.load_surface("s-ep")
        comp = list(
            NewEvent(
                EventType.COMPACTION,
                2,
                1,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "short summary"},
            )
            for _ in (0,)
        )
        after = [
            NewEvent(EventType.TURN_START, 2, 0),
            NewEvent(EventType.STEP_START, 2, 1),
            *comp,
            _attempt_ev(2, 1, 3_000, 2_000, 2_000),
            _msg_ev(2, 1, "assistant", "ok"),
            NewEvent(EventType.TURN_END, 2, 1, payload={"status": "succeeded"}),
        ]
        assert surface
        CONTEXT_METERS.evict("s-ep")
        await _append(ls.store, "s-ep", after)
        s2 = await CONTEXT_METERS.snapshot_for(
            ls.store, "s-ep", specialist="main",
            context_window=128_000, output_reserve=4_096,
        )
        assert s2["totals"]["total_tokens"] == 20_000
        assert s2["totals"]["compactions"] == 1
        assert s2["totals"]["turns"] == 2
        assert s2["used_tokens"] < 4_000
        assert s2["source"] == "usage+delta"

        CONTEXT_METERS.evict("s-ep")
        meter = CONTEXT_METERS.meter_for("s-ep")
        meter.feed_surface(await ls.store.load_surface("s-ep"))
        s3 = meter.snapshot(session_id="s-ep", specialist="main")
        assert s3["totals"]["compactions"] == 1
    finally:
        await ls.close()


@pytest.mark.parametrize("window", [None, 0, -1, 4096, 128_000])
def test_invalid_windows_and_overflow_clamp_safely(window: Any) -> None:
    reg = ContextMeterRegistry()
    meter = reg.meter_for("s-win")
    meter.set_config(context_window=window, output_reserve=4_096)
    meter.record_live_usage(ModelUsage(input_tokens=999_999, output_tokens=1))
    snap = meter.snapshot(session_id="s-win", specialist="main")
    assert snap["context_window"] >= 1
    assert snap["level"] == "critical"
    assert snap["usage_ratio"] > 0


class _FlakyStreamBackend(ModelProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        return ModelResponse(content="sync", finish_reason=FinishReason.STOP)

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(0.05)
            raise ProviderError("429 rate limit", retryable=True)
        await asyncio.sleep(0.05)
        emit({"channel": "content", "delta": "hello"})
        emit({"channel": "content", "delta": " world"})
        return ModelResponse(
            content="hello world",
            finish_reason=FinishReason.STOP,
            usage=ModelUsage(
                input_tokens=12_000, output_tokens=10, cached_input_tokens=6_000
            ),
        )


def _router_for(
    backend: ModelProvider, alias: str = "k-test"
) -> RoutingModelProvider:
    entry = ModelEntry(
        alias=alias, provider="mock", model_id="mock-1", context_window=128_000
    )
    return RoutingModelProvider(
        models={alias: entry},
        backends={alias: backend},
        model_alias=alias,
    )


async def test_ttft_spans_retry_without_reset(tmp_path: Path) -> None:
    """AT-13: attempt 1 fails (50ms), attempt 2 emits (50ms) -> ~100ms."""
    CONTEXT_METERS.evict("s-retry")
    backend = _FlakyStreamBackend()
    router = _router_for(backend)
    req = CandidateRequest(
        session_id="s-retry",
        turn=3,
        step=1,
        messages=(Message("user", "hi"),),
        tools=(),
    )
    # Drive RoutingModelProvider preview path directly like ModelCaller.
    chunks: list[Mapping[str, Any]] = []
    t0 = time.monotonic()
    with contextlib.suppress(ProviderError):
        await router.complete_with_preview(
            req, attempt=1, cancel=asyncio.Event(), emit=chunks.append
        )
    await asyncio.sleep(0.05)
    await router.complete_with_preview(
        req, attempt=2, cancel=asyncio.Event(), emit=chunks.append
    )
    elapsed_ms = (time.monotonic() - t0) * 1000
    step_ms, turn_ms = CONTEXT_METERS.ttft_for("s-retry", 3, 1)
    assert step_ms is not None and turn_ms is not None
    assert step_ms >= 130
    assert turn_ms == step_ms
    assert abs(step_ms - elapsed_ms) < 60

    # Step 2 later must not overwrite turn TTFT (AT-15)
    req2 = CandidateRequest(
        session_id="s-retry", turn=3, step=2, messages=(Message("user", "hi"),),
        tools=(),
    )
    await asyncio.sleep(0.03)
    await router.complete_with_preview(
        req2, attempt=1, cancel=asyncio.Event(), emit=chunks.append
    )
    step2_ms, turn_ms_after = CONTEXT_METERS.ttft_for("s-retry", 3, 2)
    assert step2_ms is not None and step2_ms < turn_ms
    assert turn_ms_after == turn_ms

    # Non-streaming complete() must not record TTFT (INV-13)
    CONTEXT_METERS.evict("s-sync")
    await router.complete(req, attempt=1, cancel=asyncio.Event())
    assert CONTEXT_METERS.ttft_for("s-sync", 3, 1) == (None, None)


async def test_streaming_2000_deltas_zero_surface_reads_and_bounded_rows(
    tmp_path: Path,
) -> None:
    """AT-01: 2000 deltas cause 0 load_surface calls and O(1) rows."""
    ls = build_ledger_store(tmp_path / "perf.db")
    try:
        bus = OutputEventBus(ls.ledger)
        dec = await ls.ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:at01",
                source="web",
                thread_key="web:at01",
                prompt="count deltas",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        CONTEXT_METERS.evict(task.session_id)
        CONTEXT_METERS.record_invoke_start(task.session_id, 1, 1)
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            store=ls.store,
        )
        surface_calls = 0
        orig_load = ls.store.load_surface

        async def _counting_load(sid: str) -> Any:
            nonlocal surface_calls
            surface_calls += 1
            return await orig_load(sid)

        ls.store.load_surface = _counting_load  # type: ignore[assignment]
        bridge.publish(
            PreviewEvent(
                "st", 1, task.session_id, 1, 1, 1, PreviewKind.ATTEMPT_STARTED
            )
        )
        await asyncio.sleep(0.05)
        baseline_surface_calls = surface_calls

        conn = sqlite3.connect(ls.path)
        before_rows = conn.execute(
            "SELECT COUNT(*) FROM output_events"
        ).fetchone()[0]
        for i in range(2_000):
            if i == 0:
                CONTEXT_METERS.record_first_chunk(task.session_id, 1, 1)
            bridge.publish(
                PreviewEvent(
                    "st", i + 2, task.session_id, 1, 1, 1,
                    PreviewKind.DELTA,
                    {"channel": "content", "delta": f"tok{i} "},
                )
            )
        assert surface_calls == baseline_surface_calls
        await bridge.flush()
        after_rows = conn.execute(
            "SELECT COUNT(*) FROM output_events"
        ).fetchone()[0]
        conn.close()
        # Exactly the 2000 base text_delta rows; HUD/TTFT add 0 new rows.
        assert after_rows - before_rows == 2_000
        replayed = await bus.replay(task.thread_key, limit=5_000)
        deltas = [e for e in replayed if e.kind == "text_delta"]
        assert len(deltas) == 2_000
        assert "ttft_ms" in deltas[0].payload
        assert "turn_ttft_ms" in deltas[0].payload
        assert all(
            "ttft_ms" not in e.payload and "context" not in e.payload
            for e in deltas[1:]
        )
    finally:
        await ls.close()


async def test_context_http_auth_isolation_cache_and_redaction(
    tmp_path: Path,
) -> None:
    """AT-02 / AT-09 / AT-24: /context auth, per-role isolation, cache hit."""
    ls = build_ledger_store(tmp_path / "http.db")
    try:
        backend = _FlakyStreamBackend()
        backend.calls = 1  # skip 429 branch
        router = _router_for(backend)
        deps = make_scheduler_deps(ls, router, NikaToolRuntime())
        sched = NikaScheduler(deps)
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=sched, allowlist=frozenset()
                ),
                auth=SingleUserAuth(password_hash=_pw_hash("pw")),
                scheduler=sched,
                ledger=ls.ledger,
                event_bus=deps.event_bus,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r401 = await client.get("/api/threads/web:hud/context")
            assert r401.status_code == 401
            r401c = await client.post(
                "/api/threads/web:hud/control", json={"action": "compact"}
            )
            assert r401c.status_code == 401

            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            # Seed 5k events for main
            big: list[NewEvent] = [NewEvent(EventType.TURN_START, 1, 0)]
            for i in range(2_500):
                big.append(_msg_ev(1, 1, "user", f"line {i} " + "z" * 30))
                big.append(_msg_ev(1, 1, "assistant", "reply " + "w" * 20))
            big.append(_attempt_ev(1, 1, 15_000, 500, 12_000))
            big.append(
                NewEvent(
                    EventType.TURN_END, 1, 1, payload={"status": "succeeded"}
                )
            )
            await ls.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="web:hud:1", source="web", thread_key="web:hud",
                    prompt="SECRET_PROMPT_NEEDLE",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            from nika.contracts import TaskStatus
            tasks = await ls.ledger.list_tasks_for_thread("web:hud")
            await ls.ledger.set_task_status(tasks[-1].task_id, TaskStatus.DONE)
            await _append(ls.store, tasks[-1].session_id, big)
            CONTEXT_METERS.evict(tasks[-1].session_id)

            empty = await client.get(
                "/api/threads/web:hud/context?specialist=coder"
            )
            assert empty.status_code == 200
            ed = empty.json()
            assert ed["has_session"] is False and ed["used_tokens"] == 0

            t0 = time.perf_counter()
            cold = await client.get(
                "/api/threads/web:hud/context?specialist=main"
            )
            cold_ms = (time.perf_counter() - t0) * 1000
            assert cold.status_code == 200
            cd = cold.json()
            assert cd["used_tokens"] >= 15_000
            raw = cold.text
            assert "SECRET_PROMPT_NEEDLE" not in raw
            assert "summary" not in raw

            loads = 0
            orig = ls.store.load_recovery

            async def _spy(sid: str) -> Any:
                nonlocal loads
                loads += 1
                return await orig(sid)

            ls.store.load_recovery = _spy  # type: ignore[assignment]
            warm_times: list[float] = []
            for _ in range(10):
                t1 = time.perf_counter()
                warm = await client.get(
                    "/api/threads/web:hud/context?specialist=main"
                )
                warm_times.append((time.perf_counter() - t1) * 1000)
                assert warm.json()["session_id"] == tasks[-1].session_id
            assert loads == 0
            warm_times.sort()
            assert warm_times[8] <= 25.0, (cold_ms, warm_times)

            assert ls.raw_store is not None
            plan = ls.raw_store._connection.execute(
                "EXPLAIN QUERY PLAN SELECT COALESCE(MAX(seq), 0) "
                "FROM session_events WHERE session_id = ?",
                (tasks[-1].session_id,),
            ).fetchone()
            assert "SCAN" not in str(plan[3])
        await sched.close()
    finally:
        CONTEXT_METERS.evict("s-retry")
        await ls.close()


async def test_final_event_carries_ttft_context_and_survives_compaction(
    tmp_path: Path,
) -> None:
    """AT-17: final payload persists ttft_ms + context; /history keeps it."""
    ls = build_ledger_store(tmp_path / "final.db")
    try:
        backend = _FlakyStreamBackend()
        backend.calls = 1
        router = _router_for(backend)
        deps = make_scheduler_deps(ls, router, NikaToolRuntime())
        sched = NikaScheduler(deps)
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="web:ttft:1", source="web", thread_key="web:ttft",
                prompt="hello", reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        task = await ls.ledger.get_task(tid)
        assert task is not None
        evs = await ls.ledger.list_output_events_for_tasks(
            "web:ttft", [tid], include_thread_events=False
        )
        compacted = compact_history_events(evs, kept_task_ids=frozenset({tid}))
        finals = [e for e in compacted if e.kind == "final"]
        assert len(finals) == 1
        fp = finals[0].payload
        assert isinstance(fp.get("ttft_ms"), float) and fp["ttft_ms"] >= 40
        assert fp["telemetry"].startswith("🐾 首字 ")
        assert fp["context"]["used_tokens"] >= 12_000
        assert fp["context"]["source"] == "usage+delta"
        await sched.close()
    finally:
        CONTEXT_METERS.evict("s-retry")
        await ls.close()


async def test_nonstreaming_and_empty_delta_turns_do_not_steal_prior_ttft(
    tmp_path: Path,
) -> None:
    """P1-1: turn 2/3 without visible chunks must report ttft_ms=None."""

    class _HybridBackend(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            await asyncio.sleep(0.05)
            return ModelResponse(
                content="plain turn 2", finish_reason=FinishReason.STOP
            )

        async def complete_with_preview(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
            emit: Callable[[Mapping[str, Any]], None],
        ) -> ModelResponse:
            del attempt, cancel
            await asyncio.sleep(0.05)
            if request.turn == 1:
                emit({"channel": "content", "delta": "streamed turn 1"})
                return ModelResponse(
                    content="streamed turn 1", finish_reason=FinishReason.STOP
                )
            # Turn 3: stream returns without emitting any visible chunk
            return ModelResponse(
                content="silent turn 3", finish_reason=FinishReason.STOP
            )

    ls = build_ledger_store(tmp_path / "ttft_turns.db")
    try:
        backend = _HybridBackend()
        stream_router = _router_for(backend, "fast")
        sync_router = RoutingModelProvider(
            models={
                "fast": ModelEntry(
                    alias="fast", provider="mock", model_id="m-sync"
                )
            },
            backends={"fast": backend},
            model_alias="fast",
        )
        sched = NikaScheduler(
            make_scheduler_deps(ls, stream_router, NikaToolRuntime())
        )
        finals: list[dict[str, Any]] = []
        assert sched._deps.event_bus is not None
        orig_emit = sched._deps.event_bus.emit

        async def _spy(**kw: Any) -> Any:
            ev = await orig_emit(**kw)
            if ev.kind == "final":
                finals.append(dict(ev.payload))
            return ev

        sched._deps.event_bus.emit = _spy  # type: ignore[method-assign]

        for turn in (1, 2, 3):
            sched._deps.provider = (
                sync_router if turn == 2 else stream_router
            )
            await sched.ingest(
                IngressEnvelope(
                    event_id=f"ev_tt_{turn}",
                    source="web",
                    thread_key="web:ttft_turns",
                    prompt=f"msg {turn}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()

        assert len(finals) == 3
        assert isinstance(finals[0].get("ttft_ms"), float)
        assert "首字" in finals[0]["telemetry"]
        assert "ttft_ms" not in finals[1]
        assert "首字" not in finals[1]["telemetry"]
        assert "ttft_ms" not in finals[2]
        assert "首字" not in finals[2]["telemetry"]
        await sched.close()
    finally:
        await ls.close()


async def test_cold_meter_live_usage_does_not_skip_fold_and_counts_live_steps(
    tmp_path: Path,
) -> None:
    """P1-2: cold session folds history once; live steps/turns tick per step."""
    ls = build_ledger_store(tmp_path / "cold_live.db")
    try:
        sid = "sess_cold_live"
        seed = [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                1,
                0,
                payload={"input_id": "i1", "content": "hi"},
            ),
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            _msg_ev(1, 1, "user", "hello", input_id="i1"),
            _attempt_ev(1, 1, 10_000, 500, 5_000),
            _msg_ev(1, 1, "assistant", "world"),
            NewEvent(EventType.STEP_END, 1, 1, payload={"status": "final"}),
            NewEvent(
                EventType.TURN_END, 1, 1, payload={"status": "succeeded"}
            ),
        ]
        await _append(ls.store, sid, seed)
        CONTEXT_METERS.evict(sid)
        meter = CONTEXT_METERS.meter_for(sid)
        meter.feed_surface(await ls.store.load_surface(sid))
        meter.record_live_usage(
            ModelUsage(input_tokens=20_000, output_tokens=100)
        )
        assert meter.loaded is False
        snap = await CONTEXT_METERS.snapshot_for(
            ls.store,
            sid,
            specialist="main",
            context_window=128_000,
            output_reserve=4_096,
        )
        assert meter.loaded is True
        assert snap["totals"]["turns"] == 1
        assert snap["totals"]["steps"] == 1
        assert snap["totals"]["input_tokens"] == 10_000

        # Live step starts increment once; re-fold does not double-count
        meter.record_live_step_start(2, 1)
        meter.record_live_step_start(2, 1)
        meter.record_live_step_start(2, 2)
        live = meter.snapshot(session_id=sid, specialist="main")
        assert live["totals"]["turns"] == 2
        assert live["totals"]["steps"] == 3

        extra = [
            NewEvent(EventType.TURN_START, 2, 0),
            NewEvent(EventType.STEP_START, 2, 1),
            NewEvent(EventType.STEP_START, 2, 2),
        ]
        await _append(ls.store, sid, extra)
        refolded = await CONTEXT_METERS.snapshot_for(
            ls.store,
            sid,
            specialist="main",
            context_window=128_000,
            output_reserve=4_096,
        )
        assert refolded["totals"]["turns"] == 2
        assert refolded["totals"]["steps"] == 3
    finally:
        CONTEXT_METERS.evict("sess_cold_live")
        await ls.close()


def test_anchor_uses_request_time_bytes_not_late_settled_tools() -> None:
    """P1-2c: late settled tools must not double-count prior tool bytes."""
    reg = ContextMeterRegistry()
    meter = reg.meter_for("s-anchor")
    meter.loaded = True
    meter.surface_bytes = 1_000
    # Step 2 request was built when surface was 2_000 bytes
    meter.record_invoke_start(1, 2, surface_bytes=2_000)
    # Late settled-tools feed arrives after request, advancing surface to 2_400
    meter.surface_bytes = 2_400
    meter.record_live_usage(
        ModelUsage(input_tokens=20_000, output_tokens=50), turn=1, step=2
    )
    meter.surface_bytes = 2_800
    snap = meter.snapshot(session_id="s-anchor", specialist="main")
    assert meter.anchor_bytes == 2_000
    assert snap["used_tokens"] == 20_000 + (2_800 - 2_000) // 4


async def test_fold_full_ignores_stale_seq_and_dedups_delayed_live_usage(
    tmp_path: Path,
) -> None:
    """Blind-review P1-2/P2-3: no stale fold rollback or double-counted usage."""
    ls = build_ledger_store(tmp_path / "dedup.db")
    sid = "sess_dedup"
    try:
        evs_1 = await _append(
            ls.store,
            sid,
            [
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(EventType.STEP_START, 1, 1),
                _msg_ev(1, 1, "user", "hello"),
                _attempt_ev(1, 1, 10_000, 200, 9_000),
                NewEvent(EventType.STEP_END, 1, 1),
                NewEvent(EventType.TURN_END, 1, 1),
            ],
        )
        reg = ContextMeterRegistry()
        meter = reg.meter_for(sid)
        meter.fold_full(evs_1, last_seq=evs_1[-1].seq)
        # Delayed live ATTEMPT_ENDED for the already-folded attempt is a no-op.
        meter.record_live_usage(
            ModelUsage(input_tokens=10_000, output_tokens=200),
            turn=1,
            step=1,
            attempt=1,
        )
        snap = meter.snapshot(session_id=sid, specialist="main")
        assert snap["totals"]["input_tokens"] == 10_000
        # Stale concurrent fold (seq=2 < last_seq) must not clobber state.
        meter.fold_full(evs_1[:2], last_seq=2)
        snap2 = meter.snapshot(session_id=sid, specialist="main")
        assert snap2["totals"]["input_tokens"] == 10_000
        assert snap2["updated_seq"] == evs_1[-1].seq

        # Auto-compaction at turn 2 step 1 resets anchor; a delayed live usage
        # from turn 1 step 2 must not resurrect pre-compaction watermark.
        evs_2 = await _append(
            ls.store,
            sid,
            [
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.STEP_START, 2, 1),
                NewEvent(
                    EventType.COMPACTION,
                    2,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={"summary": "brief", "source_seqs": []},
                ),
            ],
        )
        meter.fold_full(evs_2, last_seq=evs_2[-1].seq)
        assert meter.anchor_input is None
        meter.record_live_usage(
            ModelUsage(input_tokens=90_000, output_tokens=500),
            turn=1,
            step=2,
            attempt=1,
        )
        assert meter.anchor_input is None
        snap3 = meter.snapshot(session_id=sid, specialist="main")
        assert snap3["totals"]["compactions"] == 1
        assert snap3["used_tokens"] < 20_000
    finally:
        await ls.close()
