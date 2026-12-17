"""Outbox retry classification, bounded-attempt policy, and delivery honesty."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

import httpx

MAX_OUTBOX_ATTEMPTS = 5

_HTTP_STATUS_PREFIX = (
    r"(?:https?(?:/\d(?:\.\d)?)?[\s:]+|status(?:[\s_]*code)?[\s:=]+)"
)
_PERMANENT_HTTP_RE = re.compile(
    rf"\b{_HTTP_STATUS_PREFIX}(400|401|403|404|410|413|414|422)\b",
    re.IGNORECASE,
)
_RETRYABLE_429_RE = re.compile(rf"\b{_HTTP_STATUS_PREFIX}429\b", re.IGNORECASE)
_PERMANENT_FEISHU_CODES = frozenset(
    {
        "230001",  # invalid parameter
        "230002",  # parameter missing/invalid
        "230006",  # bot not in chat / no permission to send
        "230011",  # chat_id invalid or bot not in group
        "230027",  # lack of tenant/im scope permission
        "99991661",
        "99991663",
        "99991664",
        "99991668",
    }
)
_PERMANENT_KEYWORDS = (
    "invalid chat_id",
    "invalid param",
    "bad request",
    "unauthorized",
    "forbidden",
    "permission denied",
    "bot not in",
    "chat not found",
)


@dataclass(frozen=True, slots=True)
class OutboxFailure:
    """Classified outbound failure and whether the row must stop retrying."""

    category: str  # permanent | ambiguous | retryable
    terminal: bool
    detail: str


def _status_category(status: object, code: object) -> str:
    if status is not None:
        code_int = int(str(status)) if str(status).isdigit() else 0
        if code_int in (408, 429):
            return "retryable"
        if 400 <= code_int < 500:
            return "permanent"
    if code is not None and str(code) in _PERMANENT_FEISHU_CODES:
        return "permanent"
    return ""


def _is_lost_confirmation(exc: BaseException, low: str) -> bool:
    return (
        isinstance(exc, TimeoutError | asyncio.TimeoutError)
        or "timed out" in low
        or "timeout" in low
        or "ack lost" in low
    )


def _is_permanent_text(raw: str, low: str) -> bool:
    if _PERMANENT_HTTP_RE.search(raw):
        return True
    if any(k in low for k in _PERMANENT_KEYWORDS):
        return True
    codes = re.findall(r"\b\d{5,8}\b", raw)
    return any(c in _PERMANENT_FEISHU_CODES for c in codes)


def classify_outbox_error(exc: BaseException) -> str:
    """Classify a transport exception: permanent | ambiguous | retryable."""
    raw = str(exc)
    low = raw.lower()
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    by_meta = _status_category(status, getattr(exc, "code", None))
    if by_meta:
        return by_meta
    if _is_lost_confirmation(exc, low):
        return "ambiguous"
    if isinstance(exc, httpx.TransportError):
        # Transport failures (disconnects, partial reads, DNS/connect errors)
        # are never permanent even when the message mentions byte counts like
        # "404 bytes" that look like HTTP status codes.
        return "retryable"
    if (
        _RETRYABLE_429_RE.search(raw)
        or "too many requests" in low
        or "rate limit" in low
    ):
        return "retryable"
    if _is_permanent_text(raw, low):
        return "permanent"
    return "retryable"


def classify_outbox_failure(
    exc: BaseException, *, attempts: int, remote_dedup: bool = False
) -> OutboxFailure:
    """Decide retryability and build a diagnosable record for the outbox row."""
    category = classify_outbox_error(exc)
    msg = f"{type(exc).__name__}: {exc}"
    dedup_note = (
        "remote dedup enabled"
        if remote_dedup
        else "no remote dedup; external delivery is at-most-once per attempt"
    )
    if category == "permanent":
        return OutboxFailure(
            category="permanent",
            terminal=True,
            detail=(
                f"[permanent] {msg} "
                "(terminal: permanent rejection; check parameters/permissions)"
            ),
        )
    if attempts >= MAX_OUTBOX_ATTEMPTS:
        extra = (
            "; delivery unknown — remote may have accepted "
            "before confirmation "
            f"was lost ({dedup_note})"
            if category == "ambiguous"
            else f"; {dedup_note}"
        )
        return OutboxFailure(
            category=category,
            terminal=True,
            detail=(
                f"[exhausted:{category}] {msg} "
                f"(terminal: attempts {attempts}/{MAX_OUTBOX_ATTEMPTS}){extra}"
            ),
        )
    return OutboxFailure(
        category=category,
        terminal=False,
        detail=(
            f"[{category}] {msg} "
            f"(attempt {attempts}/{MAX_OUTBOX_ATTEMPTS}; {dedup_note})"
        ),
    )
