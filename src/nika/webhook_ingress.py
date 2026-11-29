"""Bounded HTTP input, webhook authentication, and payload decoding."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any, Protocol

from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.types import Message

from .feishu import FeishuInboundEvent
from .pocket import PocketWebhookRequest

SIGNATURE_MAX_SKEW_SECONDS = 300


class _PayloadTooLargeError(MultiPartException):
    """Abort multipart parsing as soon as the streamed body crosses its cap."""


class _FeishuAuthDeps(Protocol):
    @property
    def feishu_verification_token(self) -> str: ...

    @property
    def feishu_encrypt_key(self) -> str: ...


def _str_field(mapping: Mapping[str, Any], key: str) -> str:
    val = mapping.get(key)
    return val.strip() if isinstance(val, str) else ""


def _bytes_eq(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _parse_json_object(raw: bytes) -> tuple[dict[str, Any], bool]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}, False
    if isinstance(parsed, dict):
        return parsed, True
    return {}, False


def _parse_ascii_uint(raw: str, *, max_digits: int = 12) -> int | None:
    if (
        not raw
        or len(raw) > max_digits
        or not raw.isascii()
        or not raw.isdigit()
    ):
        return None
    return int(raw)


def _content_length_exceeds(request: Request, max_bytes: int) -> bool:
    raw = request.headers.get("content-length", "").strip()
    if not raw:
        return False
    declared = _parse_ascii_uint(raw)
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


def _extract_feishu_token(payload: Mapping[str, Any]) -> str:
    hdr = payload.get("header")
    if isinstance(hdr, Mapping):
        tok = _str_field(hdr, "token")
        if tok:
            return tok
    return _str_field(payload, "token")


def _verify_lark_signature(
    encrypt_key: str, headers: Mapping[str, str], raw_body: bytes
) -> bool:
    ts = _str_field(headers, "x-lark-request-timestamp")
    nonce = _str_field(headers, "x-lark-request-nonce")
    sig = _str_field(headers, "x-lark-signature")
    timestamp = _parse_ascii_uint(ts)
    if timestamp is None or not nonce or not sig:
        return False
    if abs(time.time() - timestamp) > SIGNATURE_MAX_SKEW_SECONDS:
        return False
    prefix = f"{ts}{nonce}{encrypt_key}".encode()
    digest = hashlib.sha256(prefix + raw_body).hexdigest()
    return _bytes_eq(digest, sig)


def _verify_feishu_auth(
    deps: _FeishuAuthDeps,
    headers: Mapping[str, str],
    raw_body: bytes,
    payload: Mapping[str, Any],
) -> bool:
    if not deps.feishu_encrypt_key and not deps.feishu_verification_token:
        return False
    if payload.get("type") == "url_verification":
        if not deps.feishu_verification_token:
            return False
        return _bytes_eq(
            _extract_feishu_token(payload), deps.feishu_verification_token
        )
    if deps.feishu_encrypt_key and not _verify_lark_signature(
        deps.feishu_encrypt_key, headers, raw_body
    ):
        return False
    if deps.feishu_verification_token:
        return _bytes_eq(
            _extract_feishu_token(payload), deps.feishu_verification_token
        )
    return True


def _extract_msg_text(raw_content: Any) -> str:
    if not isinstance(raw_content, str):
        return ""
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return raw_content
    return _str_field(parsed, "text") if isinstance(parsed, Mapping) else ""


def _parse_comment_event(
    ev: Mapping[str, Any], actor: str
) -> FeishuInboundEvent | None:
    doc_tok = _str_field(ev, "doc_token") or _str_field(ev, "file_token")
    cid = _str_field(ev, "comment_id")
    mid = _str_field(ev, "message_id") or cid
    text = _str_field(ev, "text") or _str_field(ev, "reply_text")
    raw_anc = ev.get("anchor_paragraphs")
    anchors = (
        tuple(x for x in raw_anc if isinstance(x, str))
        if isinstance(raw_anc, list)
        else ()
    )
    if not doc_tok or not cid or not actor:
        return None
    return FeishuInboundEvent(
        message_id=mid,
        actor_id=actor,
        chat_id=doc_tok,
        comment_id=cid,
        doc_token=doc_tok,
        anchor_paragraphs=anchors,
        text=text,
    )


def _parse_feishu_event(
    payload: Mapping[str, Any],
) -> FeishuInboundEvent | None:
    ev = payload.get("event")
    if not isinstance(ev, Mapping):
        return None
    sender = ev.get("sender")
    sid = sender.get("sender_id") if isinstance(sender, Mapping) else None
    actor = (
        _str_field(sid, "open_id")
        if isinstance(sid, Mapping)
        else _str_field(ev, "actor_id")
    )
    msg = ev.get("message")
    if not isinstance(msg, Mapping):
        return _parse_comment_event(ev, actor)
    mid = _str_field(msg, "message_id")
    cid = _str_field(msg, "chat_id")
    tid = _str_field(msg, "thread_id") or _str_field(msg, "root_id")
    if not mid or not cid or not actor:
        return None
    return FeishuInboundEvent(
        message_id=mid,
        actor_id=actor,
        chat_id=cid,
        thread_id=tid,
        text=_extract_msg_text(msg.get("content", "")),
    )


def _parse_pocket_payload(
    payload: Mapping[str, Any],
) -> PocketWebhookRequest | None:
    keys = (
        "delivery_id",
        "todo_id",
        "agent_id",
        "prompt",
        "scheduled_for",
        "result_callback_url",
        "callback_token",
    )
    vals = [_str_field(payload, k) for k in keys]
    if not all(vals):
        return None
    return PocketWebhookRequest(
        delivery_id=vals[0],
        todo_id=vals[1],
        agent_id=vals[2],
        prompt=vals[3],
        scheduled_for=vals[4],
        result_callback_url=vals[5],
        callback_token=vals[6],
    )
