"""Authenticated HTTP adapter for DSH market discovery and conversion."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.skills.plugin_market import PluginMarket, UpstreamNetworkError

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON, ERR_PAYLOAD_TOO_LARGE

_MAX_PLUGIN_JSON_BYTES = 32 * 1024


class PluginSettingsApi:
    """Serve market sources, package inspection, and confirmed installation."""

    def __init__(self, deps: Any) -> None:
        self._deps = deps
        self._cached_market: PluginMarket | None = (
            deps.plugin_market
            if isinstance(getattr(deps, "plugin_market", None), PluginMarket)
            else None
        )

    def _market(self) -> PluginMarket | Response:
        if self._cached_market is not None:
            return self._cached_market
        admin = self._deps.skill_admin
        home = getattr(admin, "home_dir", None)
        if home is None:
            return JSONResponse(
                {"ok": False, "error": "plugins_unavailable"}, status_code=503
            )
        self._cached_market = PluginMarket(Path(home), skill_admin=admin)
        return self._cached_market

    @staticmethod
    def _error(exc: Exception) -> JSONResponse:
        if isinstance(exc, UpstreamNetworkError):
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=502
            )
        if isinstance(exc, (ValueError, PermissionError)):
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse(
            {"ok": False, "error": "插件服务暂时不可用"}, status_code=502
        )

    async def _payload(self, request: Request) -> Mapping[str, Any] | Response:
        raw, within = await _read_bounded_body(request, _MAX_PLUGIN_JSON_BYTES)
        if not within:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(raw)
        return (
            payload
            if ok
            else JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        )

    async def get_sources(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        market = self._market()
        if isinstance(market, Response):
            return market
        return JSONResponse({"ok": True, "sources": market.sources()})

    async def post_source(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        payload = await self._payload(request)
        if isinstance(payload, Response):
            return payload
        try:
            market = self._market()
            if isinstance(market, Response):
                return market
            sources = market.add_source(str(payload.get("source") or ""))
            return JSONResponse({"ok": True, "sources": sources})
        except (
            ValueError,
            PermissionError,
            OSError,
            UpstreamNetworkError,
        ) as exc:
            return self._error(exc)

    async def get_market(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        source = request.query_params.get("source", "").strip()
        try:
            market = self._market()
            if isinstance(market, Response):
                return market
            return JSONResponse(await market.market(source))
        except (
            ValueError,
            PermissionError,
            OSError,
            UpstreamNetworkError,
        ) as exc:
            return self._error(exc)

    async def post_inspect(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        payload = await self._payload(request)
        if isinstance(payload, Response):
            return payload
        try:
            market = self._market()
            if isinstance(market, Response):
                return market
            return JSONResponse(
                await market.inspect(
                    source=str(payload.get("source") or ""),
                    name=str(payload.get("name") or ""),
                    version=str(payload.get("version") or ""),
                )
            )
        except (
            ValueError,
            PermissionError,
            OSError,
            UpstreamNetworkError,
        ) as exc:
            return self._error(exc)

    async def post_install(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        payload = await self._payload(request)
        if isinstance(payload, Response):
            return payload
        roles = payload.get("roles") or ["main"]
        if not isinstance(roles, list) or not all(
            isinstance(role, str) for role in roles
        ):
            return JSONResponse(
                {"ok": False, "error": "roles 必须是字符串数组"},
                status_code=400,
            )
        try:
            market = self._market()
            if isinstance(market, Response):
                return market
            return JSONResponse(
                market.install(str(payload.get("plan_id") or ""), roles)
            )
        except (
            ValueError,
            PermissionError,
            OSError,
            UpstreamNetworkError,
        ) as exc:
            return self._error(exc)

    async def post_discard(self, request: Request) -> Response:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        payload = await self._payload(request)
        if isinstance(payload, Response):
            return payload
        market = self._market()
        if isinstance(market, Response):
            return market
        return JSONResponse(market.discard(str(payload.get("plan_id") or "")))

    def routes(self) -> list[Route]:
        return [
            Route("/api/plugins/sources", self.get_sources, methods=["GET"]),
            Route("/api/plugins/sources", self.post_source, methods=["POST"]),
            Route("/api/plugins/market", self.get_market, methods=["GET"]),
            Route("/api/plugins/inspect", self.post_inspect, methods=["POST"]),
            Route("/api/plugins/install", self.post_install, methods=["POST"]),
            Route("/api/plugins/discard", self.post_discard, methods=["POST"]),
        ]
