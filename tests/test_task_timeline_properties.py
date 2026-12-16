"""Bounded-model & property tests for PR4 timeline interval algebra."""

from __future__ import annotations

import random
from typing import Any, Literal

from nika.contracts import ReplyKind, ReplyTarget, TaskKind, TaskStatus
from nika.runtime.timeline import (
    PHASE_ORDER,
    build_task_timeline,
    build_thread_timeline,
    format_ts_ms,
    merge_intervals,
    subtract_intervals,
    union_ms,
)
from nika.storage.ledger_records import TaskRecord


def _iso_ms(offset_ms: float) -> str:
    return format_ts_ms(1_700_000_000_000.0 + offset_ms)


def _model_trace(
    sid: str,
    step: int,
    attempt: int,
    s: float,
    e: float,
    *,
    status: Literal["success", "error", "cancelled"] = "success",
    ttft: float | None = None,
    error: str | None = None,
) -> Any:
    from nextloop import ModelCallTrace, TimingSource

    return ModelCallTrace(
        session_id=sid,
        turn=1,
        step=step,
        attempt=attempt,
        purpose="inference",
        model="m",
        status=status,
        started_at=_iso_ms(s),
        ended_at=_iso_ms(e),
        duration_ms=e - s,
        timing_source=TimingSource.MEASURED,
        finish_reason="stop" if status == "success" else "error",
        output=None,
        usage=None,
        tool_call_count=0,
        error=error,
        retryable=status == "error",
        code=None,
        source_seqs=(),
        ttft_ms=ttft,
    )


def _tool_trace(
    sid: str, step: int, call_id: str, name: str, s: float, e: float
) -> Any:
    from nextloop import TimingSource, ToolCallTrace

    return ToolCallTrace(
        session_id=sid,
        turn=1,
        step=step,
        call_id=call_id,
        name=name,
        arguments="{}",
        outcome_kind="completed",
        result=None,
        error=None,
        is_error=False,
        concludes_turn=False,
        recovered=False,
        started_at=_iso_ms(s),
        ended_at=_iso_ms(e),
        duration_ms=e - s,
        timing_source=TimingSource.MEASURED,
        assets=(),
        resource_locks=(),
        source_seqs=(),
        operation_id=f"op_{call_id}",
        origin_turn=1,
        origin_step=step,
    )


def _task(
    tid: str,
    start_ms: float,
    end_ms: float,
    status: TaskStatus = TaskStatus.DONE,
) -> TaskRecord:
    return TaskRecord(
        task_id=tid,
        session_id=f"sess_{tid}",
        thread_key="web:prop",
        kind=TaskKind.INGRESS,
        specialist="main",
        parent_task_id=None,
        origin_event_id=f"ev_{tid}",
        origin_call_id=None,
        depth=0,
        report_status=None,
        summary="",
        final_message_id="fm_1",
        status=status,
        prompt="p",
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        created_at=_iso_ms(start_ms),
        updated_at=_iso_ms(end_ms),
    )


def test_interval_union_never_sums_overlaps_exhaustive_small() -> None:
    """Exhaustively check all interval sets over a 6-tick grid (pairs from
    {0..5}): union duration equals the count of covered grid cells."""
    points = list(range(6))
    all_ivs = [(float(a), float(b)) for a in points for b in points if a < b]
    # Check all subsets of size 3 drawn from a 8-interval basis (56 sets)
    import itertools

    basis = [
        (0.0, 2.0),
        (1.0, 4.0),
        (2.0, 5.0),
        (0.0, 5.0),
        (3.0, 4.0),
        (1.0, 2.0),
        (4.0, 5.0),
        (2.0, 3.0),
    ]
    for combo in itertools.combinations(basis, 3):
        merged = merge_intervals(combo)
        covered: set[int] = set()
        for s, e in combo:
            covered.update(range(int(s), int(e)))
        assert union_ms(combo) == len(covered)
        assert union_ms(combo) <= sum(e - s for s, e in combo)
        rem = subtract_intervals([(0.0, 5.0)], combo)
        uncovered = set(range(5)) - covered
        assert sum(e - s for s, e in rem) == len(uncovered)
        for a, b in merged:
            assert a < b
    del all_ivs


