"""Authenticated daemon status and attachment upload/download routes."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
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
INLINE_IMAGE_MIME_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)
_MIME_TOKEN_RE = re.compile(
    r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+/[!#$%&'*+\-.^_`|~0-9A-Za-z]+$"
)


def _safe_media_type(mime_type: str) -> str:
    cleaned = mime_type.strip()
    if len(cleaned) <= 127 and _MIME_TOKEN_RE.match(cleaned):
        return cleaned
    return DEFAULT_ATTACHMENT_MIME_TYPE


def _attachment_filename_header(filename: str) -> str:
    cleaned = "".join(
        ch
        if 32 <= ord(ch) < 127 and ch not in ('"', "\\", "/", ";", "<", ">")
        else "_"
        for ch in filename.rsplit("/", 1)[-1]
    ).lstrip(". ")
    return cleaned[:120] or "attachment"


def _if_none_match_hit(header: str, etag: str) -> bool:
    for part in header.split(","):
        tag = part.strip()
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag in (etag, "*"):
            return True
    return False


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
        store = deps.attachments
        if store is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        raw_id = str(request.path_params["attachment_id"])
        ref = await asyncio.to_thread(store.get_ref, raw_id)
        if ref is None:
            return JSONResponse({"error": "not_found"}, status_code=404)

        def _resolve() -> tuple[Path, os.stat_result]:
            resolved = store.resolve_path(ref)
            return resolved, resolved.stat()

        try:
            path, st = await asyncio.to_thread(_resolve)
        except (FileNotFoundError, PermissionError, OSError):
            return JSONResponse({"error": "not_found"}, status_code=404)
        etag = f'"{ref.attachment_id}-{st.st_mtime_ns:x}-{st.st_size:x}"'
        media_type = _safe_media_type(ref.mime_type)
        disposition = (
            "inline"
            if media_type.lower() in INLINE_IMAGE_MIME_TYPES
            else "attachment"
        )
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "private, no-cache",
            "Vary": "Cookie",
            "ETag": etag,
            "Content-Disposition": (
                f'{disposition}; filename="{_attachment_filename_header(ref.filename)}"'
            ),
        }
        if _if_none_match_hit(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type=media_type, headers=headers)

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
