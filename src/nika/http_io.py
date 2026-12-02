"""Bounded Starlette request body and multipart readers."""

from __future__ import annotations

from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.types import Message

from .parsing import parse_ascii_uint


class _PayloadTooLargeError(MultiPartException):
    """Abort multipart parsing as soon as the streamed body crosses its cap."""


def _content_length_exceeds(request: Request, max_bytes: int) -> bool:
    raw = request.headers.get("content-length", "").strip()
    if not raw:
        return False
    declared = parse_ascii_uint(raw)
    return declared is None or declared > max_bytes


async def _read_bounded_body(
    request: Request, max_bytes: int
) -> tuple[bytes, bool]:
    if _content_length_exceeds(request, max_bytes):
        return b"", False
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return b"", False
        body.extend(chunk)
    return bytes(body), True


def _bounded_multipart_request(request: Request, max_bytes: int) -> Request:
    received = [0]

    async def _receive() -> Message:
        message = await request.receive()
        if message["type"] == "http.request":
            received[0] += len(message.get("body", b""))
            if received[0] > max_bytes:
                raise _PayloadTooLargeError("payload_too_large")
        return message

    scope = dict(request.scope)
    scope.pop("app", None)
    return Request(scope, _receive)
