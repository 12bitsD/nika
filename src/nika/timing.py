"""Lightweight chain-stage latency observation (no-op unless a hook is set)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

TimingHook = Callable[[str, float], None]
_hook: TimingHook | None = None


def set_timing_hook(hook: TimingHook | None) -> TimingHook | None:
    """Install a `(stage, elapsed_ms)` callback and return the previous hook."""
    global _hook
    previous = _hook
    _hook = hook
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
