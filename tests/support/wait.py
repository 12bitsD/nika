"""Bounded condition polling to replace fixed settle sleeps in async tests."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def wait_until(
    pred: Callable[[], T | Awaitable[T]],
    timeout_sec: float = 5.0,
    *,
    interval: float = 0.02,
    desc: str = "condition",
) -> T:
    """Poll pred (sync or async) until truthy; raise TimeoutError on deadline."""
    deadline = time.monotonic() + timeout_sec
    while True:
        result = pred()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out after {timeout_sec:.1f}s waiting for {desc}"
            )
        await asyncio.sleep(min(interval, remaining))
