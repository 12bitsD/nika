"""Inbound Feishu and Pocket webhook route handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .http_errors import (
    ERR_INVALID_JSON,
    ERR_INVALID_POCKET_PAYLOAD,
    ERR_PAYLOAD_TOO_LARGE,
    ERR_POCKET_NOT_CONFIGURED,
    ERR_REJECTED_CALLBACK_ORIGIN,
    ERR_UNAUTHORIZED,
    MAX_WEBHOOK_BYTES,
)
from .http_io import _parse_json_object, _read_bounded_body, _str_field
from .webhook_ingress import (
    _parse_feishu_event,
    _parse_pocket_payload,
    _verify_feishu_auth,
)

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


def _build_feishu_route(deps: HttpDaemonDeps) -> Any:
    async def handle_feishu(request: Request) -> Response:
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        if not _verify_feishu_auth(deps, hdrs, body, payload):
            return JSONResponse({"error": ERR_UNAUTHORIZED}, status_code=401)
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
                {"error": ERR_POCKET_NOT_CONFIGURED}, status_code=404
            )
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        auth = request.headers.get("authorization", "")
        if not adapter.verify_bearer(auth):
            return JSONResponse({"error": ERR_UNAUTHORIZED}, status_code=401)
        payload, ok = _parse_json_object(body)
        parsed = _parse_pocket_payload(payload) if ok else None
        if parsed is None:
            return JSONResponse(
                {"error": ERR_INVALID_POCKET_PAYLOAD}, status_code=400
            )
        accepted = await adapter.accept_verified_webhook(parsed)
        if not accepted:
            return JSONResponse(
                {"error": ERR_REJECTED_CALLBACK_ORIGIN}, status_code=400
            )
        return JSONResponse({"accepted": True}, status_code=202)

    return handle_pocket
