"""ASGI HTTP daemon composition root built on Starlette + uvicorn.

Spec / Ownership:
- Composes webhook routes, single-user auth, client thread/attachment APIs,
  SSE streams, static Web/PWA assets, and the in-loop uvicorn server.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.types import Receive, Scope, Send

from nika.core.attachments import AttachmentStore
from nika.im.feishu import FeishuAdapter
from nika.im.pocket import PocketAdapter
from nika.im.webhook_ingress import _parse_ascii_uint as _parse_ascii_uint
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.workspace.device_link import DeviceDirectory, DeviceLinkRunner

from .auth import SingleUserAuth
from .http_attachments import AttachmentApi
from .http_auth import _auth_routes
from .http_chatgpt_auth_api import ChatGPTAuthApi
from .http_client_api import ClientThreadApi
from .http_compaction import CompactionDashboardApi
from .http_dashboard import DashboardApi
from .http_errors import CACHE_NO_CACHE
from .http_im_api import ImSettingsApi
from .http_model_api import ModelCatalogApi
from .http_plugin_api import PluginSettingsApi
from .http_skill_api import SkillSettingsApi
from .http_skill_proposals import SkillProposalApi
from .http_sse import _sse_event_stream as _sse_event_stream
from .http_watches import WatchApi
from .http_webhooks import _build_feishu_route, _build_pocket_route
from .http_workspace_api import WorkspaceApi
from .web_ui import (
    _accepts_gzip,
    _has_accept_encoding,
    create_static_app,
    create_versioned_static_endpoint,
    load_web_asset,
    render_index_html,
    render_manifest,
    web_asset_etag,
)

logger = logging.getLogger(__name__)


class _RangeAwareGZipMiddleware(GZipMiddleware):
    """Keep 206 Partial Content byte ranges ungzipped by the outer middleware.

    Starlette's GZipMiddleware compresses any body >= minimum_size regardless of
    Content-Range, which turns a raw byte-range slice into a gzip stream and
    breaks range clients. Dropping Accept-Encoding for Range requests lets the
    inner app serve exact partial bytes (web_ui already skips gzip on Range).
    """

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http" and any(
            k == b"range" for k, _ in scope.get("headers", ())
        ):
            scope = {
                **scope,
                "headers": [
                    (k, v)
                    for k, v in scope.get("headers", ())
                    if k != b"accept-encoding"
                ],
            }
        await super().__call__(scope, receive, send)


@dataclass(frozen=True)
class HttpDaemonDeps:
    """Adapters, secrets, auth, and runtime services injected into ASGI app."""

    feishu_adapter: FeishuAdapter
    pocket_adapter: PocketAdapter | None = None
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    event_bus: OutputEventBus | None = None
    auth: SingleUserAuth | None = None
    scheduler: NikaScheduler | None = None
    ledger: NikaLedger | None = None
    attachments: AttachmentStore | None = None
    memory_dir: Path | None = None
    compaction_cases_dir: Path | None = None
    feishu_transport: Any | None = None
    feishu_allowlist: frozenset[str] = frozenset()
    model_router: Any | None = None
    im_settings_store: Any | None = None
    im_reconnect: Callable[[], Any] | None = None
    im_bridge_status: Callable[[], dict[str, Any]] | None = None
    im_credential_probe: Callable[[], tuple[str, bool, str]] | None = None
    status_provider: Callable[[], dict[str, Any]] | None = None
    skill_admin: Any | None = None
    workspace_roots: tuple[Path, ...] = ()
    plugin_market: Any | None = None
    worktree_root: Path | None = None
    scratch_root: Path | None = None
    home_dir: Path | None = None
    config_path: Path | None = None
    trusted_proxies: frozenset[str] = frozenset({"127.0.0.1", "::1"})
    device_link: DeviceLinkRunner | None = None


def _if_none_match_hit(request: Request, etag: str) -> bool:
    inm = request.headers.get("if-none-match", "")
    if not inm:
        return False
    if inm.strip() == "*":
        return True
    return any(
        token.strip().removeprefix("W/") == etag for token in inm.split(",")
    )


def _asset_response(
    request: Request,
    filename: str,
    content: str,
    response_cls: type[Response],
    media_type: str | None = None,
) -> Response:
    etag = web_asset_etag(filename, content)
    headers = {
        "Cache-Control": CACHE_NO_CACHE,
        "ETag": etag,
        "Vary": "Accept-Encoding",
    }
    if _if_none_match_hit(request, etag):
        return Response(status_code=304, headers=headers)
    if _has_accept_encoding(request.scope) and not _accepts_gzip(request.scope):
        headers["Content-Encoding"] = "identity"
    return response_cls(content, media_type=media_type, headers=headers)


def create_http_app(deps: HttpDaemonDeps) -> Starlette:
    """Build Starlette ASGI app for webhooks, Web/PWA UI, auth, and APIs."""

    async def handle_healthz(request: Request) -> Response:
        del request
        return JSONResponse({"status": "ok", "service": "nika"})

    async def handle_index(request: Request) -> Response:
        return _asset_response(
            request, "index.html", render_index_html(), HTMLResponse
        )

    async def handle_manifest(request: Request) -> Response:
        return _asset_response(
            request,
            "manifest.webmanifest",
            render_manifest(),
            Response,
            media_type="application/manifest+json",
        )

    async def handle_sw(request: Request) -> Response:
        return _asset_response(
            request,
            "sw.js",
            load_web_asset("sw.js"),
            Response,
            media_type="application/javascript",
        )

    device_directory = DeviceDirectory(deps.device_link)
    routes: list[BaseRoute] = [
        Route("/", handle_index, methods=["GET"]),
        Route(
            "/static/_v/{rev}/{path:path}",
            create_versioned_static_endpoint(),
            methods=["GET", "HEAD"],
        ),
        Mount("/static", app=create_static_app(), name="static"),
        Route("/manifest.webmanifest", handle_manifest, methods=["GET"]),
        Route("/sw.js", handle_sw, methods=["GET"]),
        Route("/healthz", handle_healthz, methods=["GET"]),
        Route("/webhooks/feishu", _build_feishu_route(deps), methods=["POST"]),
        Route("/webhooks/pocket", _build_pocket_route(deps), methods=["POST"]),
        *_auth_routes(deps),
        *AttachmentApi(deps).routes(),
        *WorkspaceApi(deps, devices=device_directory).routes(),
        *ClientThreadApi(deps, devices=device_directory).routes(),
        *ModelCatalogApi(deps).routes(),
        *ChatGPTAuthApi(deps).routes(),
        *ImSettingsApi(deps).routes(),
        *SkillSettingsApi(deps).routes(),
        *PluginSettingsApi(deps).routes(),
        *SkillProposalApi(deps).routes(),
        *WatchApi(deps).routes(),
        *DashboardApi(deps).routes(),
        *CompactionDashboardApi(deps).routes(),
    ]
    return Starlette(
        routes=routes,
        middleware=[
            Middleware(
                _RangeAwareGZipMiddleware, minimum_size=500, compresslevel=5
            )
        ],
    )


class NikaHttpServer:
    """In-loop uvicorn ASGI server exposing Starlette routes on host:port."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps
        self._app = create_http_app(deps)
        self._server: uvicorn.Server | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None

    @property
    def app(self) -> Starlette:
        """Expose underlying Starlette ASGI app for in-process testing."""
        return self._app

    async def start(self, host: str, port: int) -> int:
        """Bind TCP socket, launch uvicorn on current loop, return bound port."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        except BaseException:
            sock.close()
            raise
        sock.set_inheritable(True)
        bound_port = int(sock.getsockname()[1])
        config = uvicorn.Config(
            self._app,
            host=host,
            port=bound_port,
            log_level="warning",
            lifespan="off",
            proxy_headers=True,
            forwarded_allow_ips=",".join(sorted(self._deps.trusted_proxies)),
        )
        server = uvicorn.Server(config)
        self._socket = sock
        self._server = server
        serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        self._serve_task = serve_task
        deadline = time.monotonic() + 5.0
        tick = 0
        try:
            while (
                not server.started
                and not serve_task.done()
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0 if tick < 100 else 0.001)
                tick += 1
        except BaseException:
            await asyncio.shield(self.close())
            raise
        if not server.started:
            await self.close()
            raise RuntimeError("uvicorn server failed to start")
        return bound_port

    async def _stop_serve_task(self, serve_task: asyncio.Task[None]) -> None:
        try:
            await asyncio.wait_for(serve_task, timeout=5.0)
        except TimeoutError:
            logger.warning("Timed out stopping HTTP server")
            serve_task.cancel()
            with suppress(asyncio.CancelledError):
                await serve_task
        except asyncio.CancelledError:
            logger.debug("HTTP serve task cancelled during shutdown")
        except Exception:
            logger.exception("HTTP serve task failed during shutdown")

    async def close(self) -> None:
        """Gracefully shut down uvicorn and close listening socket."""
        serve_task = self._serve_task
        sock = self._socket
        try:
            if self._server is not None:
                self._server.should_exit = True
            if serve_task is not None:
                await self._stop_serve_task(serve_task)
        finally:
            if serve_task is not None and not serve_task.done():
                serve_task.cancel()
            if sock is not None:
                with suppress(OSError):
                    sock.close()
            self._serve_task = None
            self._socket = None
            self._server = None
