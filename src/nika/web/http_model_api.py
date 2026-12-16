"""Authenticated model catalog CRUD and live gateway discovery APIs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.im.webhook_ingress import (
    _parse_json_object,
    _read_bounded_body,
    _str_field,
)
from nika.model_catalog import DEFAULT_CONTEXT_WINDOW, normalize_context_window

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON

_MAX_MODEL_JSON_BYTES = 65_536

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


def _resolve_model_router(deps: HttpDaemonDeps) -> Any | None:
    """Resolve the live RoutingModelProvider (supports post-SIGHUP swaps)."""
    raw = deps.model_router
    router = raw() if callable(raw) else raw
    if router is not None and hasattr(router, "describe_models"):
        return router
    sched_deps = getattr(deps.scheduler, "_deps", None)
    fallback = getattr(sched_deps, "provider", None) if sched_deps else None
    if fallback is not None and hasattr(fallback, "describe_models"):
        return fallback
    return None


def _unavailable() -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": "model_routing_unavailable"}, status_code=503
    )


async def _json_payload(
    request: Request,
) -> tuple[dict[str, Any], Response | None]:
    raw_body, within_limit = await _read_bounded_body(
        request, _MAX_MODEL_JSON_BYTES
    )
    if not within_limit:
        return {}, JSONResponse({"error": "payload_too_large"}, status_code=413)
    payload, ok = _parse_json_object(raw_body)
    if not ok:
        return {}, JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
    return dict(payload), None


def _optional_float_field(
    payload: dict[str, Any], key: str
) -> float | None:
    if key not in payload or payload[key] is None or payload[key] == "":
        return None
    raw = payload[key]
    if isinstance(raw, bool):
        raise ValueError(f"invalid number for {key}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid number for {key}") from exc
    if not (val == val and abs(val) != float("inf")) or val < 0.0:
        raise ValueError(f"invalid number for {key}")
    return val


def _context_window_field(payload: dict[str, Any]) -> int:
    raw = payload.get(
        "context_window",
        payload.get("context_size", DEFAULT_CONTEXT_WINDOW),
    )
    if raw in (None, ""):
        return DEFAULT_CONTEXT_WINDOW
    return normalize_context_window(raw)


class ModelCatalogApi:
    """CRUD endpoints for ~/.nika/model_catalog.toml with live hot-apply."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    def _guard(self, request: Request) -> tuple[Any | None, Response | None]:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return None, deny
        router = _resolve_model_router(self._deps)
        if router is None:
            return None, _unavailable()
        return router, None

    async def list_models(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        role = request.query_params.get("specialist", "main").strip() or "main"
        current = router.for_specialist(role, "fast").describe_models()
        return JSONResponse(
            {"ok": True, **router.catalog_info(), "current": current}
        )

    async def list_remote_models(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        provider = request.query_params.get("provider", "")
        try:
            models = await router.fetch_remote_models(provider)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        except Exception:  # noqa: BLE001
            return JSONResponse(
                {"ok": False, "error": "gateway_unreachable"}, status_code=502
            )
        return JSONResponse({"ok": True, "models": models})

    async def upsert_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        alias = str(request.path_params["alias"])
        try:
            info = await router.upsert_model(
                alias,
                model_id=_str_field(payload, "model_id"),
                provider=_str_field(payload, "provider"),
                vision=bool(payload.get("vision", False)),
                fallback=_str_field(payload, "fallback"),
                input_cost_per_1m=_optional_float_field(
                    payload, "input_cost_per_1m"
                ),
                output_cost_per_1m=_optional_float_field(
                    payload, "output_cost_per_1m"
                ),
                cached_input_cost_per_1m=_optional_float_field(
                    payload, "cached_input_cost_per_1m"
                ),
                context_window=_context_window_field(payload),
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse(
            {"ok": True, "saved": info, **router.catalog_info()}
        )

    @staticmethod
    def _dreaming_payload(router: Any) -> dict[str, Any]:
        base_alias = (
            router.configured_alias("dreaming")
            if hasattr(router, "configured_alias")
            else router._graph.base_default
        )
        role_router = router.for_specialist("dreaming", base_alias)
        info = role_router.describe_models()
        store = getattr(role_router, "_route_store", None)
        configured = (store.get("dreaming") if store is not None else "") or (
            "default"
        )
        return {
            "ok": True,
            "specialist": "dreaming",
            "alias": info["model"],
            "configured_alias": configured,
            "override": bool(info.get("override")),
            "model_id": info.get("model_id", info["model"]),
            "default": base_alias,
            "available": info.get("available", []),
        }

    async def get_dreaming_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        return JSONResponse(self._dreaming_payload(router))

    async def set_dreaming_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        if "alias" not in payload or not isinstance(
            payload["alias"], str
        ):
            return JSONResponse(
                {"ok": False, "error": "alias must be a string"},
                status_code=400,
            )
        alias = payload["alias"].strip() or "default"
        base_alias = (
            router.configured_alias("dreaming")
            if hasattr(router, "configured_alias")
            else router._graph.base_default
        )
        role_router = router.for_specialist("dreaming", base_alias)
        try:
            role_router.switch_model(alias)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse(self._dreaming_payload(router))

    async def remove_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        alias = str(request.path_params["alias"])
        try:
            await router.remove_model(alias)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, **router.catalog_info()})

    async def set_default_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        try:
            info = router.set_default_model(_str_field(payload, "alias"))
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, **info})

    def routes(self) -> list[Route]:
        return [
            Route("/api/models", self.list_models, methods=["GET"]),
            Route(
                "/api/models/remote",
                self.list_remote_models,
                methods=["GET"],
            ),
            Route(
                "/api/models/default",
                self.set_default_model,
                methods=["POST"],
            ),
            Route(
                "/api/models/dreaming",
                self.get_dreaming_model,
                methods=["GET"],
            ),
            Route(
                "/api/models/dreaming",
                self.set_dreaming_model,
                methods=["POST"],
            ),
            Route(
                "/api/models/{alias}",
                self.upsert_model,
                methods=["PUT"],
            ),
            Route(
                "/api/models/{alias}",
                self.remove_model,
                methods=["DELETE"],
            ),
        ]
