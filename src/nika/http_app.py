"""ASGI HTTP daemon built on Starlette + uvicorn.

Spec / Ownership:
- Replaces raw h11 framing with Starlette + uvicorn while preserving 100% of
  /healthz, /webhooks/feishu (fail-closed token/HMAC), and /webhooks/pocket.
- Provides reverse-proxy-friendly SSE event streaming with Last-Event-ID
  resume and heartbeat pings, ready for M1 Web/PWA auth and attachments.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .events import OutputEventBus
from .feishu import FeishuAdapter, FeishuInboundEvent
from .pocket import PocketAdapter, PocketWebhookRequest

MAX_WEBHOOK_BYTES = 1_048_576
SIGNATURE_MAX_SKEW_SECONDS = 300
SSE_HEARTBEAT_SECONDS = 15.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HttpDaemonDeps:
    """Adapters, webhook secrets, and optional event bus for ASGI app."""

    feishu_adapter: FeishuAdapter
    pocket_adapter: PocketAdapter | None = None
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    event_bus: OutputEventBus | None = None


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
    """Verify Feishu X-Lark-Signature SHA-256 HMAC and timestamp skew."""
    ts = _str_field(headers, "x-lark-request-timestamp")
    nonce = _str_field(headers, "x-lark-request-nonce")
    sig = _str_field(headers, "x-lark-signature")
    if not ts.isdigit() or not nonce or not sig:
        return False
    if abs(time.time() - int(ts)) > SIGNATURE_MAX_SKEW_SECONDS:
        return False
    prefix = f"{ts}{nonce}{encrypt_key}".encode()
    digest = hashlib.sha256(prefix + raw_body).hexdigest()
    return _bytes_eq(digest, sig)


def _verify_feishu_auth(
    deps: HttpDaemonDeps,
    headers: Mapping[str, str],
    raw_body: bytes,
    payload: Mapping[str, Any],
) -> bool:
    """Fail-closed Feishu auth: require configured secret and valid token/sig."""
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
    """Parse Feishu message or document comment event; return None if ignored."""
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


def _format_sse_event(seq: int, data: Mapping[str, Any]) -> bytes:
    encoded = json.dumps(dict(data), ensure_ascii=False)
    return f"id: {seq}\ndata: {encoded}\n\n".encode()


def _parse_after_seq(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get(
        "after_seq", "0"
    )
    return int(raw) if raw.isdigit() else 0


def _build_feishu_route(deps: HttpDaemonDeps) -> Any:
    async def handle_feishu(request: Request) -> Response:
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(body)
        if not ok:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        if not _verify_feishu_auth(deps, hdrs, body, payload):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if payload.get("type") == "url_verification":
            return JSONResponse({"challenge": _str_field(payload, "challenge")})
        parsed = _parse_feishu_event(payload)
        if parsed is None:
            return JSONResponse({"accepted": False})
        accepted = await deps.feishu_adapter.handle_event(parsed)
        return JSONResponse({"accepted": accepted})

    return handle_feishu


def _build_pocket_route(deps: HttpDaemonDeps) -> Any:
    async def handle_pocket(request: Request) -> Response:
        adapter = deps.pocket_adapter
        if adapter is None:
            return JSONResponse(
                {"error": "pocket_not_configured"}, status_code=404
            )
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        auth = request.headers.get("authorization", "")
        if not adapter.verify_bearer(auth):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        payload, ok = _parse_json_object(body)
        parsed = _parse_pocket_payload(payload) if ok else None
        if parsed is None:
            return JSONResponse(
                {"error": "invalid_pocket_payload"}, status_code=400
            )
        accepted = await adapter.accept_verified_webhook(parsed)
        if not accepted:
            return JSONResponse(
                {"error": "rejected_callback_origin"}, status_code=400
            )
        return JSONResponse({"accepted": True}, status_code=202)

    return handle_pocket


def _event_wire_dict(ev: Any) -> dict[str, Any]:
    return {
        "seq": ev.seq,
        "thread_key": ev.thread_key,
        "task_id": ev.task_id,
        "session_id": ev.session_id,
        "specialist": ev.specialist,
        "kind": ev.kind,
        "payload": dict(ev.payload),
        "created_at": ev.created_at,
    }


async def _sse_event_stream(
    bus: OutputEventBus,
    request: Request,
    thread_key: str,
    after_seq: int,
    max_events: int,
) -> AsyncIterator[bytes]:
    sent = 0
    last_seq = after_seq
    yield b": ping\n\n"
    async with bus.subscribe(thread_key) as queue:
        for ev in await bus.replay(thread_key, after_seq=last_seq):
            last_seq = ev.seq
            sent += 1
            yield _format_sse_event(ev.seq, _event_wire_dict(ev))
            if max_events and sent >= max_events:
                return
        while not max_events or sent < max_events:
            if await request.is_disconnected():
                return
            try:
                ev = await asyncio.wait_for(
                    queue.get(), timeout=SSE_HEARTBEAT_SECONDS
                )
            except TimeoutError:
                yield b": ping\n\n"
                continue
            if ev.seq <= last_seq:
                continue
            last_seq = ev.seq
            sent += 1
            yield _format_sse_event(ev.seq, _event_wire_dict(ev))


def _build_sse_route(deps: HttpDaemonDeps) -> Any:
    async def handle_stream(request: Request) -> Response:
        bus = deps.event_bus
        if bus is None:
            return JSONResponse(
                {"error": "event_bus_not_configured"}, status_code=503
            )
        thread_key = str(request.path_params["thread_key"])
        after_seq = _parse_after_seq(request)
        raw_limit = request.query_params.get("limit", "")
        max_events = int(raw_limit) if raw_limit.isdigit() else 0
        return StreamingResponse(
            _sse_event_stream(bus, request, thread_key, after_seq, max_events),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return handle_stream


def create_http_app(deps: HttpDaemonDeps) -> Starlette:
    """Build the Starlette ASGI application for webhooks and SSE streams."""

    async def handle_healthz(request: Request) -> Response:
        del request
        return JSONResponse({"status": "ok", "service": "nika"})

    routes = [
        Route("/healthz", handle_healthz, methods=["GET"]),
        Route("/webhooks/feishu", _build_feishu_route(deps), methods=["POST"]),
        Route("/webhooks/pocket", _build_pocket_route(deps), methods=["POST"]),
        Route(
            "/api/threads/{thread_key:path}/events",
            _build_sse_route(deps),
            methods=["GET"],
        ),
    ]
    return Starlette(routes=routes)


class NikaHttpServer:
    """In-loop uvicorn ASGI server exposing Starlette routes on host:port."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps
        self._app = create_http_app(deps)
        self._server: uvicorn.Server | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None

    @property
    def app(self) -> Starlette:
        """Expose underlying Starlette ASGI app for in-process testing."""
        return self._app

    async def start(self, host: str = "127.0.0.1", port: int = 8787) -> int:
        """Bind TCP socket, launch uvicorn on current loop, return bound port."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.set_inheritable(True)
        bound_port = int(sock.getsockname()[1])
        config = uvicorn.Config(
            self._app,
            host=host,
            port=bound_port,
            log_level="warning",
            lifespan="off",
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
        server = uvicorn.Server(config)
        self._socket = sock
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        for _ in range(100):
            if server.started or self._serve_task.done():
                break
            await asyncio.sleep(0.01)
        if not server.started:
            await self.close()
            raise RuntimeError("uvicorn server failed to start")
        return bound_port

    async def close(self) -> None:
        """Gracefully shut down uvicorn and close listening socket."""
        if self._server is not None:
            self._server.should_exit = True
        if self._serve_task is not None:
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(self._serve_task, timeout=5.0)
            self._serve_task = None
        if self._socket is not None:
            with suppress(OSError):
                self._socket.close()
            self._socket = None
        self._server = None
