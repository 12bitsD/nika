"""Static Web/PWA frontend asset loader and static-file ASGI mount."""

from __future__ import annotations

from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from .http_errors import CACHE_NO_CACHE

_STATIC_DIR = Path(__file__).resolve().parent / "static"


class _NoCacheStaticFiles(StaticFiles):
    """Serve bundled ES modules and styles with explicit revalidation."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = CACHE_NO_CACHE
        return response


def create_static_app() -> StaticFiles:
    """Mount bundled static/ assets (CSS and native ES modules)."""
    return _NoCacheStaticFiles(directory=str(_STATIC_DIR))


def load_web_asset(filename: str) -> str:
    """Read one bundled static Web/PWA asset by exact filename."""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")
