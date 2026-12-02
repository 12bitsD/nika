"""Single-user cookie authentication guard and /auth/* routes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .auth import SESSION_COOKIE_NAME, is_https_request
from .http_errors import (
    ERR_AUTH_NOT_CONFIGURED,
    ERR_INVALID_JSON,
    ERR_PAYLOAD_TOO_LARGE,
    ERR_UNAUTHORIZED,
)
from .http_io import _read_bounded_body
from .parsing import parse_json_object

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

MAX_LOGIN_BYTES = 16 * 1024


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
        return JSONResponse({"error": ERR_AUTH_NOT_CONFIGURED}, status_code=503)
    tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not deps.auth.verify_token(tok):
        return JSONResponse({"error": ERR_UNAUTHORIZED}, status_code=401)
    return None


def _auth_routes(deps: HttpDaemonDeps) -> list[Route]:
    async def handle_login(request: Request) -> Response:
        if deps.auth is None:
            return JSONResponse(
                {"error": ERR_AUTH_NOT_CONFIGURED}, status_code=503
            )
        body, within_limit = await _read_bounded_body(request, MAX_LOGIN_BYTES)
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = parse_json_object(body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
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
