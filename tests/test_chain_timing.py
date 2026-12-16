"""Unit tests for lightweight chain timing hooks and aggregation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from nika.timing import (
    observe,
    observe_ms,
    observe_turn_traces,
    set_timing_hook,
    set_turn_trace_hook,
)
from tests.support.chain_timing import (
    ChainTimingCollector,
    compare_baseline,
    merge_shards,
    top_stages,
)


async def test_timing_hook_observes_sync_and_async_blocks() -> None:
    seen: list[tuple[str, float]] = []
    previous = set_timing_hook(lambda stage, ms: seen.append((stage, ms)))
    try:
        with observe("ledger.write"):
            await asyncio.sleep(0)
        observe_ms("turn.queue_wait", 12.5)
    finally:
        set_timing_hook(previous)

    assert [s for s, _ in seen] == ["ledger.write", "turn.queue_wait"]
    assert all(ms >= 0 for _, ms in seen)
    assert seen[1][1] == 12.5

    set_timing_hook(None)
    try:
        with observe("disabled"):
            pass
    finally:
        set_timing_hook(previous)
    assert len(seen) == 2


def test_chain_timing_summary_and_baseline_comparison(tmp_path: Path) -> None:
    collector = ChainTimingCollector()
    for ms in (1.0, 2.0, 3.0, 10.0):
        collector.record("ledger.read", ms)
    collector.record("ingress.accept", 5.0)

    shard = collector.write_shard(tmp_path / "d", "main")
    out = tmp_path / "chain_timings.json"
    summary = merge_shards([shard], out)
    assert json.loads(out.read_text(encoding="utf-8")) == summary
    assert summary["ledger.read"] == {
        "count": 4,
        "p50_ms": 2.0,
        "p95_ms": 10.0,
        "max_ms": 10.0,
    }
    ranked = top_stages(summary)
    assert [stage for stage, _ in ranked] == ["ledger.read", "ingress.accept"]

    baseline = {
        "ledger.read": {"count": 4, "p50_ms": 1.0, "p95_ms": 4.0, "max_ms": 5.0}
    }
    notes = compare_baseline(summary, baseline, warn_ratio=1.25)
    assert len(notes) == 2
    assert "ledger.read" in notes[0]
    assert "+150%" in notes[0]
    assert "ingress.accept: new stage" in notes[1]


async def test_ledger_emits_chain_timing_stages(tmp_path: Path) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
    from tests.support import build_ledger_store

    seen: list[str] = []
    previous = set_timing_hook(lambda stage, _ms: seen.append(stage))
    storage = build_ledger_store(tmp_path / "timing.db")
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_timing_1",
                "web",
                "web:timing",
                "hello",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await storage.ledger.ensure_thread(
            thread_key="web:timing", source="web"
        )
        await storage.ledger.get_task(dec.task.task_id)
        await storage.ledger.read_snapshot(lambda _conn, seq: seq)
    finally:
        set_timing_hook(previous)
        await storage.close()

    assert "ingress.accept" in seen
    assert "ledger.write" in seen
    assert "ledger.read" in seen


def test_turn_trace_hook_forwards_existing_traces_once() -> None:
    from nextloop import ModelCallTrace, TimingSource, ToolCallTrace, TurnTrace

    tool = ToolCallTrace(
        session_id="s_trace",
        turn=1,
        step=1,
        call_id="c1",
        name="read",
        arguments="{}",
        outcome_kind="completed",
        result="ok",
        error=None,
        is_error=False,
        concludes_turn=False,
        recovered=False,
        started_at=None,
        ended_at=None,
        duration_ms=4.5,
        timing_source=TimingSource.MEASURED,
    )
    model = ModelCallTrace(
        session_id="s_trace",
        turn=1,
        step=1,
        attempt=1,
        purpose="inference",
        model="m1",
        status="success",
        started_at=None,
        ended_at=None,
        duration_ms=120.0,
        timing_source=TimingSource.MEASURED,
        finish_reason="stop",
        output="done",
        usage=None,
        tool_call_count=0,
        error=None,
        retryable=False,
        code=None,
        ttft_ms=35.0,
    )
    turn = TurnTrace(
        session_id="s_trace",
        turn=1,
        status="succeeded",
        step_count=1,
        model_call_count=1,
        tool_call_count=1,
        rejected_batch_count=0,
        compaction_count=0,
        usage=None,
        final_content="done",
        final_message_id="fm1",
        error=None,
        recovered=False,
        started_at=None,
        ended_at=None,
        duration_ms=150.0,
        timing_source=TimingSource.MEASURED,
        model_calls=(model,),
        tool_calls=(tool,),
    )
    collector = ChainTimingCollector()
    prev = set_turn_trace_hook(collector.record_turn)
    try:
        observe_turn_traces([tool, model, turn])
        observe_turn_traces([turn])
    finally:
        set_turn_trace_hook(prev)

    summary = collector.summary()
    assert summary["turn.total"]["count"] == 1
    assert summary["model.call"]["max_ms"] == 120.0
    assert summary["model.ttft"]["max_ms"] == 35.0
    assert summary["tool.call"]["max_ms"] == 4.5


async def test_recovery_wait_is_separate_from_normal_queue_wait(
    tmp_path: Path,
) -> None:
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import build_ledger_store, make_scheduler_deps

    class _QuickProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: object,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    seen: list[tuple[str, float]] = []
    prev = set_timing_hook(lambda stage, ms: seen.append((stage, ms)))
    storage = build_ledger_store(tmp_path / "recovery_timing.db")
    runtime = NikaToolRuntime()
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_before_restart",
                "web",
                "web:recover_timing",
                "queued before restart",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None

        restarted = NikaScheduler(
            make_scheduler_deps(storage, _QuickProvider(), runtime)
        )
        try:
            await restarted.recover()
            await asyncio.wait_for(restarted.drain(), timeout=10)

            await restarted.ingest(
                IngressEnvelope(
                    "ev_after_restart",
                    "web",
                    "web:recover_timing",
                    "fresh in-process turn",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await asyncio.wait_for(restarted.drain(), timeout=10)
        finally:
            await restarted.close()
    finally:
        set_timing_hook(prev)
        await storage.close()

    stages = [stage for stage, _ in seen]
    assert "turn.recovery_settle" in stages
    assert "turn.recovery_wait" in stages
    assert "turn.queue_wait" in stages


def test_parallel_worker_shards_merge_without_losing_samples(
    tmp_path: Path,
) -> None:
    shard_dir = tmp_path / "chain_timings.d"
    workers: list[Path] = []
    for idx in range(4):
        collector = ChainTimingCollector()
        collector.record("ledger.write", float(idx + 1))
        workers.append(collector.write_shard(shard_dir, f"sess-gw{idx}"))

    out = tmp_path / "chain_timings.json"
    summary = merge_shards(workers, out)
    assert summary["ledger.write"] == {
        "count": 4,
        "p50_ms": 2.0,
        "p95_ms": 4.0,
        "max_ms": 4.0,
    }
    assert len({p.name for p in workers}) == 4
    assert not list(shard_dir.glob("*.tmp"))
    assert not list(tmp_path.glob("*.tmp"))
