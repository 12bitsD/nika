"""Authenticated ChatGPT OAuth sign-in endpoints for the settings UI."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.error_view import redact_error_text
from nika.im.webhook_ingress import (
    _parse_json_object,
    _read_bounded_body,
)

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON, ERR_PAYLOAD_TOO_LARGE
from .http_model_api import _json_payload, _resolve_model_router

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

logger = logging.getLogger(__name__)

_MAX_LOGIN_BODY_BYTES = 16_384


def _error_status(exc: BaseException) -> int:
    raw = getattr(exc, "status_code", 400)
    code = int(raw) if isinstance(raw, int) else 400
    return code if 400 <= code < 600 else 400


class ChatGPTAuthApi:
    """OAuth flow state and credential lifecycle for Sign in with ChatGPT."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps
        self._provider_synced = False

    def _router_guard(
        self, request: Request
    ) -> tuple[Any | None, Response | None]:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return None, deny
        router = _resolve_model_router(self._deps)
        if router is None or not hasattr(router, "chatgpt_login_manager"):
            return None, JSONResponse(
                {"ok": False, "error": "model_routing_unavailable"},
                status_code=503,
            )
        return router, None

    async def _ensure_provider_synced(self, router: Any) -> None:
        if self._provider_synced or not router.auth_store.has_credentials():
            return
        try:
            await router.ensure_chatgpt_provider()
            self._provider_synced = True
        except Exception:
            logger.exception("Failed to register chatgpt provider overlay")

    async def get_auth_status(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        manager = router.chatgpt_login_manager()
        snap = manager.snapshot()
        if snap["status"] == "connected":
            await self._ensure_provider_synced(router)
        return JSONResponse(
            {
                "ok": True,
                **router.auth_store.status(),
                "login_status": snap["status"],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def start_login(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        payload: dict[str, Any] = {}
        body, within_limit = await _read_bounded_body(
            request, _MAX_LOGIN_BODY_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        if body.strip():
            parsed, ok = _parse_json_object(body)
            if not ok:
                return JSONResponse(
                    {"error": ERR_INVALID_JSON}, status_code=400
                )
            payload = dict(parsed)
        force_consent = bool(payload.get("force_consent", False))
        self._provider_synced = False
        try:
            result = await router.chatgpt_login_manager().start(
                force_consent=force_consent
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": redact_error_text(str(exc))},
                status_code=_error_status(exc),
            )
        return JSONResponse({"ok": True, **result})

    async def login_status(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        snap = router.chatgpt_login_manager().snapshot()
        if snap["status"] == "connected":
            await self._ensure_provider_synced(router)
        return JSONResponse(
            {"ok": True, **snap}, headers={"Cache-Control": "no-store"}
        )

    async def complete_login(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        callback_url = str(payload.get("callback_url", "")).strip()
        try:
            result = await router.chatgpt_login_manager().complete_callback_url(
                callback_url
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": redact_error_text(str(exc))},
                status_code=_error_status(exc),
            )
        if result.get("ok"):
            await self._ensure_provider_synced(router)
            return JSONResponse(result)
        return JSONResponse(result, status_code=400)

    async def cancel_login(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        await router.chatgpt_login_manager().cancel()
        return JSONResponse({"ok": True, "status": "idle"})

    async def logout(self, request: Request) -> Response:
        router, err = self._router_guard(request)
        if err is not None or router is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        await router.chatgpt_login_manager().cancel()
        revocation = await router.auth_store.revoke_and_clear()
        self._provider_synced = False
        await router._rebuild_provider_backends("chatgpt")
        return JSONResponse(
            {
                "ok": True,
                "connected": False,
                "revocation_confirmed": revocation["revocation_confirmed"],
                "message": revocation["message"],
            }
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/auth/chatgpt", self.get_auth_status, methods=["GET"]),
            Route(
                "/api/auth/chatgpt/login", self.start_login, methods=["POST"]
            ),
            Route(
                "/api/auth/chatgpt/login/status",
                self.login_status,
                methods=["GET"],
            ),
            Route(
                "/api/auth/chatgpt/login/complete",
                self.complete_login,
                methods=["POST"],
            ),
            Route(
                "/api/auth/chatgpt/login/cancel",
                self.cancel_login,
                methods=["POST"],
            ),
            Route(
                "/api/auth/chatgpt/logout", self.logout, methods=["POST"]
            ),
        ]
