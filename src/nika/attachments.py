"""Attachment storage (~/.nika/attachments/) and Whisper-compatible ASR.

Spec / Ownership:
- Stores inbound and outbound attachments safely under a dedicated root with
  sanitized filenames, size caps, symlink denial, and TTL pruning.
- Provides a thin Whisper-compatible ASR transcriber tagging voice inputs
  with `[语音转写]`.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path
from typing import Protocol

import httpx
from nextloop import new_id

from .contracts import AttachmentKind, AttachmentRef

MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", raw.strip()).strip("._")
    return cleaned[:80] if cleaned else fallback


def infer_attachment_kind(mime_type: str, filename: str) -> AttachmentKind:
    """Classify an attachment as image, audio, or generic file."""
    mt = mime_type.lower().strip()
    ext = Path(filename).suffix.lower()
    if mt.startswith("image/") or ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        return "image"
    if mt.startswith("audio/") or ext in (".opus", ".ogg", ".mp3", ".wav", ".m4a"):
        return "audio"
    return "file"


class AsrTranscriber(Protocol):
    async def transcribe(self, audio_path: Path, mime_type: str) -> str: ...


class OpenAiWhisperTranscriber:
    """Calls any OpenAI Whisper-compatible /audio/transcriptions endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str = "whisper-1",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model_id = model_id
        self._client = http_client

    async def transcribe(self, audio_path: Path, mime_type: str) -> str:
        url = (
            self._base_url
            if self._base_url.endswith("/audio/transcriptions")
            else f"{self._base_url}/audio/transcriptions"
        )
        raw_bytes = await asyncio.to_thread(audio_path.read_bytes)
        headers = {"Authorization": f"Bearer {self._api_key}"}
        files = {"file": (audio_path.name, raw_bytes, mime_type or "audio/ogg")}
        data = {"model": self._model_id}
        if self._client is not None:
            resp = await self._client.post(
                url, headers=headers, files=files, data=data
            )
        else:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    url, headers=headers, files=files, data=data
                )
        resp.raise_for_status()
        text = str(resp.json().get("text", "")).strip()
        return f"[语音转写] {text}" if text else ""


class AttachmentStore:
    """Path-safe attachment store rooted under ~/.nika/attachments/."""

    def __init__(
        self,
        root_dir: Path,
        *,
        ttl_days: int = 14,
        max_bytes: int = MAX_ATTACHMENT_BYTES,
    ) -> None:
        self.root = root_dir.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._ttl_days = ttl_days
        self._max_bytes = max_bytes
        self._index: dict[str, AttachmentRef] = {}

    def save_bytes(
        self,
        session_key: str,
        filename: str,
        mime_type: str,
        content: bytes,
    ) -> AttachmentRef:
        """Persist raw attachment bytes safely and return AttachmentRef."""
        if len(content) > self._max_bytes:
            raise ValueError(
                f"Attachment exceeds max size ({self._max_bytes} bytes)"
            )
        att_id = new_id("att")
        safe_sess = _safe_segment(session_key, "shared")
        safe_file = _safe_segment(filename, "upload.bin")
        dest_dir = (self.root / safe_sess).resolve()
        if self.root not in dest_dir.parents and dest_dir != self.root:
            raise PermissionError("Attachment session directory escape")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{att_id}_{safe_file}"
        dest.write_bytes(content)
        rel = str(dest.relative_to(self.root))
        ref = AttachmentRef(
            attachment_id=att_id,
            kind=infer_attachment_kind(mime_type, safe_file),
            filename=safe_file,
            mime_type=mime_type.strip() or "application/octet-stream",
            size_bytes=len(content),
            local_path=rel,
        )
        self._index[att_id] = ref
        return ref

    def get_ref(self, attachment_id: str) -> AttachmentRef | None:
        """Look up metadata for a stored attachment by ID."""
        return self._index.get(attachment_id)

    def resolve_path(self, ref: AttachmentRef) -> Path:
        """Resolve an AttachmentRef to a verified absolute file under root."""
        candidate = (self.root / ref.local_path).resolve()
        if self.root not in candidate.parents or candidate.is_symlink():
            raise PermissionError(f"Unsafe attachment path: {ref.local_path}")
        if not candidate.is_file():
            raise FileNotFoundError(f"Attachment missing: {ref.attachment_id}")
        return candidate

    def delete_session_dir(self, session_key: str) -> bool:
        """Remove all stored attachments for a purged session safely."""
        safe_sess = _safe_segment(session_key, "")
        if not safe_sess:
            return False
        target = (self.root / safe_sess).resolve()
        if self.root not in target.parents or not target.exists():
            return False
        shutil.rmtree(target)
        return True

    def prune_expired(self, *, now_epoch: float | None = None) -> int:
        """Delete stored attachment files older than ttl_days."""
        now = time.time() if now_epoch is None else now_epoch
        cutoff = now - (self._ttl_days * 86_400.0)
        removed = 0
        for item in list(self.root.rglob("*")):
            if not item.is_file() or item.is_symlink():
                continue
            if item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
                removed += 1
        return removed
