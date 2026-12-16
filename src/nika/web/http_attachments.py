"""Authenticated daemon status and attachment upload/download routes."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from nika.core.attachments import (
    DEFAULT_ATTACHMENT_MIME_TYPE,
    DEFAULT_UPLOAD_FILENAME,
    MAX_ATTACHMENT_BYTES,
    probe_image_dimensions,
)
from nika.im.webhook_ingress import (
    _bounded_multipart_request,
    _content_length_exceeds,
    _PayloadTooLargeError,
)

from .http_auth import _require_web_auth
from .http_errors import ERR_ATTACHMENTS_UNAVAILABLE, ERR_PAYLOAD_TOO_LARGE

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

MULTIPART_OVERHEAD_BYTES = 64 * 1024


async def _store_attachment_form(
    deps: HttpDaemonDeps, form: FormData
) -> Response:
    file_obj = form.get("file")
    if file_obj is None or not hasattr(file_obj, "read"):
        return JSONResponse({"error": "missing_file"}, status_code=400)
    content = await file_obj.read(MAX_ATTACHMENT_BYTES + 1)
    if len(content) > MAX_ATTACHMENT_BYTES:
        return JSONResponse({"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413)
    sess_key = str(form.get("session_key", "web"))
    filename = str(
        getattr(file_obj, "filename", DEFAULT_UPLOAD_FILENAME)
        or DEFAULT_UPLOAD_FILENAME
    )
    mime = str(
        getattr(file_obj, "content_type", DEFAULT_ATTACHMENT_MIME_TYPE)
        or DEFAULT_ATTACHMENT_MIME_TYPE
    )
    if deps.attachments is None:
        return JSONResponse(
            {"error": ERR_ATTACHMENTS_UNAVAILABLE}, status_code=503
        )
    try:
        ref = await asyncio.to_thread(
            deps.attachments.save_bytes, sess_key, filename, mime, content
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=413)
    if deps.ledger is not None:
        await deps.ledger.upsert_attachment_meta(
            attachment_id=ref.attachment_id,
            session_id=sess_key,
            kind=ref.kind,
            filename=ref.filename,
            mime_type=ref.mime_type,
            size_bytes=ref.size_bytes,
        )
    dims = (
        await asyncio.to_thread(probe_image_dimensions, content)
        if ref.kind == "image"
        else None
    )
    return JSONResponse(
        {
            "attachment_id": ref.attachment_id,
            "kind": ref.kind,
            "filename": ref.filename,
            "mime_type": ref.mime_type,
            "size_bytes": ref.size_bytes,
            "url": f"/api/attachments/{ref.attachment_id}",
            **(
                {"width": dims[0], "height": dims[1]}
                if dims is not None
                else {}
            ),
        }
    )


class AttachmentApi:
    """Authenticated daemon status and attachment upload/download routes."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    async def handle_status(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        info = deps.status_provider() if deps.status_provider else {"ok": True}
        return JSONResponse(info)

    async def upload_att(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.attachments is None:
            return JSONResponse(
                {"error": ERR_ATTACHMENTS_UNAVAILABLE}, status_code=503
            )
        max_bytes = MAX_ATTACHMENT_BYTES + MULTIPART_OVERHEAD_BYTES
        if _content_length_exceeds(request, max_bytes):
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        form: FormData | None = None
        try:
            form = await _bounded_multipart_request(request, max_bytes).form()
            return await _store_attachment_form(deps, form)
        except _PayloadTooLargeError:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        except MultiPartException as exc:
            return JSONResponse({"detail": exc.message}, status_code=400)
        finally:
            if form is not None:
                await form.close()

    async def download_att(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.attachments is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        raw_id = str(request.path_params["attachment_id"])
        ref = deps.attachments.get_ref(raw_id)
        if ref is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            path = deps.attachments.resolve_path(ref)
        except FileNotFoundError:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return FileResponse(
            path,
            media_type=ref.mime_type,
            filename=ref.filename,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/status", self.handle_status, methods=["GET"]),
            Route("/api/attachments", self.upload_att, methods=["POST"]),
            Route(
                "/api/attachments/{attachment_id:str}",
                self.download_att,
                methods=["GET"],
            ),
        ]
