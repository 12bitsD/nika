"""Outbound artifact discovery, containment checks, and link rewriting."""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

_OUTBOUND_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".svg",
        ".pdf",
        ".csv",
        ".zip",
        ".html",
        ".txt",
        ".md",
        ".json",
        ".xlsx",
        ".log",
    }
)
_NATIVE_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_LOCAL_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:file://)?(/[^)\s]+)\)")


def is_native_feishu_image(filename: str, mime_type: str) -> bool:
    ext = Path(filename).suffix.lower()
    return ext in _NATIVE_IMAGE_EXTS and mime_type != "image/svg+xml"


def guess_outbound_mime(path: Path) -> str:
    if path.suffix.lower() == ".svg":
        return "image/svg+xml"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _safe_outbound_path(
    raw: str, allowed_roots: Sequence[Path], max_bytes: int
) -> Path | None:
    if not raw.strip():
        return None
    try:
        path = Path(raw).expanduser().resolve(strict=True)
    except OSError:
        return None
    if not path.is_file() or path.suffix.lower() not in _OUTBOUND_EXTS:
        return None
    resolved_roots = [r.expanduser().resolve() for r in allowed_roots]
    if not any(path.is_relative_to(root) for root in resolved_roots):
        return None
    if path.stat().st_size > max_bytes:
        return None
    return path


def collect_outbound_files(
    reply_text: str,
    trace_assets: Sequence[str],
    *,
    allowed_roots: Sequence[Path],
    max_bytes: int,
) -> tuple[Path, ...]:
    """Collect deduplicated, root-contained artifact paths for delivery."""
    candidates = [str(a) for a in trace_assets]
    candidates.extend(m.group(2) for m in _LOCAL_LINK_RE.finditer(reply_text))
    seen: set[Path] = set()
    out: list[Path] = []
    for raw in candidates:
        path = _safe_outbound_path(raw, allowed_roots, max_bytes)
        if path is not None and path not in seen:
            seen.add(path)
            out.append(path)
    return tuple(out)


def rewrite_local_links(reply_text: str, url_by_path: Mapping[str, str]) -> str:
    """Point local Markdown file links at authenticated /api/attachments URLs."""

    def _sub(match: re.Match[str]) -> str:
        url = url_by_path.get(match.group(2))
        return f"[{match.group(1)}]({url})" if url else match.group(0)

    return _LOCAL_LINK_RE.sub(_sub, reply_text)
