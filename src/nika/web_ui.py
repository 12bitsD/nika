"""Static Web/PWA frontend asset loader and static-file ASGI mount."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from .http_errors import CACHE_NO_CACHE

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_CACHE_VENDOR_IMMUTABLE = "public, max-age=604800, immutable"
_IMMUTABLE_PREFIXES = ("vendor/", "fonts/")


def _is_fingerprinted(scope: Scope) -> bool:
    return b"v=" in scope.get("query_string", b"")


class _NoCacheStaticFiles(StaticFiles):
    """Serve app modules with revalidation and fingerprinted vendor assets immutable."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        is_vendor = path.startswith(_IMMUTABLE_PREFIXES)
        fingerprinted = is_vendor and _is_fingerprinted(scope)
        if response.status_code in (200, 304) and fingerprinted:
            response.headers["Cache-Control"] = _CACHE_VENDOR_IMMUTABLE
        else:
            response.headers["Cache-Control"] = CACHE_NO_CACHE
        return response


def create_static_app() -> StaticFiles:
    """Mount bundled static/ assets (CSS and native ES modules)."""
    return _NoCacheStaticFiles(directory=str(_STATIC_DIR))


@lru_cache(maxsize=16)
def load_web_asset(filename: str) -> str:
    """Read one bundled static Web/PWA asset by exact filename."""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")
