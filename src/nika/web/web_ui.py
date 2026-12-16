"""Static Web/PWA frontend asset loader and static-file ASGI mount."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import os
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from .http_errors import CACHE_NO_CACHE

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_IMMUTABLE_PREFIXES = ("vendor/",)
_CACHE_VENDOR_IMMUTABLE = "public, max-age=86400, immutable"
_CACHE_STATIC_IMMUTABLE = "public, max-age=31536000, immutable"
_GZIP_EXTENSIONS = frozenset(
    {".js", ".css", ".html", ".svg", ".json", ".webmanifest"}
)
_GZIP_MIN_BYTES = 1024
_GZIP_CACHE_MAX = 64
_GZIP_BUDGET_BYTES = 2 * 1024 * 1024

_GZIP_CACHE: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
_GZIP_BYTES = 0
_GZIP_LOCK = asyncio.Lock()


def _gzip_inm_scope(scope: Scope) -> Scope:
    headers = []
    for k, v in scope.get("headers") or []:
        if k.lower() == b"if-none-match":
            text = v.decode("latin-1", "ignore")
            text = re.sub(r'([0-9a-fA-F]{16,64})-gzip"', r'\1"', text)
            v = text.encode("latin-1")
        headers.append((k, v))
    return {**scope, "headers": headers}


def _is_fingerprinted(scope: Scope) -> bool:
    query_string = scope.get("query_string", b"")
    if isinstance(query_string, bytes):
        query_string = query_string.decode("latin-1")
    for part in str(query_string).split("&"):
        key, _, value = part.partition("=")
        if key == "v" and len(value) >= 6:
            return True
    return False


async def _cached_gzip(
    path: str, mtime_ns: int, size: int, read_fn: Callable[[], bytes]
) -> bytes:
    global _GZIP_BYTES
    key = (path, mtime_ns, size)
    async with _GZIP_LOCK:
        hit = _GZIP_CACHE.get(key)
        if hit is not None:
            _GZIP_CACHE.move_to_end(key)
            return hit
    raw = await asyncio.to_thread(read_fn)
    if len(raw) < _GZIP_MIN_BYTES:
        return raw
    compressed = await asyncio.to_thread(gzip.compress, raw, 6)
    async with _GZIP_LOCK:
        hit = _GZIP_CACHE.get(key)
        if hit is not None:
            _GZIP_CACHE.move_to_end(key)
            return hit
        _GZIP_CACHE[key] = compressed
        _GZIP_BYTES += len(compressed)
        while _GZIP_CACHE and (
            len(_GZIP_CACHE) > _GZIP_CACHE_MAX
            or _GZIP_BYTES > _GZIP_BUDGET_BYTES
        ):
            _, evicted = _GZIP_CACHE.popitem(last=False)
            _GZIP_BYTES -= len(evicted)
    return compressed


async def _is_manifest_current(path: str, response: Response) -> bool:
    _, stamp = _static_manifest()
    expected = stamp.get(path)
    if expected is None:
        return False
    st: os.stat_result | None = getattr(response, "stat_result", None)
    if st is None:
        try:
            st = await asyncio.to_thread(os.stat, _STATIC_DIR / path)
        except OSError:
            return False
    return expected == (st.st_mtime_ns, st.st_size)


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(
        self, path: str, scope: Scope, *, cache_control: str | None = None
    ) -> Response:
        is_compressible_type = Path(path).suffix.lower() in _GZIP_EXTENSIONS
        wants_gzip = is_compressible_type and _accepts_gzip(scope)
        lookup_scope = (
            _gzip_inm_scope(scope) if wants_gzip else scope
        )
        response = await super().get_response(path, lookup_scope)
        if is_compressible_type:
            response.headers["Vary"] = "Accept-Encoding"
            if wants_gzip and response.status_code in (200, 304):
                st = getattr(response, "stat_result", None)
                if st is not None and st.st_size >= _GZIP_MIN_BYTES:
                    base_etag = response.headers.get("etag", "")
                    if base_etag.endswith('"') and not base_etag.startswith(
                        "W/"
                    ):
                        response.headers["etag"] = base_etag[:-1] + '-gzip"'
        is_vendor = path.startswith(_IMMUTABLE_PREFIXES)
        fingerprinted = is_vendor and _is_fingerprinted(scope)
        if cache_control is not None:
            if response.status_code in (200, 304):
                if cache_control == _CACHE_STATIC_IMMUTABLE:
                    if not await _is_manifest_current(path, response):
                        cache_control = CACHE_NO_CACHE
                response.headers["Cache-Control"] = cache_control
        elif response.status_code in (200, 304) and fingerprinted:
            response.headers["Cache-Control"] = _CACHE_VENDOR_IMMUTABLE
        else:
            response.headers["Cache-Control"] = CACHE_NO_CACHE
        full_path = str(getattr(response, "path", ""))
        if (
            full_path
            and response.status_code == 200
            and scope.get("method") == "HEAD"
            and wants_gzip
        ):
            st_head = getattr(response, "stat_result", None)
            if st_head is not None and st_head.st_size >= _GZIP_MIN_BYTES:
                response.headers["Content-Encoding"] = "gzip"
                if "content-length" in response.headers:
                    del response.headers["content-length"]
            return response
        compressible = (
            bool(full_path)
            and response.status_code == 200
            and scope.get("method") == "GET"
            and is_compressible_type
        )
        if compressible:
            compressed = await self._maybe_gzip(response, scope, full_path)
            if compressed is not None:
                return compressed
            if _has_accept_encoding(scope) and not _accepts_gzip(scope):
                # Respect explicit gzip;q=0 against outer GZipMiddleware.
                response.headers["Content-Encoding"] = "identity"
        return response

    async def _maybe_gzip(
        self, response: Response, scope: Scope, full_path: str
    ) -> Response | None:
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return None
        if (
            not _accepts_gzip(scope)
            or "content-encoding" in response.headers
        ):
            return None
        try:
            st = await asyncio.to_thread(os.stat, full_path)
        except OSError:
            return None
        if st.st_size < _GZIP_MIN_BYTES:
            return None
        cached = await _cached_gzip(
            full_path,
            st.st_mtime_ns,
            st.st_size,
            lambda: Path(full_path).read_bytes(),
        )
        hdrs = dict(response.headers)
        hdrs.pop("content-length", None)
        hdrs["Content-Encoding"] = "gzip"
        hdrs["Vary"] = "Accept-Encoding"
        return Response(content=cached, status_code=200, headers=hdrs)


def create_static_app() -> StaticFiles:
    return _NoCacheStaticFiles(directory=str(_STATIC_DIR))


def _has_accept_encoding(scope: Scope) -> bool:
    return any(k.lower() == b"accept-encoding" for k, _ in scope["headers"])


def _accepts_gzip(scope: Scope) -> bool:
    accept = ""
    for k, v in scope.get("headers") or []:
        if k.lower() == b"accept-encoding":
            accept = v.decode("latin-1", "ignore")
            break
    wildcard_ok = False
    for item in accept.split(","):
        coding, *params = item.strip().lower().split(";")
        if coding not in ("gzip", "*"):
            continue
        q_zero = any(
            _q_is_zero(p)
            for p in params
            if p.strip().lower().startswith("q")
        )
        if coding == "gzip":
            # Explicit gzip token takes precedence over wildcard (RFC 9110).
            return not q_zero
        wildcard_ok = not q_zero
    return wildcard_ok


def _q_is_zero(param: str) -> bool:
    raw = param.strip().partition("=")[2]
    try:
        return float(raw) == 0.0
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _static_manifest() -> tuple[str, dict[str, tuple[int, int]]]:
    digest = hashlib.sha256()
    stamp: dict[str, tuple[int, int]] = {}
    for path in sorted(_STATIC_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(_STATIC_DIR).as_posix()
        raw = path.read_bytes()
        st = path.stat()
        stamp[rel] = (st.st_mtime_ns, st.st_size)
        file_hash = hashlib.sha256(raw).hexdigest()
        digest.update(
            rel.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\n"
        )
    return digest.hexdigest()[:16], stamp


def static_asset_rev() -> str:
    """Content-hash revision across all regular files in static/."""
    return _static_manifest()[0]


static_asset_rev.cache_clear = (  # type: ignore[attr-defined]
    _static_manifest.cache_clear
)


_STATIC_URL_RE = re.compile(r"""(['"])/static/(?!_v/)""")


def rewrite_static_urls(text: str) -> str:
    """Rewrite /static/ references in HTML or JSON to versioned paths."""
    prefix = f"/static/_v/{static_asset_rev()}/"
    return _STATIC_URL_RE.sub(lambda m: m.group(1) + prefix, text)


@lru_cache(maxsize=1)
def render_index_html() -> str:
    """Rewrite static src/href URLs in index.html to content-versioned paths."""
    return rewrite_static_urls(load_web_asset("index.html"))


@lru_cache(maxsize=1)
def render_manifest() -> str:
    """Rewrite icon URLs in manifest.webmanifest to versioned paths."""
    return rewrite_static_urls(load_web_asset("manifest.webmanifest"))


def web_asset_etag(filename: str, content: bytes | str) -> str:
    """Strong quoted ETag for a rendered or bundled web asset."""
    del filename
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return '"' + hashlib.sha256(raw).hexdigest()[:20] + '"'


def create_versioned_static_endpoint() -> (
    Callable[[Request], Awaitable[Response]]
):
    """Serve /static/_v/<rev>/<path> with immutable caching on current rev."""
    static_files = _NoCacheStaticFiles(directory=str(_STATIC_DIR))

    async def serve_versioned_static(request: Request) -> Response:
        rev = str(request.path_params["rev"])
        logical_path = str(request.path_params["path"])
        cache_control = (
            _CACHE_STATIC_IMMUTABLE
            if rev == static_asset_rev()
            else CACHE_NO_CACHE
        )
        return await static_files.get_response(
            logical_path, request.scope, cache_control=cache_control
        )

    return serve_versioned_static


@lru_cache(maxsize=16)
def load_web_asset(filename: str) -> str:
    """Read one bundled static/ Web/PWA asset by exact filename."""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")
