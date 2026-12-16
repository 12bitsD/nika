"""Authenticated read/toggle Web API for user and built-in skills."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.skills.skill_admin import SkillAdmin
from nika.skills.skill_install import _redact_text

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON, ERR_PAYLOAD_TOO_LARGE

logger = logging.getLogger(__name__)

_MAX_SKILL_JSON_BYTES = 16 * 1024
_ALLOWED_TOGGLE_KEYS = frozenset({"name", "role", "enabled"})

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


class SkillSettingsApi:
    """Serve GET /api/skills and POST /api/skills/toggle under one lock."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    def _guard(
        self, request: Request
    ) -> tuple[SkillAdmin | None, Response | None]:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return None, deny
        admin = self._deps.skill_admin
        if not isinstance(admin, SkillAdmin):
            return None, JSONResponse(
                {"ok": False, "error": "skills_unavailable"}, status_code=503
            )
        return admin, None

    async def get_skills(self, request: Request) -> Response:
        admin, err = self._guard(request)
        if err is not None or admin is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        payload = await asyncio.to_thread(admin.snapshot)
        return JSONResponse(payload)

    async def get_available_skills(self, request: Request) -> Response:
        admin, err = self._guard(request)
        if err is not None or admin is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        role = request.query_params.get("role", "").strip() or "main"
        try:
            payload = await asyncio.to_thread(admin.available_for_role, role)
        except ValueError as exc:
            msg = _redact_text(str(exc), admin.home_dir)
            return JSONResponse({"ok": False, "error": msg}, status_code=400)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    async def post_toggle(self, request: Request) -> Response:
        admin, err = self._guard(request)
        if err is not None or admin is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        raw_body, within = await _read_bounded_body(
            request, _MAX_SKILL_JSON_BYTES
        )
        if not within:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        if set(payload) - _ALLOWED_TOGGLE_KEYS:
            return JSONResponse(
                {"ok": False, "error": "Unexpected fields in toggle payload"},
                status_code=400,
            )
        name = payload.get("name")
        role = payload.get("role")
        enabled = payload.get("enabled")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(role, str)
            or not role.strip()
            or not isinstance(enabled, bool)
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "name, role (strings) and enabled (bool) required"
                    ),
                },
                status_code=400,
            )
        try:
            await asyncio.to_thread(
                admin.set_enabled,
                name=name.strip(),
                role=role.strip(),
                enabled=enabled,
            )
        except (ValueError, KeyError) as exc:
            msg = _redact_text(str(exc), admin.home_dir)
            return JSONResponse({"ok": False, "error": msg}, status_code=400)
        except PermissionError as exc:
            msg = _redact_text(str(exc), admin.home_dir)
            return JSONResponse({"ok": False, "error": msg}, status_code=403)
        except OSError as exc:
            logger.warning("POST /api/skills/toggle failed: %s", exc)
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "Failed to persist skill configuration: "
                        f"{exc.strerror or 'I/O error'}"
                    ),
                },
                status_code=500,
            )
        snap = await asyncio.to_thread(admin.snapshot)
        return JSONResponse(snap)

    def routes(self) -> list[Route]:
        return [
            Route("/api/skills", self.get_skills, methods=["GET"]),
            Route(
                "/api/skills/available",
                self.get_available_skills,
                methods=["GET"],
            ),
            Route("/api/skills/toggle", self.post_toggle, methods=["POST"]),
        ]
