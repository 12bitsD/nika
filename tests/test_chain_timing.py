"""Unit tests for lightweight chain timing hooks and aggregation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from nika.timing import observe, observe_ms, set_timing_hook
from tests.support.chain_timing import (
    ChainTimingCollector,
    compare_baseline,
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

    out = tmp_path / "chain_timings.json"
    summary = collector.write_json(out)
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
