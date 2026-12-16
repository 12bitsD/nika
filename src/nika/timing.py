"""Lightweight chain-stage latency observation (no-op unless a hook is set)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nextloop import TraceRecord, TurnTrace

TimingHook = Callable[[str, float], None]
TurnTraceHook = Callable[[str, int, list[tuple[str, float]]], None]
_hook: TimingHook | None = None
_turn_trace_hook: TurnTraceHook | None = None


def set_timing_hook(hook: TimingHook | None) -> TimingHook | None:
    """Install a `(stage, elapsed_ms)` callback and return the previous hook."""
    global _hook
    previous = _hook
    _hook = hook
    return previous


def set_turn_trace_hook(hook: TurnTraceHook | None) -> TurnTraceHook | None:
    """Install a `(session_id, turn, samples)` sink fed by projected traces."""
    global _turn_trace_hook
    previous = _turn_trace_hook
    _turn_trace_hook = hook
    return previous


def observe_ms(stage: str, elapsed_ms: float) -> None:
    """Report an externally measured span in milliseconds."""
    if _hook is not None:
        _hook(stage, elapsed_ms)


@contextmanager
def observe(stage: str) -> Iterator[None]:
    """Measure a sync or async block's wall time when a hook is installed."""
    if _hook is None:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        observe_ms(stage, (time.perf_counter() - start) * 1000.0)


def _turn_trace_samples(trace: TurnTrace) -> list[tuple[str, float]]:
    samples: list[tuple[str, float]] = []
    if trace.duration_ms is not None:
        samples.append(("turn.total", float(trace.duration_ms)))
    for call in trace.model_calls:
        if call.duration_ms is not None:
            samples.append(("model.call", float(call.duration_ms)))
        if call.ttft_ms is not None:
            samples.append(("model.ttft", float(call.ttft_ms)))
    for tool in trace.tool_calls:
        if tool.duration_ms is not None:
            samples.append(("tool.call", float(tool.duration_ms)))
    return samples


def observe_turn_traces(traces: Sequence[TraceRecord]) -> None:
    """Forward durations from already-projected nextloop turn/model/tool traces."""
    if _turn_trace_hook is None:
        return
    from nextloop import TurnTrace

    latest: TurnTrace | None = None
    for trace in traces:
        if isinstance(trace, TurnTrace):
            latest = trace
    if latest is not None:
        samples = _turn_trace_samples(latest)
        if samples:
            _turn_trace_hook(latest.session_id, latest.turn, samples)
