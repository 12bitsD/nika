"""Attachment storage (~/.nika/attachments/) and Whisper-compatible ASR.

Spec / Ownership:
- Stores inbound and outbound attachments safely under a dedicated root with
  sanitized filenames, size caps, symlink denial, and TTL pruning.
- Provides a thin Whisper-compatible ASR transcriber tagging voice inputs
  with `[语音转写]`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import struct
import threading
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
from nextloop import new_id

from nika.config import DEFAULT_ASR_MODEL_ID, DEFAULT_ATTACHMENT_TTL_DAYS
from nika.contracts import AttachmentKind, AttachmentRef

MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
DEFAULT_ATTACHMENT_MIME_TYPE = "application/octet-stream"
DEFAULT_UPLOAD_FILENAME = "upload.bin"
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", raw.strip()).strip("._")
    return cleaned[:80] if cleaned else fallback


def _session_dir_name(session_key: str) -> str:
    prefix = _safe_segment(session_key, "shared")[:40]
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _metadata_path(data_path: Path) -> Path:
    return data_path.with_name(f"{data_path.name}.meta.json")


def _ref_from_metadata(raw: str) -> AttachmentRef | None:
    try:
        data: Any = json.loads(raw)
        if not isinstance(data, dict):
            return None
        kind = data.get("kind")
        if kind not in ("image", "audio", "file"):
            return None
        return AttachmentRef(
            attachment_id=str(data["attachment_id"]),
            kind=cast(AttachmentKind, kind),
            filename=str(data["filename"]),
            mime_type=str(data["mime_type"]),
            size_bytes=int(data["size_bytes"]),
            local_path=str(data["local_path"]),
            transcript=str(data.get("transcript", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None


_IMAGE_HEADER_PROBE_LIMIT = 65536
_JPEG_SOF_MARKERS = frozenset(
    (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
)


def probe_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read intrinsic (width, height) from bounded PNG/GIF/JPEG/WebP headers."""
    head = data[:_IMAGE_HEADER_PROBE_LIMIT]
    limit = len(head)
    w = h = 0
    try:
        if head.startswith(b"\x89PNG\r\n\x1a\n") and limit >= 24:
            w, h = struct.unpack(">II", head[16:24])
        elif head[:6] in (b"GIF87a", b"GIF89a") and limit >= 10:
            w, h = struct.unpack("<HH", head[6:10])
        elif head.startswith(b"\xff\xd8"):
            w = h = 0
            i = 2
            while i + 4 <= limit:
                if head[i] != 0xFF:
                    break
                while i < limit and head[i] == 0xFF:
                    i += 1
                if i >= limit:
                    break
                marker = head[i]
                if marker in (0x00, 0xD9, 0xDA):
                    break
                if marker == 0xD8 or 0xD0 <= marker <= 0xD7:
                    i += 1
                    continue
                if i + 3 > limit:
                    break
                seg_len = struct.unpack(">H", head[i + 1 : i + 3])[0]
                if seg_len < 2:
                    break
                if marker in _JPEG_SOF_MARKERS:
                    if i + 8 <= limit:
                        h, w = struct.unpack(">HH", head[i + 4 : i + 8])
                    break
                i += 1 + seg_len
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            w = h = 0
            chunk = data[12:16]
            if chunk == b"VP8 " and len(data) >= 30:
                w, h = struct.unpack("<HH", data[26:30])
                w &= 0x3FFF
                h &= 0x3FFF
            elif chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = struct.unpack("<I", data[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
            elif chunk == b"VP8X" and len(data) >= 30:
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
        else:
            return None
        if 0 < w <= 16384 and 0 < h <= 16384:
            return int(w), int(h)
    except (IndexError, struct.error):
        return None
    return None


def infer_attachment_kind(mime_type: str, filename: str) -> AttachmentKind:
    """Classify an attachment as image, audio, or generic file."""
    mt = mime_type.lower().strip()
    ext = Path(filename).suffix.lower()
    image_exts = (".png", ".jpg", ".jpeg", ".webp", ".gif")
    audio_exts = (".opus", ".ogg", ".mp3", ".wav", ".m4a")
    if mt.startswith("image/") or ext in image_exts:
        return "image"
    if mt.startswith("audio/") or ext in audio_exts:
        return "audio"
    return "file"


def format_attachments_block(attachments: Sequence[AttachmentRef]) -> str:
    """Render channel-neutral [Attachments] prompt block for Feishu and Web."""
    if not attachments:
        return ""
    lines = ["[Attachments]"]
    for att in attachments:
        extra = f" | {att.transcript}" if att.transcript else ""
        lines.append(
            f"- {att.kind}:{att.attachment_id} ({att.filename}, "
            f"{att.mime_type}, path={att.local_path}){extra}"
        )
    return "\n".join(lines)


class AsrTranscriber(Protocol):
    async def transcribe(self, audio_path: Path, mime_type: str) -> str: ...


class OpenAiWhisperTranscriber:
    """Calls any OpenAI Whisper-compatible /audio/transcriptions endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str = DEFAULT_ASR_MODEL_ID,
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
        ttl_days: int = DEFAULT_ATTACHMENT_TTL_DAYS,
        max_bytes: int = MAX_ATTACHMENT_BYTES,
    ) -> None:
        self.root = root_dir.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._ttl_days = ttl_days
        self._max_bytes = max_bytes
        self._index: dict[str, AttachmentRef] = {}
        self._index_lock = threading.Lock()
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        rebuilt: dict[str, AttachmentRef] = {}
        for metadata in sorted(self.root.rglob("*.meta.json")):
            if metadata.is_symlink():
                continue
            resolved_metadata = metadata.resolve()
            if self.root not in resolved_metadata.parents:
                continue
            try:
                raw = metadata.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            ref = _ref_from_metadata(raw)
            if ref is None:
                continue
            try:
                backing = self.resolve_path(ref)
            except (FileNotFoundError, PermissionError):
                continue
            if _metadata_path(backing) != resolved_metadata:
                continue
            rebuilt[ref.attachment_id] = ref
        with self._index_lock:
            self._index = rebuilt

    def _write_metadata(self, ref: AttachmentRef) -> None:
        data_path = self.resolve_path(ref)
        metadata = _metadata_path(data_path)
        if metadata.is_symlink():
            raise PermissionError(
                f"Unsafe attachment metadata: {ref.local_path}"
            )
        payload = {
            "attachment_id": ref.attachment_id,
            "kind": ref.kind,
            "filename": ref.filename,
            "mime_type": ref.mime_type,
            "size_bytes": ref.size_bytes,
            "local_path": ref.local_path,
            "transcript": ref.transcript,
        }
        metadata.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )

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
        safe_sess = _session_dir_name(session_key)
        safe_file = _safe_segment(filename, DEFAULT_UPLOAD_FILENAME)
        raw_dir = self.root / safe_sess
        if raw_dir.is_symlink():
            raise PermissionError("Attachment session directory symlink denied")
        dest_dir = raw_dir.resolve()
        if self.root not in dest_dir.parents and dest_dir != self.root:
            raise PermissionError("Attachment session directory escape")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{att_id}_{safe_file}"
        if dest.is_symlink():
            raise PermissionError("Attachment symlink write denied")
        dest.write_bytes(content)
        rel = str(dest.relative_to(self.root))
        ref = AttachmentRef(
            attachment_id=att_id,
            kind=infer_attachment_kind(mime_type, safe_file),
            filename=safe_file,
            mime_type=mime_type.strip() or DEFAULT_ATTACHMENT_MIME_TYPE,
            size_bytes=len(content),
            local_path=rel,
        )
        try:
            self._write_metadata(ref)
        except OSError:
            dest.unlink(missing_ok=True)
            _metadata_path(dest).unlink(missing_ok=True)
            raise
        with self._index_lock:
            self._index[att_id] = ref
        return ref

    def update_transcript(
        self, attachment_id: str, transcript: str
    ) -> AttachmentRef | None:
        """Persist a transcript on existing attachment metadata."""
        with self._index_lock:
            ref = self._index.get(attachment_id)
        if ref is None:
            return None
        updated = replace(ref, transcript=transcript)
        self._write_metadata(updated)
        with self._index_lock:
            self._index[attachment_id] = updated
        return updated

    def _find_surviving_ref(self, attachment_id: str) -> AttachmentRef | None:
        """Locate any live hardlinked copy of attachment_id under root."""
        for metadata in sorted(self.root.rglob(f"{attachment_id}_*.meta.json")):
            if metadata.is_symlink():
                continue
            resolved_metadata = metadata.resolve()
            if self.root not in resolved_metadata.parents:
                continue
            try:
                ref = _ref_from_metadata(metadata.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
            if ref is None or ref.attachment_id != attachment_id:
                continue
            try:
                backing = self.resolve_path(ref)
            except (FileNotFoundError, PermissionError):
                continue
            if _metadata_path(backing) == resolved_metadata:
                return ref
        return None

    def _rehome_index(self, dead_refs: Sequence[AttachmentRef]) -> None:
        """Re-point index entries whose path died to surviving hardlinks."""
        for dead in dead_refs:
            surviving = self._find_surviving_ref(dead.attachment_id)
            with self._index_lock:
                if self._index.get(dead.attachment_id) != dead:
                    continue
                if surviving is not None:
                    self._index[dead.attachment_id] = surviving
                else:
                    self._index.pop(dead.attachment_id, None)

    def get_ref(self, attachment_id: str) -> AttachmentRef | None:
        """Look up metadata for a stored attachment by ID."""
        with self._index_lock:
            ref = self._index.get(attachment_id)
        if ref is None:
            surviving = self._find_surviving_ref(attachment_id)
            if surviving is not None:
                with self._index_lock:
                    self._index.setdefault(attachment_id, surviving)
            return surviving
        try:
            self.resolve_path(ref)
            return ref
        except (FileNotFoundError, PermissionError):
            pass
        self._rehome_index([ref])
        with self._index_lock:
            return self._index.get(attachment_id)

    def resolve_path(self, ref: AttachmentRef) -> Path:
        """Resolve an AttachmentRef to a verified absolute file under root."""
        raw_rel = Path(ref.local_path)
        if raw_rel.is_absolute() or ".." in raw_rel.parts:
            raise PermissionError(f"Unsafe attachment path: {ref.local_path}")
        cur = self.root
        for part in raw_rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise PermissionError(
                    f"Unsafe attachment path: {ref.local_path}"
                )
        candidate = cur.resolve()
        if self.root not in candidate.parents:
            raise PermissionError(f"Unsafe attachment path: {ref.local_path}")
        if not candidate.is_file():
            raise FileNotFoundError(f"Attachment missing: {ref.attachment_id}")
        return candidate

    def delete_session_dir(self, session_key: str) -> bool:
        """Remove all stored attachments for a purged session safely."""
        dir_name = _session_dir_name(session_key)
        raw_target = self.root / dir_name
        if raw_target.is_symlink():
            return False
        target = raw_target.resolve()
        if self.root not in target.parents:
            return False
        removed = target.exists()
        if removed:
            shutil.rmtree(target)
        if removed:
            with self._index_lock:
                doomed = [
                    ref
                    for ref in self._index.values()
                    if Path(ref.local_path).parts
                    and Path(ref.local_path).parts[0] == dir_name
                ]
            self._rehome_index(doomed)
        return removed

    def prune_expired(self, *, now_epoch: float | None = None) -> int:
        """Delete stored attachment files older than ttl_days."""
        now = time.time() if now_epoch is None else now_epoch
        cutoff = now - (self._ttl_days * 86_400.0)
        removed = 0
        for item in list(self.root.rglob("*")):
            if (
                item.name.endswith(".meta.json")
                or not item.is_file()
                or item.is_symlink()
            ):
                continue
            if item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
                _metadata_path(item).unlink(missing_ok=True)
                relative = item.relative_to(self.root)
                with self._index_lock:
                    doomed = [
                        ref
                        for ref in self._index.values()
                        if Path(ref.local_path) == relative
                    ]
                self._rehome_index(doomed)
                removed += 1
        return removed

    def planned_clone_path(
        self, ref: AttachmentRef, target_session_key: str
    ) -> str:
        """Deterministic root-relative path for a cloned attachment."""
        return (
            f"{_session_dir_name(target_session_key)}/"
            f"{Path(ref.local_path).name}"
        )

    def clone_refs_for_session(
        self, refs: Sequence[AttachmentRef], target_session_key: str
    ) -> dict[str, str]:
        """Hardlink (or copy across filesystems) refs into target session dir.

        Returns a mapping of old root-relative path -> new root-relative path.
        Missing source attachments are skipped so purges never break forks.
        """
        if not refs:
            return {}
        safe_sess = _session_dir_name(target_session_key)
        raw_dir = self.root / safe_sess
        if raw_dir.is_symlink():
            raise PermissionError("Attachment session directory symlink denied")
        dest_dir = raw_dir.resolve()
        if self.root not in dest_dir.parents and dest_dir != self.root:
            raise PermissionError("Attachment session directory escape")
        cloned: dict[str, str] = {}
        for ref in refs:
            try:
                src = self.resolve_path(ref)
            except (FileNotFoundError, PermissionError):
                continue
            rel = self.planned_clone_path(ref, target_session_key)
            dest = self.root / rel
            dest_dir.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink():
                raise PermissionError("Attachment symlink write denied")
            new_ref = replace(ref, local_path=rel)
            try:
                if dest.exists() and dest.samefile(src):
                    if not _metadata_path(dest).is_file():
                        self._write_metadata(new_ref)
                else:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest.unlink(missing_ok=True)
                    try:
                        os.link(src, dest)
                    except OSError:
                        shutil.copy2(src, dest)
                    self._write_metadata(new_ref)
            except OSError:
                continue
            with self._index_lock:
                self._index[ref.attachment_id] = new_ref
            cloned[ref.local_path] = rel
        return cloned
