"""Authenticated Feishu IM settings, diagnostics, and hot-reconnect APIs."""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.config import load_nika_config
from nika.im.im_health import build_im_diagnostics
from nika.im.webhook_ingress import (
    _parse_json_object,
    _read_bounded_body,
    _str_field,
)
from nika.im_settings import ImSettings, ImSettingsStore

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON

_MAX_IM_JSON_BYTES = 65_536

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


def _credential_summary(deps: HttpDaemonDeps) -> tuple[str, bool, str]:
    provider = getattr(deps, "im_credential_probe", None)
    if callable(provider):
        app_id, has_secret, owner = provider()
        return str(app_id), bool(has_secret), str(owner)
    return "", False, ""


def _bridge_snapshot(deps: HttpDaemonDeps) -> dict[str, Any]:
    probe = getattr(deps, "im_bridge_status", None)
    if callable(probe):
        return dict(probe())
    return {"connected": False, "card_actions_ready": False, "mode": ""}


def _status_payload(
    deps: HttpDaemonDeps, store: ImSettingsStore
) -> dict[str, Any]:
    s = store.load()
    app_id, has_secret, detected_owner = _credential_summary(deps)
    bridge = _bridge_snapshot(deps)
    cfg = load_nika_config(store._path.parent / "config.toml")
    mode = s.ws_transport or cfg.feishu.ws_transport
    owner = s.owner_open_id or cfg.feishu.owner_open_id or detected_owner
    diagnostics = build_im_diagnostics(
        enabled=s.enabled,
        ws_transport=mode,
        owner_open_id=owner,
        app_id=app_id,
        has_app_secret=has_secret,
        lark_cli_installed=shutil.which("lark-cli") is not None,
        bridge_connected=bool(bridge.get("connected")),
        card_actions_ready=bool(bridge.get("card_actions_ready")),
    )
    return {
        "ok": True,
        "settings": {
            "enabled": s.enabled,
            "ws_transport": mode,
            "owner_open_id": owner,
            "allowlist": list(s.allowlist),
            "home_thread_key": s.home_thread_key,
            "home_channel_id": s.home_channel_id,
            "burst_enabled": s.burst_enabled,
            "burst_window_ms": s.burst_window_ms,
        },
        "bridge": bridge,
        **diagnostics,
    }


def _allowlist_from(
    payload: Mapping[str, Any], cur: tuple[str, ...]
) -> tuple[str, ...]:
    raw = payload.get("allowlist")
    if raw is None:
        return cur
    if isinstance(raw, str):
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if isinstance(raw, list):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    raise ValueError("allowlist must be a list or comma-separated string")


def _merge_settings(cur: ImSettings, payload: Mapping[str, Any]) -> ImSettings:
    return replace(
        cur,
        enabled=bool(payload.get("enabled", cur.enabled)),
        ws_transport=(
            _str_field(payload, "ws_transport")
            if "ws_transport" in payload
            else cur.ws_transport
        ),
        owner_open_id=(
            _str_field(payload, "owner_open_id")
            if "owner_open_id" in payload
            else cur.owner_open_id
        ),
        allowlist=_allowlist_from(payload, cur.allowlist),
        burst_enabled=bool(payload.get("burst_enabled", cur.burst_enabled)),
        burst_window_ms=int(
            payload.get("burst_window_ms", cur.burst_window_ms)
        ),
    )


async def _json_body(
    request: Request,
) -> tuple[dict[str, Any], Response | None]:
    raw_body, within = await _read_bounded_body(request, _MAX_IM_JSON_BYTES)
    if not within:
        return {}, JSONResponse({"error": "payload_too_large"}, status_code=413)
    payload, ok = _parse_json_object(raw_body)
    if not ok:
        return {}, JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
    return dict(payload), None


class ImSettingsApi:
    """Manage ~/.nika/im_settings.toml and trigger live bridge reconnects."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    def _guard(
        self, request: Request
    ) -> tuple[ImSettingsStore | None, Response | None]:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return None, deny
        store = self._deps.im_settings_store
        if store is None:
            return None, JSONResponse(
                {"ok": False, "error": "im_settings_unavailable"},
                status_code=503,
            )
        return store, None

    async def get_status(self, request: Request) -> Response:
        store, err = self._guard(request)
        if err is not None or store is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        return JSONResponse(_status_payload(self._deps, store))

    async def put_config(self, request: Request) -> Response:
        store, err = self._guard(request)
        if err is not None or store is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        payload, bad = await _json_body(request)
        if bad is not None:
            return bad
        try:
            updated = store.save(_merge_settings(store.load(), payload))
        except (ValueError, TypeError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        bridge = await self._try_reconnect(enabled=updated.enabled)
        result = _status_payload(self._deps, store)
        if bridge:
            result["bridge"] = {**result["bridge"], **bridge}
        return JSONResponse(result)

    async def _try_reconnect(self, *, enabled: bool) -> dict[str, Any]:
        reconnect = getattr(self._deps, "im_reconnect", None)
        if not callable(reconnect) or not enabled:
            return {}
        try:
            return dict(await reconnect())
        except Exception as exc:  # noqa: BLE001
            return {"connected": False, "error": str(exc)}

    async def post_home(self, request: Request) -> Response:
        store, err = self._guard(request)
        if err is not None or store is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        payload, bad = await _json_body(request)
        if bad is not None:
            return bad
        try:
            if str(payload.get("action", "clear")) == "set":
                store.set_home(
                    _str_field(payload, "thread_key"),
                    _str_field(payload, "channel_id"),
                )
            else:
                store.clear_home()
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse(_status_payload(self._deps, store))

    def routes(self) -> list[Route]:
        return [
            Route("/api/im/status", self.get_status, methods=["GET"]),
            Route("/api/im/config", self.put_config, methods=["PUT"]),
            Route("/api/im/home", self.post_home, methods=["POST"]),
        ]
