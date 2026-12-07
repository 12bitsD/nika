"""Static Web/PWA frontend asset loader and static-file ASGI mount."""

from __future__ import annotations

import asyncio
import gzip
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from .http_errors import CACHE_NO_CACHE

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_CACHE_VENDOR_IMMUTABLE = "public, max-age=604800, immutable"
_IMMUTABLE_PREFIXES = ("vendor/", "fonts/")
_GZIP_EXTENSIONS = frozenset(
    {".js", ".css", ".html", ".svg", ".json", ".webmanifest"}
)
_GZIP_CACHE_MAX = 64
_gzip_cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()


def _is_fingerprinted(scope: Scope) -> bool:
    return b"v=" in scope.get("query_string", b"")


def _accepts_gzip(scope: Scope) -> bool:
    for name, value in scope.get("headers", []):
        if name.lower() == b"accept-encoding" and b"gzip" in value.lower():
            return True
    return False


def _gzip_file(path: str) -> bytes:
    return gzip.compress(Path(path).read_bytes(), compresslevel=5)


def _cached_gzip(path: str, etag: str) -> bytes:
    key = (path, etag)
    cached = _gzip_cache.get(key)
    if cached is not None:
        _gzip_cache.move_to_end(key)
        return cached
    if len(_gzip_cache) >= _GZIP_CACHE_MAX:
        _gzip_cache.popitem(last=False)
    _gzip_cache[key] = b""
    return b""


class _NoCacheStaticFiles(StaticFiles):
    """Serve app modules with revalidation, cached gzip, and immutable vendor."""

    async def _gzip_response(self, response: FileResponse) -> Response:
        file_path = str(response.path)
        etag = response.headers.get("etag", "")
        cached = _cached_gzip(file_path, etag)
        if not cached:
            cached = await asyncio.to_thread(_gzip_file, file_path)
            _gzip_cache[(file_path, etag)] = cached
            _gzip_cache.move_to_end((file_path, etag))
        headers = dict(response.headers)
        headers.pop("content-length", None)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=cached, status_code=200, headers=headers)

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        is_vendor = path.startswith(_IMMUTABLE_PREFIXES)
        fingerprinted = is_vendor and _is_fingerprinted(scope)
        if response.status_code in (200, 304) and fingerprinted:
            response.headers["Cache-Control"] = _CACHE_VENDOR_IMMUTABLE
        else:
            response.headers["Cache-Control"] = CACHE_NO_CACHE
        compressible = (
            response.status_code == 200
            and scope.get("method") == "GET"
            and isinstance(response, FileResponse)
            and Path(path).suffix.lower() in _GZIP_EXTENSIONS
            and _accepts_gzip(scope)
        )
        if compressible:
            assert isinstance(response, FileResponse)
            return await self._gzip_response(response)
        return response


def create_static_app() -> StaticFiles:
    """Mount bundled static/ assets (CSS and native ES modules)."""
    return _NoCacheStaticFiles(directory=str(_STATIC_DIR))


@lru_cache(maxsize=16)
def load_web_asset(filename: str) -> str:
    """Read one bundled static/ Web/PWA asset by exact filename."""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")
