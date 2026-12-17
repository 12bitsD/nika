"""Request-scope markers shared between core workflows and model routing."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

COMPACTION_REQUEST_ACTIVE: ContextVar[bool] = ContextVar(
    "nika_compaction_request_active", default=False
)


@contextmanager
def compaction_request_scope() -> Iterator[None]:
    """Mark outbound calls as compaction so explicit output budgets win."""
    token = COMPACTION_REQUEST_ACTIVE.set(True)
    try:
        yield
    finally:
        COMPACTION_REQUEST_ACTIVE.reset(token)


def is_compaction_request() -> bool:
    """Return True when executing inside a compaction request scope."""
    return COMPACTION_REQUEST_ACTIVE.get()
