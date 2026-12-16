"""Read-only DSH format-1 market access and verified npm package loading."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import json
import tarfile
import threading
import time
import zlib
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from nika.workspace.workspace import write_text_atomic

from .plugin_convert import ConversionManager
from .plugin_types import PackageSnapshot, validate_safe_rel_path
from .skill_install import (
    _assert_public_dns,
    _PinnedConnectProxy,
    _resolve_public_git_ip,
)

_MAX_INDEX_BYTES = 16 * 1024 * 1024
_MAX_PACKAGE_BYTES = 32 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_TAR_STREAM_BYTES = _MAX_ARCHIVE_BYTES + 4 * 1024 * 1024
_MAX_ARCHIVE_FILES = 2048
_DNS_CACHE_TTL_SEC = 60.0
_DNS_CACHE: dict[str, float] = {}
_DNS_CACHE_LOCK = threading.Lock()
class UpstreamNetworkError(Exception):
    """Transient upstream HTTP/DNS failure (mapped to HTTP 502)."""
_HTTPS = "https://"
_PUBLIC_MARKET_HOSTS = frozenset(
    {
        "dshopen.org",
        "dshmarket.com",
        "cdn.jsdelivr.net",
        "raw.githubusercontent.com",
        "registry.npmjs.org",
        "whoishuhu.github.io",
    }
)


def _localized(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("zh-CN", "zh", "en-US", "en"):
            if isinstance(value.get(key), str):
                return str(value[key])
    return ""


def _read_local(source: str, limit: int) -> bytes:
    path = Path(source)
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError("市场索引不存在或超过大小限制")
    with path.open("rb") as fp:
        raw = fp.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("下载内容超过大小限制")
    return raw


def _valid_source(source: str) -> str:
    cleaned = source.strip()
    if cleaned.startswith(_HTTPS):
        parts = urlsplit(cleaned)
        if parts.username or parts.password or parts.fragment:
            raise ValueError("市场地址不能包含凭证或 fragment")
        return cleaned
    path = Path(cleaned).expanduser()
    if not path.is_absolute():
        raise ValueError("本地市场索引必须使用绝对路径")
    return str(path.resolve())


def _market_plugin(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise ValueError("插件条目缺少 name")
    versions = item.get("versions")
    if not isinstance(versions, list) or not versions:
        raise ValueError(f"插件没有可用版本: {item['name']}")
    latest = versions[0]
    if not isinstance(latest, dict) or not isinstance(
        latest.get("version"), str
    ):
        raise ValueError(f"插件版本格式错误: {item['name']}")
    return {
        "name": item["name"],
        "title": _localized(item.get("title")) or item["name"],
        "description": _localized(item.get("description")),
        "author": str(item.get("author") or ""),
        "version": latest["version"],
        "metadata": item.get("metadata") or {},
    }


async def _stream_bounded(
    response: Any, limit: int, hasher: Any | None = None
) -> bytes:
    if response.status_code != 200:
        raise ValueError(f"下载失败: HTTP {response.status_code}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes(65_536):
        total += len(chunk)
        if total > limit:
            raise ValueError("下载内容超过大小限制")
        if hasher is not None:
            hasher.update(chunk)
        chunks.append(chunk)
    return b"".join(chunks)


class PluginMarket:
    """Expose market discovery and package inspection through one small seam."""

    def __init__(
        self,
        home_dir: Path,
        *,
        http_client: Any | None = None,
        skill_admin: Any | None = None,
    ) -> None:
        self._home = home_dir.expanduser().resolve()
        self._client = http_client
        self._converter = ConversionManager(self._home, skill_admin=skill_admin)

    def sources(self) -> list[str]:
        path = self._home / "plugin_sources.json"
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        return [str(item) for item in raw] if isinstance(raw, list) else []

    def add_source(self, source: str) -> list[str]:
        cleaned = _valid_source(source)
        sources = self.sources()
        if cleaned not in sources:
            sources.append(cleaned)
            write_text_atomic(
                self._home / "plugin_sources.json",
                json.dumps(sources, ensure_ascii=False, indent=2) + "\n",
            )
        return sources

    async def _read_bytes(
        self, source: str, limit: int, *, hasher: Any | None = None
    ) -> bytes:
        if not source.startswith(_HTTPS):
            return await asyncio.to_thread(_read_local, source, limit)
        hostname = urlsplit(source).hostname or ""
        if hostname not in _PUBLIC_MARKET_HOSTS:
            now = time.monotonic()
            with _DNS_CACHE_LOCK:
                cached_at = _DNS_CACHE.get(hostname)
            if cached_at is None or now - cached_at > _DNS_CACHE_TTL_SEC:
                await asyncio.to_thread(_assert_public_dns, hostname)
                with _DNS_CACHE_LOCK:
                    _DNS_CACHE[hostname] = time.monotonic()
        try:
            if self._client is not None:
                if hasattr(self._client, "stream"):
                    async with self._client.stream(
                        "GET", source, follow_redirects=False
                    ) as response:
                        return await _stream_bounded(response, limit, hasher)
                response = await self._client.get(source, follow_redirects=False)
                if response.status_code != 200:
                    raise ValueError(f"下载失败: HTTP {response.status_code}")
                content: bytes = response.content
                if len(content) > limit:
                    raise ValueError("下载内容超过大小限制")
                if hasher is not None:
                    hasher.update(content)
                return content
            ip = await _resolve_public_git_ip(hostname)
            async with (
                _PinnedConnectProxy(hostname, ip) as proxy,
                httpx.AsyncClient(
                    proxy=f"http://127.0.0.1:{proxy.port}",
                    timeout=15.0,
                    follow_redirects=False,
                ) as client,
                client.stream("GET", source) as response,
            ):
                return await _stream_bounded(response, limit, hasher)
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError(f"上游网络请求失败: {exc}") from exc

    async def market(self, source: str) -> dict[str, Any]:
        cleaned = _valid_source(source)
        raw = json.loads(await self._read_bytes(cleaned, _MAX_INDEX_BYTES))
        if not isinstance(raw, dict) or raw.get("format") != 1:
            raise ValueError("不是 DSH format-1 市场索引")
        plugins = raw.get("plugins")
        if not isinstance(plugins, list):
            raise ValueError("市场索引缺少 plugins")
        result = [_market_plugin(item) for item in plugins]
        return {
            "ok": True,
            "source": cleaned,
            "title": _localized(raw.get("title")) or "DSH 插件市场",
            "plugins": result,
        }

    def _registry(self, *, name: str, version: str) -> str:
        return f"https://registry.npmjs.org/{quote(name, safe='')}/{version}"

    async def _package(self, *, name: str, version: str) -> PackageSnapshot:
        metadata = json.loads(
            await self._read_bytes(
                self._registry(name=name, version=version), _MAX_INDEX_BYTES
            )
        )
        dist = metadata.get("dist") or {}
        tarball = str(dist.get("tarball") or "")
        integrity = str(dist.get("integrity") or "")
        if not tarball.startswith(_HTTPS) or not integrity:
            raise ValueError("npm 包缺少 HTTPS 下载地址或完整性校验")
        algorithm, _, expected = integrity.partition("-")
        if algorithm not in ("sha256", "sha384", "sha512") or not expected:
            raise ValueError("不支持的 npm 完整性算法")
        hasher = hashlib.new(algorithm)
        archive = await self._read_bytes(
            tarball, _MAX_PACKAGE_BYTES, hasher=hasher
        )
        actual = base64.b64encode(hasher.digest()).decode()
        if actual != expected:
            raise ValueError("npm 包完整性校验失败")
        files = await asyncio.to_thread(_archive_files, archive)
        manifest = json.loads(files["package.json"])
        return PackageSnapshot(name, version, manifest, files)

    async def _conversion_override(
        self, *, source: str, name: str, version: str
    ) -> dict[str, Any] | None:
        market = await self.market(source)
        for plugin in market["plugins"]:
            if plugin["name"] == name and plugin["version"] == version:
                metadata = plugin["metadata"]
                override = (
                    metadata.get("nika") if isinstance(metadata, dict) else None
                )
                return (
                    {**override, "source": market["source"]}
                    if isinstance(override, dict)
                    else None
                )
        raise ValueError(f"市场条目不存在: {name}@{version}")

    async def inspect(
        self, *, source: str, name: str, version: str
    ) -> dict[str, Any]:
        override = await self._conversion_override(
            source=source, name=name, version=version
        )
        package_name = (
            str(override.get("package") or name) if override else name
        )
        snapshot = await self._package(name=package_name, version=version)
        if override is not None:
            return self._converter.review_override(snapshot, override)
        return self._converter.review(snapshot)

    def install(self, plan_id: str, roles: list[str]) -> dict[str, Any]:
        return self._converter.install(plan_id, roles)

    def discard(self, plan_id: str = "") -> dict[str, Any]:
        return self._converter.discard(plan_id)


def _archive_key(member: tarfile.TarInfo) -> str:
    try:
        parts = validate_safe_rel_path(member.name)
    except ValueError as exc:
        raise ValueError(f"npm 包包含不安全路径: {exc}") from exc
    if member.issym() or member.islnk():
        raise ValueError("npm 包包含不允许的链接")
    if not member.isfile():
        return ""
    stripped = parts[1:] if parts and parts[0] == "package" else parts
    return PurePosixPath(*stripped).as_posix() if stripped else ""


def _bounded_gunzip(archive: bytes) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(archive), mode="rb") as gz:
            raw = gz.read(_MAX_TAR_STREAM_BYTES + 1)
    except (tarfile.TarError, zlib.error, EOFError, OSError) as exc:
        raise ValueError(f"无效的 npm 压缩包: {exc}") from exc
    if len(raw) > _MAX_TAR_STREAM_BYTES:
        raise ValueError("npm 包解压后超过大小或文件数限制")
    return raw


def _archive_files(archive: bytes) -> dict[str, bytes]:
    tar_bytes = _bounded_gunzip(archive)
    files: dict[str, bytes] = {}
    total = 0
    entries = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as bundle:
            for member in bundle:
                entries += 1
                if entries > _MAX_ARCHIVE_FILES:
                    raise ValueError("npm 包解压后超过大小或文件数限制")
                key = _archive_key(member)
                if not key or key in files:
                    continue
                if len(files) >= _MAX_ARCHIVE_FILES:
                    raise ValueError("npm 包解压后超过大小或文件数限制")
                if member.size > _MAX_ARCHIVE_BYTES - total:
                    raise ValueError("npm 包解压后超过大小或文件数限制")
                data = bundle.extractfile(member)
                if data is None:
                    continue
                parts: list[bytes] = []
                remaining = _MAX_ARCHIVE_BYTES - total
                while True:
                    chunk = data.read(min(65_536, remaining + 1))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("npm 包解压后超过大小或文件数限制")
                    parts.append(chunk)
                raw = b"".join(parts)
                total += len(raw)
                files[key] = raw
    except (tarfile.TarError, zlib.error, EOFError) as exc:
        raise ValueError(f"无效的 npm 压缩包: {exc}") from exc
    if "package.json" not in files:
        raise ValueError("npm 包缺少 package.json")
    return files
