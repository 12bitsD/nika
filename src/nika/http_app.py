"""ASGI HTTP daemon built on Starlette + uvicorn.

Spec / Ownership:
- Hosts /healthz, /webhooks/feishu, /webhooks/pocket, single-user cookie auth
  (/auth/*), responsive Web/PWA SPA (/, /manifest.webmanifest, /sw.js), and
  fail-closed client APIs (/api/status, /api/threads/*, /api/attachments/*).
- Respects X-Forwarded-Proto for Secure cookies and supports Last-Event-ID SSE
  resume with heartbeat pings.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from .attachments import (
    DEFAULT_ATTACHMENT_MIME_TYPE,
    DEFAULT_UPLOAD_FILENAME,
    MAX_ATTACHMENT_BYTES,
    AttachmentStore,
)
from .auth import SESSION_COOKIE_NAME, SingleUserAuth, is_https_request
from .contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpeakerContext,
    TaskStatus,
)
from .db import NikaLedger
from .events import _SSE_REPLAY_PAGE_SIZE, OutputEventBus
from .feishu import FeishuAdapter
from .pocket import PocketAdapter
from .scheduler import NikaScheduler
from .web_ui import load_web_asset
from .webhook_ingress import (
    SIGNATURE_MAX_SKEW_SECONDS as SIGNATURE_MAX_SKEW_SECONDS,
)
from .webhook_ingress import (
    _bounded_multipart_request as _bounded_multipart_request,
)
from .webhook_ingress import (
    _bytes_eq as _bytes_eq,
)
from .webhook_ingress import (
    _content_length_exceeds as _content_length_exceeds,
)
from .webhook_ingress import (
    _extract_feishu_token as _extract_feishu_token,
)
from .webhook_ingress import (
    _extract_msg_text as _extract_msg_text,
)
from .webhook_ingress import (
    _parse_ascii_uint as _parse_ascii_uint,
)
from .webhook_ingress import (
    _parse_comment_event as _parse_comment_event,
)
from .webhook_ingress import (
    _parse_feishu_event as _parse_feishu_event,
)
from .webhook_ingress import (
    _parse_json_object as _parse_json_object,
)
from .webhook_ingress import (
    _parse_pocket_payload as _parse_pocket_payload,
)
from .webhook_ingress import (
    _PayloadTooLargeError as _PayloadTooLargeError,
)
from .webhook_ingress import (
    _read_bounded_body as _read_bounded_body,
)
from .webhook_ingress import (
    _str_field as _str_field,
)
from .webhook_ingress import (
    _verify_feishu_auth as _verify_feishu_auth,
)
from .webhook_ingress import (
    _verify_lark_signature as _verify_lark_signature,
)

MAX_WEBHOOK_BYTES = 1_048_576
MAX_LOGIN_BYTES = 16 * 1024
MULTIPART_OVERHEAD_BYTES = 64 * 1024
SSE_HEARTBEAT_SECONDS = 15.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HttpDaemonDeps:
    """Adapters, secrets, auth, and runtime services injected into ASGI app."""

    feishu_adapter: FeishuAdapter
    pocket_adapter: PocketAdapter | None = None
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    event_bus: OutputEventBus | None = None
    auth: SingleUserAuth | None = None
    scheduler: NikaScheduler | None = None
    ledger: NikaLedger | None = None
    attachments: AttachmentStore | None = None
    status_provider: Callable[[], dict[str, Any]] | None = None
    trusted_proxies: frozenset[str] = frozenset({"127.0.0.1", "::1"})


def _client_ip(request: Request, trusted_proxies: frozenset[str]) -> str:
    peer = request.client.host if request.client else "127.0.0.1"
    if peer not in trusted_proxies:
        return peer
    hops = [
        hop.strip()
        for hop in request.headers.get("x-forwarded-for", "").split(",")
        if hop.strip()
    ]
    for hop in reversed(hops):
        if hop not in trusted_proxies:
            return hop
    return hops[0] if hops else peer


def _require_web_auth(
    deps: HttpDaemonDeps, request: Request
) -> Response | None:
    if deps.auth is None:
        return JSONResponse({"error": "auth_not_configured"}, status_code=503)
    tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not deps.auth.verify_token(tok):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return None


def _format_sse_event(seq: int, data: Mapping[str, Any]) -> bytes:
    encoded = json.dumps(dict(data), ensure_ascii=False)
    return f"id: {seq}\ndata: {encoded}\n\n".encode()


def _parse_after_seq(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get(
        "after_seq", "0"
    )
    return _parse_ascii_uint(raw) or 0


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


async def _live_sse_event_stream(
    request: Request,
    queue: asyncio.Queue[Any],
    last_seq: int,
    max_events: int,
) -> AsyncIterator[bytes]:
    sent = 0
    cursor = last_seq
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
        if ev.seq <= cursor:
            continue
        cursor = ev.seq
        sent += 1
        yield _format_sse_event(ev.seq, _event_wire_dict(ev))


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
        while True:
            page = await bus.replay(
                thread_key, after_seq=last_seq, limit=_SSE_REPLAY_PAGE_SIZE
            )
            for ev in page:
                last_seq = ev.seq
                sent += 1
                yield _format_sse_event(ev.seq, _event_wire_dict(ev))
                if max_events and sent >= max_events:
                    return
            if len(page) < _SSE_REPLAY_PAGE_SIZE:
                break
        remaining = max_events - sent if max_events else 0
        async for chunk in _live_sse_event_stream(
            request, queue, last_seq, remaining
        ):
            yield chunk


def _build_feishu_route(deps: HttpDaemonDeps) -> Any:
    async def handle_feishu(request: Request) -> Response:
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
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
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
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


def _auth_routes(deps: HttpDaemonDeps) -> list[Route]:
    async def handle_login(request: Request) -> Response:
        if deps.auth is None:
            return JSONResponse(
                {"error": "auth_not_configured"}, status_code=503
            )
        body, within_limit = await _read_bounded_body(request, MAX_LOGIN_BYTES)
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(body)
        if not ok:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        res = await deps.auth.login_async(
            _client_ip(request, deps.trusted_proxies),
            str(payload.get("password", "")),
        )
        if not res.ok:
            return JSONResponse(
                {"error": res.error}, status_code=res.status_code
            )
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            res.token,
            httponly=True,
            secure=is_https_request(hdrs, request.url.scheme),
            samesite="lax",
        )
        return resp

    async def handle_logout(request: Request) -> Response:
        if deps.auth is not None:
            deps.auth.logout(request.cookies.get(SESSION_COOKIE_NAME, ""))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp

    async def handle_me(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        return JSONResponse({"authenticated": True})

    return [
        Route("/auth/login", handle_login, methods=["POST"]),
        Route("/auth/logout", handle_logout, methods=["POST"]),
        Route("/auth/me", handle_me, methods=["GET"]),
    ]


def _resolve_attachment_refs(
    deps: HttpDaemonDeps, raw_ids: Any
) -> tuple[Any, ...]:
    if deps.attachments is None or not isinstance(raw_ids, list):
        return ()
    out = []
    for aid in raw_ids:
        ref = deps.attachments.get_ref(str(aid))
        if ref is not None:
            out.append(ref)
    return tuple(out)


def _resolve_message_attachments(
    deps: HttpDaemonDeps, text: str, raw_ids: Any
) -> tuple[tuple[Any, ...], Response | None]:
    if raw_ids is not None and not isinstance(raw_ids, list):
        return (), JSONResponse(
            {"error": "invalid_attachment_ids"}, status_code=400
        )
    if raw_ids and deps.attachments is None:
        return (), JSONResponse(
            {"error": "attachments_unavailable"}, status_code=503
        )
    refs = _resolve_attachment_refs(deps, raw_ids)
    if isinstance(raw_ids, list) and len(refs) != len(raw_ids):
        return (), JSONResponse(
            {"error": "attachment_not_found"}, status_code=404
        )
    if not text and not refs:
        return (), JSONResponse({"error": "empty_message"}, status_code=400)
    return refs, None


async def _dispatch_web_message(
    deps: HttpDaemonDeps, tk: str, payload: Mapping[str, Any]
) -> Response:
    assert deps.scheduler is not None
    text = _str_field(payload, "text")
    refs, attachment_error = _resolve_message_attachments(
        deps, text, payload.get("attachment_ids")
    )
    if attachment_error is not None:
        return attachment_error
    active = (
        await deps.ledger.get_active_task(tk)
        if deps.ledger is not None
        else None
    )
    if active is not None and active.status in (
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
    ):
        steer_text = text or (
            "[附件: " + ", ".join(r.filename for r in refs) + "]"
        )
        res = await deps.scheduler.apply_control(
            ControlAction(
                action=ControlActionKind.STEER,
                thread_key=tk,
                source="web",
                actor_id="web_owner",
                text=steer_text,
            )
        )
        return JSONResponse({"ok": res["ok"], "steered": True})
    tid = await deps.scheduler.ingest(
        IngressEnvelope(
            event_id=f"web:{tk}:{time.time_ns()}",
            source=IngressSource.WEB,
            thread_key=tk,
            prompt=text or "[附件]",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            actor_id="web_owner",
            speaker=SpeakerContext(actor_id="web_owner", is_owner=True),
            attachments=refs,
            requested_specialist=_str_field(payload, "specialist") or None,
            requested_workspace=_str_field(payload, "workspace") or None,
        )
    )
    return JSONResponse({"ok": True, "task_id": tid, "steered": False})


def _client_thread_routes(deps: HttpDaemonDeps) -> list[Route]:
    async def list_threads(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"threads": []})
        src = request.query_params.get("source") or None
        inc = request.query_params.get("include_archived") in ("1", "true")
        rows = await deps.ledger.list_threads(source=src, include_archived=inc)
        return JSONResponse(
            {
                "threads": [
                    {
                        "thread_key": r.thread_key,
                        "source": r.source,
                        "workspace": r.workspace,
                        "active_task_id": r.active_task_id,
                        "last_specialist": r.last_specialist,
                        "archived_at": r.archived_at,
                        "updated_at": r.updated_at,
                    }
                    for r in rows
                ]
            }
        )

    async def get_history(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"events": []})
        tk = str(request.path_params["thread_key"])
        after = _parse_after_seq(request)
        evs = await deps.ledger.list_output_events(tk, after_seq=after)
        return JSONResponse({"events": [_event_wire_dict(e) for e in evs]})

    async def post_message(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        payload, ok = _parse_json_object(await request.body())
        if not ok:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        return await _dispatch_web_message(
            deps, str(request.path_params["thread_key"]), payload
        )

    async def post_control(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        payload, ok = _parse_json_object(await request.body())
        if not ok:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        raw_act = _str_field(payload, "action").lower()
        try:
            kind = ControlActionKind(raw_act)
        except ValueError:
            return JSONResponse({"error": "invalid_action"}, status_code=400)
        res = await deps.scheduler.apply_control(
            ControlAction(
                action=kind,
                thread_key=str(request.path_params["thread_key"]),
                source="web",
                actor_id="web_owner",
                text=_str_field(payload, "text"),
                approval_id=_str_field(payload, "approval_id"),
                decision=_str_field(payload, "decision"),
            )
        )
        return JSONResponse(res)

    async def stream_events(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.event_bus is None:
            return JSONResponse(
                {"error": "event_bus_not_configured"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        after = _parse_after_seq(request)
        raw_lim = request.query_params.get("limit", "")
        lim = _parse_ascii_uint(raw_lim) or 0
        return StreamingResponse(
            _sse_event_stream(deps.event_bus, request, tk, after, lim),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return [
        Route("/api/threads", list_threads, methods=["GET"]),
        Route(
            "/api/threads/{thread_key:path}/history",
            get_history,
            methods=["GET"],
        ),
        Route(
            "/api/threads/{thread_key:path}/messages",
            post_message,
            methods=["POST"],
        ),
        Route(
            "/api/threads/{thread_key:path}/control",
            post_control,
            methods=["POST"],
        ),
        Route(
            "/api/threads/{thread_key:path}/events",
            stream_events,
            methods=["GET"],
        ),
    ]


async def _store_attachment_form(
    deps: HttpDaemonDeps, form: FormData
) -> Response:
    file_obj = form.get("file")
    if file_obj is None or not hasattr(file_obj, "read"):
        return JSONResponse({"error": "missing_file"}, status_code=400)
    content = await file_obj.read(MAX_ATTACHMENT_BYTES + 1)
    if len(content) > MAX_ATTACHMENT_BYTES:
        return JSONResponse({"error": "payload_too_large"}, status_code=413)
    sess_key = str(form.get("session_key", "web"))
    filename = str(
        getattr(file_obj, "filename", DEFAULT_UPLOAD_FILENAME)
        or DEFAULT_UPLOAD_FILENAME
    )
    mime = str(
        getattr(file_obj, "content_type", DEFAULT_ATTACHMENT_MIME_TYPE)
        or DEFAULT_ATTACHMENT_MIME_TYPE
    )
    if deps.attachments is None:
        return JSONResponse(
            {"error": "attachments_unavailable"}, status_code=503
        )
    try:
        ref = await asyncio.to_thread(
            deps.attachments.save_bytes, sess_key, filename, mime, content
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=413)
    return JSONResponse(
        {
            "attachment_id": ref.attachment_id,
            "kind": ref.kind,
            "filename": ref.filename,
            "mime_type": ref.mime_type,
            "size_bytes": ref.size_bytes,
            "url": f"/api/attachments/{ref.attachment_id}",
        }
    )


def _attachment_and_status_routes(deps: HttpDaemonDeps) -> list[Route]:
    async def handle_status(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        info = deps.status_provider() if deps.status_provider else {"ok": True}
        return JSONResponse(info)

    async def upload_att(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.attachments is None:
            return JSONResponse(
                {"error": "attachments_unavailable"}, status_code=503
            )
        max_request_bytes = MAX_ATTACHMENT_BYTES + MULTIPART_OVERHEAD_BYTES
        if _content_length_exceeds(request, max_request_bytes):
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        bounded_request = _bounded_multipart_request(
            request, max_request_bytes
        )
        form: FormData | None = None
        try:
            form = await bounded_request.form()
            return await _store_attachment_form(deps, form)
        except _PayloadTooLargeError:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        except MultiPartException as exc:
            return JSONResponse({"detail": exc.message}, status_code=400)
        finally:
            if form is not None:
                await form.close()

    async def download_att(request: Request) -> Response:
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.attachments is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        att_id = str(request.path_params["attachment_id"])
        ref = deps.attachments.get_ref(att_id)
        if ref is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            path = deps.attachments.resolve_path(ref)
        except FileNotFoundError:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return FileResponse(
            path,
            media_type=ref.mime_type,
            filename=ref.filename,
        )

    return [
        Route("/api/status", handle_status, methods=["GET"]),
        Route("/api/attachments", upload_att, methods=["POST"]),
        Route(
            "/api/attachments/{attachment_id:str}",
            download_att,
            methods=["GET"],
        ),
    ]


def create_http_app(deps: HttpDaemonDeps) -> Starlette:
    """Build Starlette ASGI app for webhooks, Web/PWA UI, auth, and APIs."""

    async def handle_healthz(request: Request) -> Response:
        del request
        return JSONResponse({"status": "ok", "service": "nika"})

    async def handle_index(request: Request) -> Response:
        del request
        return HTMLResponse(load_web_asset("index.html"))

    async def handle_manifest(request: Request) -> Response:
        del request
        return Response(
            load_web_asset("manifest.webmanifest"),
            media_type="application/manifest+json",
        )

    async def handle_sw(request: Request) -> Response:
        del request
        return Response(
            load_web_asset("sw.js"), media_type="application/javascript"
        )

    routes: list[Route] = [
        Route("/", handle_index, methods=["GET"]),
        Route("/manifest.webmanifest", handle_manifest, methods=["GET"]),
        Route("/sw.js", handle_sw, methods=["GET"]),
        Route("/healthz", handle_healthz, methods=["GET"]),
        Route("/webhooks/feishu", _build_feishu_route(deps), methods=["POST"]),
        Route("/webhooks/pocket", _build_pocket_route(deps), methods=["POST"]),
        *_auth_routes(deps),
        *_attachment_and_status_routes(deps),
        *_client_thread_routes(deps),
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

    async def start(self, host: str, port: int) -> int:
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
            forwarded_allow_ips=",".join(sorted(self._deps.trusted_proxies)),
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
        serve_task = self._serve_task
        sock = self._socket
        try:
            if self._server is not None:
                self._server.should_exit = True
            if serve_task is not None:
                try:
                    await asyncio.wait_for(serve_task, timeout=5.0)
                except TimeoutError:
                    logger.warning("Timed out stopping HTTP server")
                    serve_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await serve_task
                except asyncio.CancelledError:
                    logger.debug("HTTP serve task cancelled during shutdown")
                except Exception:
                    logger.exception("HTTP serve task failed during shutdown")
        finally:
            if serve_task is not None and not serve_task.done():
                serve_task.cancel()
            if sock is not None:
                with suppress(OSError):
                    sock.close()
            self._serve_task = None
            self._socket = None
            self._server = None
