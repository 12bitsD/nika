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
from nika.model_catalog import (
    DEFAULT_CONTEXT_WINDOW,
    normalize_context_window,
    normalize_max_output_tokens,
)

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON

_MAX_MODEL_JSON_BYTES = 65_536
_DEFAULT_ROUTE_ROLES = (
    "main",
    "coder",
    "eval",
    "doc_research",
    "top_talent",
    "dreaming",
)

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


def _route_roles(router: Any) -> tuple[str, ...]:
    configured = getattr(getattr(router, "_graph", None), "configured_aliases", {})
    extras = (
        sorted(str(r) for r in configured if r not in _DEFAULT_ROUTE_ROLES)
        if isinstance(configured, dict)
        else []
    )
    return (*_DEFAULT_ROUTE_ROLES, *extras)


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


def _max_output_tokens_field(payload: dict[str, Any]) -> int | None:
    if "max_output_tokens" not in payload:
        return None
    raw_cap = payload.get("max_output_tokens")
    if isinstance(raw_cap, bool):
        raise ValueError(
            "max_output_tokens must be a positive integer or null"
        )
    if raw_cap is None or raw_cap == "" or raw_cap == 0:
        return 0
    return normalize_max_output_tokens(raw_cap)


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
        current = router.for_specialist(role).describe_models()
        return JSONResponse(
            {"ok": True, **router.catalog_info(), "current": current}
        )

    async def list_remote_models(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        provider = request.query_params.get("provider", "")
        try:
            if hasattr(router, "fetch_remote_models_detailed"):
                details = await router.fetch_remote_models_detailed(provider)
                models = [str(d["id"]) for d in details]
            else:
                models = await router.fetch_remote_models(provider)
                details = [
                    {
                        "id": m,
                        "display_name": m,
                        "context_window": None,
                        "vision": False,
                    }
                    for m in models
                ]
        except ValueError as exc:
            raw_status = getattr(exc, "status_code", 400)
            status = (
                raw_status
                if isinstance(raw_status, int) and 400 <= raw_status < 600
                else 400
            )
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=status
            )
        except Exception:  # noqa: BLE001
            return JSONResponse(
                {"ok": False, "error": "gateway_unreachable"}, status_code=502
            )
        return JSONResponse(
            {"ok": True, "models": models, "details": details},
            headers={"Cache-Control": "no-store"},
        )

    async def upsert_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        alias = str(request.path_params["alias"])
        try:
            cap = _max_output_tokens_field(payload)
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
                max_output_tokens=cap,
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
        role_router = router.for_specialist("dreaming")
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
        role_router = router.for_specialist("dreaming")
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

    async def list_providers(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        return JSONResponse(
            router.list_providers(), headers={"Cache-Control": "no-store"}
        )

    async def upsert_provider(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        name = str(request.path_params["name"])
        raw_timeout = payload.get("timeout_seconds")
        try:
            timeout = (
                None if raw_timeout in (None, "") else float(raw_timeout)
            )
            params = payload.get("parameters")
            saved = await router.upsert_provider(
                name,
                protocol=_str_field(payload, "protocol"),
                base_url=_str_field(payload, "base_url"),
                api_key=(
                    str(payload["api_key"])
                    if payload.get("api_key") is not None
                    else None
                ),
                api_key_env=(
                    str(payload["api_key_env"])
                    if payload.get("api_key_env") is not None
                    else None
                ),
                auth=_str_field(payload, "auth"),
                timeout_seconds=timeout,
                parameters=params if isinstance(params, dict) else None,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "saved": saved})

    async def remove_provider(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        name = str(request.path_params["name"])
        try:
            await router.remove_provider(name)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True})

    async def test_model(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        alias = _str_field(payload, "alias")
        if not alias:
            return JSONResponse(
                {"ok": False, "error": "alias is required"}, status_code=400
            )
        try:
            result = await router.test_model(alias)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse(result)

    async def get_model_routes(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        return JSONResponse(
            {"ok": True, "routes": router.routes_info(_route_roles(router))},
            headers={"Cache-Control": "no-store"},
        )

    async def set_model_route(self, request: Request) -> Response:
        router, err = self._guard(request)
        if err is not None or router is None:
            return err or _unavailable()
        payload, bad = await _json_payload(request)
        if bad is not None:
            return bad
        specialist = _str_field(payload, "specialist")
        if not specialist:
            return JSONResponse(
                {"ok": False, "error": "specialist is required"},
                status_code=400,
            )
        try:
            routes = router.set_specialist_route(
                specialist,
                _str_field(payload, "alias"),
                _route_roles(router),
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "routes": routes})

    def routes(self) -> list[Route]:
        return [
            Route("/api/providers", self.list_providers, methods=["GET"]),
            Route(
                "/api/providers/{name}",
                self.upsert_provider,
                methods=["PUT"],
            ),
            Route(
                "/api/providers/{name}",
                self.remove_provider,
                methods=["DELETE"],
            ),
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
                "/api/models/routes", self.get_model_routes, methods=["GET"]
            ),
            Route(
                "/api/models/routes", self.set_model_route, methods=["POST"]
            ),
            Route("/api/models/test", self.test_model, methods=["POST"]),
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