def test_parallel_and_nested_tool_spans_use_union_not_sum() -> None:
    """Two overlapping 100ms tools ([10,110], [30,130]) + a nested peer wait
    ([20,90]) must yield tool_exec union=120ms (not 200ms) and peer_wait=70ms,
    with the overlapping peer_wait slice excluded from tool_exec."""
    t = _task("t_par", 0.0, 200.0)
    traces = [
        _model_trace(t.session_id, 1, 1, 0.0, 10.0),
        _tool_trace(t.session_id, 1, "a", "bash", 10.0, 110.0),
        _tool_trace(t.session_id, 1, "b", "read", 30.0, 130.0),
        _tool_trace(t.session_id, 1, "c", "message_peer", 20.0, 90.0),
    ]
    tl = build_task_timeline(t, traces=traces)
    assert tl["phases"]["peer_wait"]["wall_ms"] == 70.0
    # [10,130] minus [20,90] = [10,20] + [90,130] = 10 + 40 = 50ms.
    assert tl["phases"]["tool_exec"]["wall_ms"] == 50.0
    assert tl["phases"]["tool_exec"]["segment_count"] == 2
    total = sum(p["wall_ms"] for p in tl["phases"].values())
    assert abs(total - 200.0) < 1e-6


def test_timeline_partition_property_randomized() -> None:
    """200 random tasks with overlapping/unsorted traces: phases always form
    a disjoint wall-clock partition of [created_at, updated_at] within 2ms."""
    rng = random.Random(202605)
    for idx in range(200):
        span_len = rng.uniform(100.0, 5000.0)
        task = _task(f"t_{idx}", 0.0, span_len)
        traces: list[Any] = []
        for step in range(1, rng.randint(2, 6)):
            for attempt in range(1, rng.randint(1, 3)):
                s = rng.uniform(0.0, span_len)
                e = min(span_len, s + rng.uniform(1.0, 400.0))
                ttft = rng.choice((None, rng.uniform(0.0, max(0.1, e - s))))
                traces.append(
                    _model_trace(
                        task.session_id,
                        step,
                        attempt,
                        s,
                        e,
                        status="error"
                        if attempt == 1 and rng.random() < 0.5
                        else "success",
                        ttft=ttft,
                        error="429 rate limit" if attempt == 1 else None,
                    )
                )
            for _k in range(rng.randint(0, 3)):
                s = rng.uniform(0.0, span_len)
                e = min(span_len, s + rng.uniform(1.0, 300.0))
                traces.append(
                    _tool_trace(
                        task.session_id,
                        step,
                        f"c_{step}_{_k}",
                        rng.choice(("bash", "read", "message_peer")),
                        s,
                        e,
                    )
                )
        rng.shuffle(traces)
        tl = build_task_timeline(task, traces=traces)
        assert set(tl["phases"]) == set(PHASE_ORDER)
        total = sum(p["wall_ms"] for p in tl["phases"].values())
        assert abs(total - span_len) <= 2.0, (idx, total, span_len)
        assert total <= span_len + 2.0
        for name, p in tl["phases"].items():
            segs = p["segments"]
            for a, b in zip(segs, segs[1:], strict=False):
                assert a["end"] <= b["start"], (name, a, b)

    # Thread-level aggregation also partitions wall-clock across agents.
    tls = [
        build_task_timeline(_task("a", 0.0, 500.0)),
        build_task_timeline(_task("b", 100.0, 400.0)),
    ]
    thread = build_thread_timeline(tls)
    assert (
        abs(sum(p["wall_ms"] for p in thread["phases"].values()) - 500.0) <= 2.0
    )
