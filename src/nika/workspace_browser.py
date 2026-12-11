"""Read-only workspace filesystem, touched-file, and hardened Git helpers.

Where supported, filesystem walks pin to ``dir_fd`` with ``O_NOFOLLOW`` so
symlinks, hardlinks, FIFOs, and TOCTOU swaps inside a workspace cannot escape
the configured root or block the daemon. Other platforms use path-based
nofollow checks. Git commands run with a whitelist environment, disabled
hooks/pagers/filters, optional locks off, and a bounded 4s / 64 KiB
subprocess budget.
"""

from __future__ import annotations

import asyncio
import difflib
import errno
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .proc import run_bounded_process

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_WINDOW_BYTES = 128 * 1024
MAX_LINE_CHARS = 4000
MAX_TREE_ENTRIES = 500
MAX_INDEX_FILES = 5000
MAX_GIT_OUTPUT = 64 * 1024
GIT_TIMEOUT_SECONDS = 4.0

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DOUBLE_ENCODED_RE = re.compile(r"%(?:25|2e|2f|5c|00)", re.IGNORECASE)
_DIR_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_FILE_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)
_HAS_NOFOLLOW_DIR_FD = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)
_MUTATING_TOOLS = frozenset({"write", "edit", "batch_edit"})

_RASTER_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_RAW_MIME = {
    **_RASTER_MIME,
    ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".mmd": "text/plain; charset=utf-8",
    ".mermaid": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def _matches_raster_magic(ext: str, data: bytes) -> bool:
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


_DENIED_EXACT = frozenset(
    {
        ".git",
        ".ssh",
        ".nika",
        ".gnupg",
        ".aws",
        ".kube",
        ".docker",
        ".svn",
        ".hg",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".worktrees",
        ".tower",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".gitconfig",
        ".bash_history",
        ".zsh_history",
        ".envrc",
        ".s3cfg",
        ".dockercfg",
    }
)
_DENIED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
    ".jks",
    ".kdbx",
    ".asc",
    ".gpg",
    ".pgp",
    ".ovpn",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".tfvars",
)
_INDEX_SKIP_DIRS = frozenset({"dist", "build", "target", "coverage", "out"})

_GIT_PREFIX = (
    "git",
    "-c",
    "core.pager=cat",
    "-c",
    "color.ui=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.checkStat=minimal",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.untrackedCache=false",
    "-c",
    "status.renames=true",
    "-c",
    "diff.external=",
    "-c",
    "credential.helper=",
    "-c",
    "protocol.allow=never",
    "--no-optional-locks",
    "--no-pager",
)


class PathValidationError(ValueError):
    """Lexical path rejection mapped to HTTP 400 or 403."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class WorkspaceFsError(Exception):
    """Filesystem rejection with deterministic HTTP status and code."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class WorkspaceUnavailable:
    """Reason a thread has no browsable effective workspace root."""

    reason: str


@dataclass(frozen=True)
class EffectiveRoot:
    """Pinned workspace directory relative to a configured anchor root."""

    anchor_root: Path
    root_rel_parts: tuple[str, ...]
    root_path: Path
    display_name: str


@dataclass(frozen=True)
class FileWindow:
    """One bounded, line-numbered slice of a UTF-8 workspace file."""

    path: str
    size: int
    mtime: float
    offset: int
    limit: int
    total_lines: int
    lines: list[str]
    truncated: bool
    truncated_by: str | None
    line_clamped: bool
    next_offset: int | None


@dataclass(frozen=True)
class DirListing:
    """Bounded non-sensitive entries of one workspace directory."""

    path: str
    entries: list[dict[str, Any]]
    truncated: bool


@dataclass(frozen=True)
class FileIndex:
    """Flat list of workspace files for fuzzy palette search."""

    files: list[str]
    total: int
    truncated: bool


@dataclass(frozen=True)
class PathProbe:
    """Symlink-safe existence check for a relative workspace path."""

    exists: bool
    size: int = 0
    is_dir: bool = False


@dataclass(frozen=True)
class GitContext:
    """Discovered Git layout, or a graceful degraded/non-repo state."""

    is_repo: bool
    work_tree: Path | None = None
    git_dir: Path | None = None
    common_dir: Path | None = None
    degraded: bool = False
    degraded_reason: str = ""


def is_denied_segment(name: str) -> bool:
    """Return True when a single path segment may hold credentials/state."""
    s = name.lower()
    if s in _DENIED_EXACT:
        return True
    if s == ".env" or s.startswith(".env."):
        return True
    if s.endswith(_DENIED_SUFFIXES):
        return True
    if s.startswith(("id_", "credentials", "nika.db")):
        return True
    return s == "secrets" or s.startswith("secrets.")


def _has_control_or_bad_sep(raw: str) -> bool:
    if "\\" in raw or _DOUBLE_ENCODED_RE.search(raw):
        return True
    return any(ord(c) < 32 or ord(c) == 127 for c in raw)


def normalize_rel_path(raw: str, *, allow_empty: bool = False) -> str:
    """Validate an already-single-decoded relative POSIX workspace path."""
    if not raw:
        if allow_empty:
            return ""
        raise PathValidationError("invalid_path")
    if len(raw) > 1024 or raw.startswith(("/", "~")):
        raise PathValidationError("invalid_path")
    if _has_control_or_bad_sep(raw):
        raise PathValidationError("invalid_path")
    segs = raw.split("/")
    if len(segs) > 32:
        raise PathValidationError("invalid_path")
    for seg in segs:
        if seg in ("", ".", "..") or len(seg) > 255 or ":" in seg:
            raise PathValidationError("invalid_path")
        if is_denied_segment(seg):
            raise PathValidationError("path_denied")
    return "/".join(segs)


def _direct_dir(anchor_root: Path, parts: Sequence[str]) -> Path:
    current = anchor_root
    for seg in parts:
        candidate = current / seg
        st = os.lstat(candidate)
        if stat.S_ISLNK(st.st_mode):
            raise OSError(
                errno.ELOOP, "Symlink component denied", str(candidate)
            )
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, "Not a directory", str(candidate))
        current = candidate
    return current


@contextmanager
def _open_dir(anchor_root: Path, parts: Sequence[str]) -> Iterator[int | Path]:
    if not _HAS_NOFOLLOW_DIR_FD:
        yield _direct_dir(anchor_root, parts)
        return
    fd = os.open(anchor_root, _DIR_FLAGS)
    try:
        for seg in parts:
            nxt = os.open(seg, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def _open_file(
    target: str | Path, flags: int, *, dir_fd: int | Path | None = None
) -> int:
    if _HAS_NOFOLLOW_DIR_FD:
        return os.open(target, flags, dir_fd=cast(int | None, dir_fd))
    path = target if dir_fd is None else cast(Path, dir_fd) / target
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "Not a regular file", str(path))
    return os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))


def _stat_no_follow(name: str, dir_fd: int | Path) -> os.stat_result:
    if _HAS_NOFOLLOW_DIR_FD:
        return os.stat(name, dir_fd=cast(int, dir_fd), follow_symlinks=False)
    return os.stat(cast(Path, dir_fd) / name, follow_symlinks=False)


def _list_dir(dir_fd: int | Path) -> list[str]:
    if _HAS_NOFOLLOW_DIR_FD:
        return os.listdir(cast(int, dir_fd))
    return os.listdir(cast(Path, dir_fd))


def _fs_error(exc: OSError, *, missing: str) -> WorkspaceFsError:
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return WorkspaceFsError(403, "symlink_denied")
    if exc.errno == errno.ENOENT:
        return WorkspaceFsError(404, missing)
    return WorkspaceFsError(403, "path_denied")


def _contained(base: Path, target: Path) -> bool:
    return target == base or base in target.parents


def _can_walk(anchor: Path, parts: Sequence[str]) -> bool:
    try:
        with _open_dir(anchor, parts):
            return True
    except OSError:
        return False


def _configured_roots(workspace_roots: Sequence[Path]) -> list[Path]:
    roots: list[Path] = []
    for raw_root in workspace_roots:
        try:
            resolved = raw_root.expanduser().resolve()
            if resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
    return roots


def _absolute_anchor(
    raw: str, roots: Sequence[Path]
) -> tuple[Path, tuple[str, ...]] | str:
    try:
        candidate = Path(raw).resolve(strict=False)
    except OSError:
        return "workspace_missing"
    matching = [root for root in roots if _contained(root, candidate)]
    if not matching:
        return "workspace_outside_roots"
    anchor = max(matching, key=lambda p: len(p.parts))
    rel_parts = candidate.relative_to(anchor).parts
    if any(is_denied_segment(part) for part in rel_parts):
        return "workspace_outside_roots"
    return anchor, rel_parts


def _relative_anchor(
    raw: str, roots: Sequence[Path]
) -> tuple[Path, tuple[str, ...]] | str:
    if raw == ".":
        if len(roots) != 1:
            return "workspace_outside_roots"
        return roots[0], ()
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "workspace_outside_roots"
    if any(is_denied_segment(part) for part in parts):
        return "workspace_outside_roots"
    chosen = next(
        ((root, tuple(parts)) for root in roots if _can_walk(root, parts)),
        None,
    )
    return chosen or "workspace_missing"


def resolve_effective_root(
    workspace_roots: Sequence[Path],
    thread_workspace: str | None,
) -> EffectiveRoot | WorkspaceUnavailable:
    """Clamp thread.workspace to configured roots without CWD fallback."""
    roots = _configured_roots(workspace_roots)
    if not roots:
        return WorkspaceUnavailable("roots_not_configured")
    raw = (thread_workspace or "").strip()
    if not raw:
        return WorkspaceUnavailable("workspace_not_set")
    native_absolute = Path(raw).is_absolute()
    if len(raw) > 1024 or (
        not native_absolute and (":" in raw or _has_control_or_bad_sep(raw))
    ):
        return WorkspaceUnavailable("workspace_outside_roots")
    if ".." in raw.split("/"):
        return WorkspaceUnavailable("workspace_outside_roots")
    selected = (
        _absolute_anchor(raw, roots)
        if native_absolute
        else _relative_anchor(raw, roots)
    )
    if isinstance(selected, str):
        return WorkspaceUnavailable(selected)
    anchor, rel_parts = selected
    if not _can_walk(anchor, rel_parts):
        return WorkspaceUnavailable("workspace_missing")
    root_path = anchor.joinpath(*rel_parts) if rel_parts else anchor
    return EffectiveRoot(
        anchor_root=anchor,
        root_rel_parts=tuple(rel_parts),
        root_path=root_path,
        display_name=raw,
    )


def _read_regular_file(
    eff: EffectiveRoot, rel: str, *, byte_cap: int = MAX_FILE_BYTES
) -> tuple[bytes, os.stat_result]:
    parts = rel.split("/")
    try:
        with _open_dir(
            eff.anchor_root, (*eff.root_rel_parts, *parts[:-1])
        ) as pfd:
            try:
                fd = _open_file(parts[-1], _FILE_FLAGS, dir_fd=pfd)
            except OSError as exc:
                raise _fs_error(exc, missing="file_not_found") from exc
    except WorkspaceFsError:
        raise
    except OSError as exc:
        raise _fs_error(exc, missing="file_not_found") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceFsError(403, "not_regular_file")
        if st.st_nlink != 1:
            raise WorkspaceFsError(403, "hardlink_denied")
        if st.st_size > MAX_FILE_BYTES:
            raise WorkspaceFsError(413, "file_too_large")
        chunks: list[bytes] = []
        total = 0
        while total < byte_cap:
            chunk = os.read(fd, min(65536, byte_cap - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), st
    finally:
        os.close(fd)


def read_raw_file(
    eff: EffectiveRoot, rel: str
) -> tuple[bytes, str, os.stat_result]:
    """Read an allowlisted preview artifact with pinned nofollow semantics."""
    clean = normalize_rel_path(rel)
    ext = Path(clean).suffix.lower()
    mime = _RAW_MIME.get(ext)
    if mime is None:
        raise WorkspaceFsError(415, "unsupported_media_type")
    data, st = _read_regular_file(eff, clean)
    if ext in _RASTER_MIME and not _matches_raster_magic(ext, data):
        raise WorkspaceFsError(415, "unsupported_media_type")
    return data, mime, st


def read_file_window(
    eff: EffectiveRoot, rel: str, *, offset: int, limit: int
) -> FileWindow:
    """Read up to ``limit`` lines / 128 KiB starting at 1-based ``offset``."""
    clean = normalize_rel_path(rel)
    data, st = _read_regular_file(eff, clean)
    if b"\x00" in data[:8192]:
        raise WorkspaceFsError(415, "binary_file")
    raw_lines = data.split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    total_lines = len(raw_lines)
    start = offset - 1
    if start >= total_lines:
        return FileWindow(
            path=clean,
            size=st.st_size,
            mtime=st.st_mtime,
            offset=offset,
            limit=limit,
            total_lines=total_lines,
            lines=[],
            truncated=False,
            truncated_by=None,
            line_clamped=False,
            next_offset=None,
        )

    out: list[str] = []
    used = 0
    line_clamped = False
    byte_capped = False
    for raw_line in raw_lines[start : start + limit]:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        text = raw_line.decode("utf-8", errors="replace")
        if len(text) > MAX_LINE_CHARS:
            text = text[:MAX_LINE_CHARS]
            line_clamped = True
        cost = len(text.encode("utf-8")) + (1 if out else 0)
        if out and used + cost > MAX_WINDOW_BYTES:
            byte_capped = True
            break
        if not out and cost > MAX_WINDOW_BYTES:
            encoded = text.encode("utf-8")[:MAX_WINDOW_BYTES]
            text = encoded.decode("utf-8", errors="ignore")
            byte_capped = True
            line_clamped = True
            cost = len(text.encode("utf-8"))
        out.append(text)
        used += cost
        if byte_capped:
            break

    has_more = (start + len(out)) < total_lines
    if byte_capped:
        truncated_by: str | None = "bytes"
    else:
        truncated_by = "lines" if has_more else None
    return FileWindow(
        path=clean,
        size=st.st_size,
        mtime=st.st_mtime,
        offset=offset,
        limit=limit,
        total_lines=total_lines,
        lines=out,
        truncated=has_more or line_clamped,
        truncated_by=truncated_by,
        line_clamped=line_clamped,
        next_offset=offset + len(out) if has_more else None,
    )


def _check_worktree_file(eff: EffectiveRoot, rel: str) -> bool:
    """Return False only on ENOENT; reject unsafe existing files."""
    parts = rel.split("/")
    try:
        with _open_dir(
            eff.anchor_root, (*eff.root_rel_parts, *parts[:-1])
        ) as pfd:
            try:
                st = _stat_no_follow(parts[-1], pfd)
            except FileNotFoundError:
                return False
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        raise WorkspaceFsError(403, "symlink_denied") from exc
    if stat.S_ISLNK(st.st_mode):
        raise WorkspaceFsError(403, "symlink_denied")
    if not stat.S_ISREG(st.st_mode):
        raise WorkspaceFsError(403, "not_regular_file")
    if st.st_nlink != 1:
        raise WorkspaceFsError(403, "hardlink_denied")
    return True


def probe_path(eff: EffectiveRoot, rel: str) -> PathProbe:
    """Check existence without following symlinks; unsafe paths -> absent."""
    try:
        clean = normalize_rel_path(rel)
    except PathValidationError:
        return PathProbe(False)
    parts = clean.split("/")
    try:
        with _open_dir(
            eff.anchor_root, (*eff.root_rel_parts, *parts[:-1])
        ) as pfd:
            st = _stat_no_follow(parts[-1], pfd)
    except OSError:
        return PathProbe(False)
    if stat.S_ISLNK(st.st_mode):
        return PathProbe(False)
    if stat.S_ISDIR(st.st_mode):
        return PathProbe(True, is_dir=True)
    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
        return PathProbe(True, size=st.st_size)
    return PathProbe(False)


def _directory_entry(
    name: str, clean: str, dfd: int | Path
) -> dict[str, Any] | None:
    if is_denied_segment(name):
        return None
    try:
        st = _stat_no_follow(name, dfd)
    except OSError:
        return None
    child = f"{clean}/{name}" if clean else name
    if stat.S_ISDIR(st.st_mode):
        return {"name": name, "path": child, "kind": "dir"}
    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
        return {
            "name": name,
            "path": child,
            "kind": "file",
            "size": st.st_size,
            "too_large": st.st_size > MAX_FILE_BYTES,
        }
    return None


def list_directory(eff: EffectiveRoot, rel: str) -> DirListing:
    """List non-sensitive regular files and real subdirectories."""
    clean = normalize_rel_path(rel, allow_empty=True)
    parts = tuple(clean.split("/")) if clean else ()
    try:
        with _open_dir(eff.anchor_root, (*eff.root_rel_parts, *parts)) as dfd:
            raw_names = _list_dir(dfd)
            raw_capped = len(raw_names) > 20000
            if raw_capped:
                raw_names = sorted(raw_names)[:20000]
            dirs: list[dict[str, Any]] = []
            files: list[dict[str, Any]] = []
            for name in sorted(raw_names):
                entry = _directory_entry(name, clean, dfd)
                if entry is None:
                    continue
                if entry["kind"] == "dir":
                    dirs.append(entry)
                else:
                    files.append(entry)
    except OSError as exc:
        raise _fs_error(exc, missing="dir_not_found") from exc

    def _key(item: dict[str, Any]) -> tuple[str, str]:
        name = str(item["name"])
        return (name.lower(), name)

    entries = sorted(dirs, key=_key) + sorted(files, key=_key)
    truncated = raw_capped or len(entries) > MAX_TREE_ENTRIES
    return DirListing(
        path=clean,
        entries=entries[:MAX_TREE_ENTRIES],
        truncated=truncated,
    )


def _index_entry(
    dfd: int | Path,
    prefix: str,
    depth: int,
    name: str,
    files: list[str],
    next_frontier: list[tuple[str, int]],
) -> None:
    if is_denied_segment(name):
        return
    try:
        st = _stat_no_follow(name, dfd)
    except OSError:
        return
    child = f"{prefix}/{name}" if prefix else name
    if stat.S_ISDIR(st.st_mode):
        if depth + 1 <= 12 and name not in _INDEX_SKIP_DIRS:
            next_frontier.append((child, depth + 1))
    elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
        files.append(child)


def _index_directory(
    eff: EffectiveRoot,
    prefix: str,
    depth: int,
    files: list[str],
    next_frontier: list[tuple[str, int]],
) -> None:
    parts = tuple(prefix.split("/")) if prefix else ()
    try:
        with _open_dir(eff.anchor_root, (*eff.root_rel_parts, *parts)) as dfd:
            names = sorted(_list_dir(dfd))[:4000]
    except OSError:
        return
    for name in names:
        _index_entry(dfd, prefix, depth, name, files, next_frontier)
        if len(files) >= MAX_INDEX_FILES:
            return


def build_file_index(eff: EffectiveRoot) -> FileIndex:
    """Iteratively walk workspace dirs for the Cmd/Ctrl+P fuzzy index."""
    files: list[str] = []
    truncated = False
    frontier: list[tuple[str, int]] = [("", 0)]
    while frontier and len(files) < MAX_INDEX_FILES:
        next_frontier: list[tuple[str, int]] = []
        for prefix, depth in frontier[:400]:
            _index_directory(eff, prefix, depth, files, next_frontier)
            if len(files) >= MAX_INDEX_FILES:
                break
        if len(frontier) > 400 or len(next_frontier) > 400:
            truncated = True
        frontier = next_frontier
    if frontier and len(files) >= MAX_INDEX_FILES:
        truncated = True
    files.sort()
    return FileIndex(files=files, total=len(files), truncated=truncated)


def _touched_relative(raw_path: str, eff: EffectiveRoot) -> str | None:
    if not Path(raw_path).is_absolute():
        return None if _has_control_or_bad_sep(raw_path) else raw_path
    try:
        norm = Path(os.path.normpath(raw_path))
        if not _contained(eff.root_path, norm):
            return None
        return norm.relative_to(eff.root_path).as_posix()
    except (OSError, ValueError):
        return None


def _regular_touched_path(eff: EffectiveRoot, clean: str) -> str | None:
    parts = clean.split("/")
    try:
        with _open_dir(
            eff.anchor_root, (*eff.root_rel_parts, *parts[:-1])
        ) as pfd:
            try:
                st = _stat_no_follow(parts[-1], pfd)
            except FileNotFoundError:
                return clean
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return clean


def _clamp_touched_path(raw_path: str, eff: EffectiveRoot) -> str | None:
    if not raw_path or len(raw_path) > 4096:
        return None
    rel = _touched_relative(raw_path, eff)
    if rel is None:
        return None
    try:
        clean = normalize_rel_path(rel)
    except PathValidationError:
        return None
    return _regular_touched_path(eff, clean)


def _extract_tool_paths(name: str, arguments: Any) -> list[str]:
    if name not in _MUTATING_TOOLS:
        return []
    payload = arguments
    if isinstance(arguments, str):
        try:
            payload = json.loads(arguments)
        except ValueError:
            return []
    if not isinstance(payload, dict):
        return []
    path = payload.get("path")
    return [path] if isinstance(path, str) else []


def _paths_from_session_payload(payload: dict[str, Any]) -> list[str]:
    out: list[str] = []
    name = payload.get("name")
    if isinstance(name, str):
        out.extend(_extract_tool_paths(name, payload.get("arguments")))
    calls = payload.get("tool_calls")
    if not isinstance(calls, list):
        msg = payload.get("message")
        if isinstance(msg, dict):
            calls = msg.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                cname = fn.get("name")
                cargs = fn.get("arguments")
            else:
                cname = call.get("name")
                cargs = call.get("arguments")
            if isinstance(cname, str):
                out.extend(_extract_tool_paths(cname, cargs))
    return out


def collect_touched_files(
    conn: sqlite3.Connection,
    *,
    thread_key: str,
    eff: EffectiveRoot,
    after_seq: int = 0,
    max_rows: int = 2000,
) -> dict[str, Any]:
    """Aggregate write/edit/batch_edit paths from recent session/output events."""
    rows = conn.execute(
        "SELECT seq, session_id, specialist, kind, payload_json, created_at "
        "FROM (SELECT seq, session_id, specialist, kind, payload_json, created_at "
        "FROM output_events WHERE thread_key = ? AND seq > ? "
        "ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
        (thread_key, after_seq, max_rows),
    ).fetchall()
    latest_seq = int(rows[-1]["seq"]) if rows else after_seq
    session_ids = {str(r["session_id"]) for r in rows if r["session_id"]}
    if not session_ids:
        task_rows = conn.execute(
            "SELECT DISTINCT session_id FROM tasks "
            "WHERE thread_key = ? AND session_id IS NOT NULL LIMIT 64",
            (thread_key,),
        ).fetchall()
        session_ids.update(str(r["session_id"]) for r in task_rows)

    records: list[tuple[int, str, str, str, str]] = []
    session_meta: dict[str, dict[str, Any]] = {}
    buffers: dict[tuple[str, int, int], dict[str, Any]] = {}
    for row in rows:
        seq = int(row["seq"])
        sid = str(row["session_id"] or "")
        spec = str(row["specialist"] or "main")
        if sid:
            meta = session_meta.setdefault(
                sid,
                {"specs": set(), "seq": seq, "tool": "", "at": ""},
            )
            if spec:
                meta["specs"].add(spec)
            meta["seq"] = max(int(meta["seq"]), seq)
            if not meta["at"] and row["created_at"]:
                meta["at"] = str(row["created_at"])
        if str(row["kind"]) != "step":
            continue
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("channel") == "tool_call":
            try:
                step = int(payload.get("step", 0) or 0)
                idx = int(payload.get("index", 0) or 0)
            except (TypeError, ValueError):
                continue
            buf = buffers.setdefault(
                (sid, step, idx), {"name": "", "parts": [], "size": 0}
            )
            if payload.get("name"):
                buf["name"] = str(payload["name"])
            delta = str(payload.get("args_delta", ""))
            if buf["size"] < 16384 and delta:
                buf["parts"].append(delta)
                buf["size"] += len(delta)
            text = "".join(buf["parts"])
            try:
                json.loads(text)
            except ValueError:
                continue
            for path in _extract_tool_paths(str(buf["name"]), text):
                records.append((seq, sid, spec, str(buf["name"]), path))
            buf["parts"] = []
            buf["size"] = 0
        for tool in payload.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            tname = str(tool.get("name", ""))
            if tname in _MUTATING_TOOLS and sid in session_meta:
                session_meta[sid]["tool"] = tname
                session_meta[sid]["seq"] = max(
                    int(session_meta[sid]["seq"]), seq
                )

    has_sessions = (
        conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='session_events'"
        ).fetchone()
        is not None
    )
    if has_sessions:
        for sid in sorted(session_ids)[-32:]:
            srows = conn.execute(
                "SELECT payload_json FROM session_events "
                "WHERE session_id = ? AND event_type IN ('tool/call', "
                "'TOOL_CALL', 'assistant/message') ORDER BY seq DESC LIMIT 200",
                (sid,),
            ).fetchall()
            meta = session_meta.get(sid, {})
            specs = sorted(meta.get("specs") or ())
            spec_label = specs[-1] if specs else ""
            seq_rank = int(meta.get("seq") or latest_seq or 0)
            tool_label = str(meta.get("tool") or "")
            for srow in srows:
                try:
                    sp = json.loads(str(srow["payload_json"]))
                except ValueError:
                    continue
                if not isinstance(sp, dict):
                    continue
                for path in _paths_from_session_payload(sp):
                    records.append(
                        (seq_rank, sid, spec_label, tool_label, path)
                    )

    merged: dict[str, dict[str, Any]] = {}
    for seq, _sid, spec, tname, raw_path in records:
        if not raw_path:
            continue
        clean = _clamp_touched_path(raw_path, eff)
        if clean is None:
            continue
        entry = merged.get(clean)
        if entry is None:
            probe = probe_path(eff, clean)
            entry = {
                "path": clean,
                "exists": probe.exists,
                "specialists": set(),
                "last_tool": tname or "edit",
                "last_touched_at": str(
                    session_meta.get(_sid, {}).get("at") or ""
                ),
                "last_seq": seq,
                "ops": {"write": 0, "edit": 0},
            }
            merged[clean] = entry
        if spec:
            entry["specialists"].add(spec)
        if seq >= entry["last_seq"] and tname:
            entry["last_tool"] = tname
            entry["last_seq"] = seq
        op_key = "write" if tname == "write" else "edit"
        if tname:
            entry["ops"][op_key] += 1

    ordered = sorted(
        merged.values(),
        key=lambda e: (int(e["last_seq"]), str(e["path"])),
        reverse=True,
    )
    out_files = []
    for entry in ordered[:200]:
        out_files.append(
            {
                "path": entry["path"],
                "exists": entry["exists"],
                "specialists": sorted(entry["specialists"]) or ["main"],
                "last_tool": entry["last_tool"],
                "last_touched_at": entry["last_touched_at"],
                "last_seq": entry["last_seq"],
                "ops": entry["ops"],
            }
        )
    return {
        "files": out_files,
        "latest_seq": latest_seq,
        "truncated": len(ordered) > 200 or len(rows) >= max_rows,
    }


def _git_env() -> dict[str, str]:
    raw_path = os.environ.get("PATH", "")
    parts = [
        p
        for p in raw_path.split(os.pathsep)
        if Path(p).is_absolute() and ".." not in Path(p).parts
    ]
    return {
        "PATH": os.pathsep.join(parts) or "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.devnull,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ATTR_SOURCE": _EMPTY_TREE,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_SSH_COMMAND": "/bin/false",
    }


def _read_small_regular(path: Path, cap: int = 65536) -> bytes | None:
    try:
        fd = _open_file(path, _FILE_FLAGS)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return os.read(fd, cap)
    except OSError:
        return None
    finally:
        os.close(fd)


def _has_info_attributes(base: Path) -> bool:
    """Return True if $GIT_DIR/info/attributes exists in any form."""
    try:
        os.lstat(base / "info" / "attributes")
        return True
    except OSError:
        return False


def _attrs_present(ctx: GitContext) -> bool:
    return bool(
        (ctx.git_dir and _has_info_attributes(ctx.git_dir))
        or (ctx.common_dir and _has_info_attributes(ctx.common_dir))
    )


def _resolve_below_anchor(anchor: Path, target: Path) -> Path | None:
    try:
        resolved = target.resolve(strict=False)
    except OSError:
        return None
    if not _contained(anchor, resolved):
        return None
    rel_parts = resolved.relative_to(anchor).parts
    if not _can_walk(anchor, rel_parts):
        return None
    return resolved


def _preflight_git_file(eff: EffectiveRoot, dot_git: Path) -> str:
    raw = _read_small_regular(dot_git, 4096)
    if raw is None:
        return "gitdir_outside_root"
    text = raw.decode("utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return "gitdir_outside_root"
    target = Path(text[len("gitdir:") :].strip())
    if not target.is_absolute():
        target = eff.root_path / target
    resolved = _resolve_below_anchor(eff.anchor_root, target)
    if resolved is None:
        return "gitdir_outside_root"
    common_raw = _read_small_regular(resolved / "commondir", 4096)
    if common_raw:
        ctext = common_raw.decode("utf-8", errors="replace").strip()
        cpath = Path(ctext)
        if not cpath.is_absolute():
            cpath = resolved / cpath
        if _resolve_below_anchor(eff.anchor_root, cpath) is None:
            return "gitdir_outside_root"
    return ""


def _preflight_dot_git(eff: EffectiveRoot) -> str:
    """Inspect E/.git before spawning git; return '' or degradation code."""
    try:
        with _open_dir(eff.anchor_root, eff.root_rel_parts) as rfd:
            try:
                st = _stat_no_follow(".git", rfd)
            except FileNotFoundError:
                return ""
    except OSError:
        return "gitdir_outside_root"
    dot_git = eff.root_path / ".git"
    if stat.S_ISLNK(st.st_mode):
        return "git_symlink_untrusted"
    if stat.S_ISREG(st.st_mode):
        return _preflight_git_file(eff, dot_git)
    if not stat.S_ISDIR(st.st_mode):
        return "gitdir_outside_root"
    return ""


class WorkspaceGitReader:
    """Bounded, semaphore-limited read-only Git queries for one workspace."""

    def __init__(self, sem: asyncio.Semaphore) -> None:
        self._sem = sem
        self._git_version: tuple[int, int] | None = None

    async def _version(self, eff: EffectiveRoot) -> tuple[int, int] | None:
        if self._git_version is not None:
            return self._git_version
        rc, out, _err, timed_out = await self._run(eff, ["--version"])
        if timed_out or rc != 0:
            return None
        m = re.search(r"git version (\d+)\.(\d+)", out)
        if not m:
            return None
        self._git_version = (int(m.group(1)), int(m.group(2)))
        return self._git_version

    async def _run(
        self, eff: EffectiveRoot, args: Sequence[str]
    ) -> tuple[int | None, str, str, bool]:
        argv = [
            *_GIT_PREFIX,
            "-c",
            f"safe.directory={eff.root_path}",
            *args,
        ]
        async with self._sem:
            try:
                res = await run_bounded_process(
                    argv,
                    cwd=eff.root_path,
                    env=_git_env(),
                    max_seconds=GIT_TIMEOUT_SECONDS,
                    max_output_bytes=MAX_GIT_OUTPUT,
                )
            except OSError:
                return None, "", "", False
        return res.returncode, res.stdout, res.stderr, res.timed_out

    async def discover(self, eff: EffectiveRoot) -> GitContext:
        pre = await asyncio.to_thread(_preflight_dot_git, eff)
        if pre:
            return GitContext(is_repo=False, degraded=True, degraded_reason=pre)
        rev_fut = self._run(
            eff,
            [
                "rev-parse",
                "--is-inside-work-tree",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
        )
        if self._git_version is None:
            (rc, out, _err, timed_out), _ver = await asyncio.gather(
                rev_fut, self._version(eff)
            )
        else:
            rc, out, _err, timed_out = await rev_fut
        if timed_out:
            return GitContext(
                is_repo=False, degraded=True, degraded_reason="git_timeout"
            )
        if rc is None:
            return GitContext(
                is_repo=False, degraded=True, degraded_reason="git_unavailable"
            )
        if rc != 0:
            return GitContext(is_repo=False)
        lines = out.splitlines()
        if len(lines) < 4 or lines[0].strip() != "true":
            return GitContext(is_repo=False)

        def _abs(raw: str) -> Path:
            p = Path(raw.strip())
            return p if p.is_absolute() else eff.root_path / p

        def _check() -> GitContext:
            wt = _resolve_below_anchor(eff.anchor_root, _abs(lines[1]))
            gd = _resolve_below_anchor(eff.anchor_root, _abs(lines[2]))
            cd = _resolve_below_anchor(eff.anchor_root, _abs(lines[3]))
            if (
                wt is None
                or gd is None
                or cd is None
                or not _contained(wt, eff.root_path)
            ):
                return GitContext(
                    is_repo=False,
                    degraded=True,
                    degraded_reason="gitdir_outside_root",
                )
            ctx = GitContext(
                is_repo=True, work_tree=wt, git_dir=gd, common_dir=cd
            )
            if _attrs_present(ctx):
                return GitContext(
                    is_repo=True,
                    work_tree=wt,
                    git_dir=gd,
                    common_dir=cd,
                    degraded=True,
                    degraded_reason="custom_git_attributes",
                )
            return ctx

        ctx = await asyncio.to_thread(_check)
        if not ctx.is_repo or ctx.degraded:
            return ctx
        # GIT_ATTR_SOURCE requires Git >= 2.40; on older Git a worktree
        # .gitattributes can trigger local filter.*.clean/process commands.
        ver = await self._version(eff)
        if ver is not None and ver < (2, 40):
            rc_f, _o, _e, to_f = await self._run(
                eff,
                ["config", "--local", "--get-regexp", r"^filter\."],
            )
            if not to_f and rc_f == 0:
                return GitContext(
                    is_repo=True,
                    work_tree=ctx.work_tree,
                    git_dir=ctx.git_dir,
                    common_dir=ctx.common_dir,
                    degraded=True,
                    degraded_reason="custom_git_filter",
                )
        return ctx

    @staticmethod
    async def _recheck_attrs(ctx: GitContext) -> bool:
        return await asyncio.to_thread(_attrs_present, ctx)

    async def status(
        self, eff: EffectiveRoot, *, include_untracked: bool = True
    ) -> dict[str, Any]:
        ctx = await self.discover(eff)
        base = _git_envelope(ctx)
        if not ctx.is_repo or ctx.degraded or ctx.work_tree is None:
            return {**base, "files": []}
        if await self._recheck_attrs(ctx):
            return {
                **base,
                "degraded": True,
                "degraded_reason": "custom_git_attributes",
                "files": [],
            }
        rc, out, _err, timed_out = await self._run(
            eff,
            [
                "status",
                "--porcelain=v2",
                "--branch",
                "--untracked-files=all"
                if include_untracked
                else "--untracked-files=no",
                "-z",
                "--",
                ".",
            ],
        )
        if timed_out or rc is None or rc != 0:
            reason = "git_timeout" if timed_out else "git_unavailable"
            return {
                **base,
                "degraded": True,
                "degraded_reason": reason,
                "files": [],
            }
        prefix = eff.root_path.relative_to(ctx.work_tree).as_posix()
        prefix = "" if prefix == "." else prefix + "/"
        tokens = out.split("\x00")
        files: list[dict[str, Any]] = []
        i = 0
        while i < len(tokens):
            rec = tokens[i]
            i += 1
            if not rec:
                continue
            if rec.startswith("# "):
                _parse_branch_header(rec[2:], base)
                continue
            orig_raw = ""
            xy, raw_path = _status_xy(rec)
            if rec.startswith("2 ") and i < len(tokens):
                orig_raw = tokens[i]
                i += 1
            if not raw_path:
                continue
            rel = _strip_prefix(raw_path, prefix)
            if rel is None:
                continue
            try:
                clean = normalize_rel_path(rel)
            except PathValidationError:
                continue
            orig_clean = ""
            orig_rel = _strip_prefix(orig_raw, prefix) if orig_raw else ""
            if orig_rel:
                try:
                    orig_clean = normalize_rel_path(orig_rel)
                except PathValidationError:
                    orig_clean = "[sensitive]"
            files.append(_status_entry(clean, orig_clean, xy))
        return {**base, "files": files[:1000]}

    async def diff(
        self, eff: EffectiveRoot, rel: str, *, staged: bool
    ) -> dict[str, Any]:
        clean = normalize_rel_path(rel)
        ctx = await self.discover(eff)
        base = {
            **_git_envelope(ctx),
            "path": clean,
            "staged": staged,
            "kind": "tracked",
            "patch": "",
            "diff": "",
            "truncated": False,
            "binary": False,
        }
        if not ctx.is_repo or ctx.degraded:
            return base
        if await self._recheck_attrs(ctx):
            return {
                **base,
                "degraded": True,
                "degraded_reason": "custom_git_attributes",
            }
        exists = await asyncio.to_thread(_check_worktree_file, eff, clean)
        rc_ls, out_ls, _e, to_ls = await self._run(
            eff, ["ls-files", "--cached", "-z", "--", clean]
        )
        if to_ls or rc_ls is None:
            reason = "git_timeout" if to_ls else "git_unavailable"
            return {**base, "degraded": True, "degraded_reason": reason}
        tracked = bool(out_ls.strip("\x00"))
        if not tracked and exists and not staged:
            return await asyncio.to_thread(
                self._untracked_diff, eff, clean, base
            )
        if not tracked and not exists and not staged:
            return base

        args = ["diff"]
        if staged:
            args.append("--cached")
        args.extend(["--no-ext-diff", "--no-textconv", "--relative", "-U3"])
        _rc, out, _err, timed_out = await self._run(eff, [*args, "--", clean])
        if timed_out or _rc is None:
            reason = "git_timeout" if timed_out else "git_unavailable"
            return {**base, "degraded": True, "degraded_reason": reason}
        binary = (
            "Binary files " in out or "GIT binary patch" in out or "\x00" in out
        )
        if binary:
            out = out.split("\n@@", 1)[0]
        truncated = len(out.encode("utf-8")) >= MAX_GIT_OUTPUT
        return {
            **base,
            "patch": out,
            "diff": out,
            "truncated": truncated,
            "binary": binary,
        }

    def _untracked_diff(
        self, eff: EffectiveRoot, clean: str, base: dict[str, Any]
    ) -> dict[str, Any]:
        data, _st = _read_regular_file(eff, clean, byte_cap=MAX_GIT_OUTPUT + 1)
        if b"\x00" in data[:8192]:
            msg = f"Binary files /dev/null and b/{clean} differ\n"
            return {
                **base,
                "kind": "untracked",
                "patch": msg,
                "diff": msg,
                "binary": True,
            }
        bytes_capped = len(data) > MAX_GIT_OUTPUT
        text = data[:MAX_GIT_OUTPUT].decode("utf-8", errors="replace")
        body = "\n".join(
            difflib.unified_diff(
                [],
                text.splitlines(),
                fromfile="/dev/null",
                tofile=f"b/{clean}",
                lineterm="",
            )
        )
        header = f"diff --git a/{clean} b/{clean}\nnew file mode 100644\n"
        patch = (header + body + "\n")[:MAX_GIT_OUTPUT]
        return {
            **base,
            "kind": "untracked",
            "patch": patch,
            "diff": patch,
            "truncated": bytes_capped or len(header + body) >= MAX_GIT_OUTPUT,
        }

    async def log(
        self, eff: EffectiveRoot, *, limit: int, rel: str = ""
    ) -> dict[str, Any]:
        clean = normalize_rel_path(rel, allow_empty=True)
        ctx = await self.discover(eff)
        base = {**_git_envelope(ctx), "commits": []}
        if not ctx.is_repo or ctx.degraded:
            return base
        if await self._recheck_attrs(ctx):
            return {
                **base,
                "degraded": True,
                "degraded_reason": "custom_git_attributes",
            }
        rc, out, err, timed_out = await self._run(
            eff,
            [
                "log",
                "-n",
                str(limit),
                "--date=iso-strict",
                "--pretty=format:%H%x00%h%x00%an%x00%ad%x00%s",
                "--relative",
                "--",
                clean or ".",
            ],
        )
        if timed_out or rc is None:
            reason = "git_timeout" if timed_out else "git_unavailable"
            return {**base, "degraded": True, "degraded_reason": reason}
        if rc != 0:
            if "does not have any commits" in err or "HEAD" in err:
                return {**base, "unborn": True}
            return base
        commits: list[dict[str, Any]] = []
        for line in out.splitlines():
            fields = line.split("\x00")
            if len(fields) != 5:
                continue
            sha, short_sha, author, date, subject = fields
            commits.append(
                {
                    "sha": sha,
                    "short_sha": short_sha,
                    "author": author,
                    "date": date,
                    "subject": subject,
                }
            )
        return {**base, "commits": commits}


def _git_envelope(ctx: GitContext) -> dict[str, Any]:
    return {
        "is_repo": ctx.is_repo,
        "degraded": ctx.degraded,
        "degraded_reason": ctx.degraded_reason,
        "branch": "",
        "detached": False,
        "unborn": False,
        "head": "",
        "upstream": "",
        "ahead": 0,
        "behind": 0,
    }


def _parse_branch_header(line: str, out: dict[str, Any]) -> None:
    key, _, val = line.partition(" ")
    if key == "branch.oid":
        if val == "(initial)":
            out["unborn"] = True
        else:
            out["head"] = val
    elif key == "branch.head":
        if val == "(detached)":
            out["detached"] = True
        else:
            out["branch"] = val
    elif key == "branch.upstream":
        out["upstream"] = val
    elif key == "branch.ab":
        parts = val.split()
        if len(parts) == 2:
            try:
                out["ahead"] = int(parts[0].lstrip("+"))
                out["behind"] = int(parts[1].lstrip("-"))
            except ValueError:
                pass


def _strip_prefix(path: str, prefix: str) -> str | None:
    if not prefix:
        return path
    if not path.startswith(prefix):
        return None
    return path[len(prefix) :]


def _status_xy(rec: str) -> tuple[str, str]:
    if rec.startswith("1 "):
        parts = rec.split(" ", 8)
        return (parts[1], parts[8]) if len(parts) == 9 else ("", "")
    if rec.startswith("2 "):
        parts = rec.split(" ", 9)
        return (parts[1], parts[9]) if len(parts) == 10 else ("", "")
    if rec.startswith("u "):
        parts = rec.split(" ", 10)
        return (parts[1], parts[10]) if len(parts) == 11 else ("", "")
    if rec.startswith("? "):
        return "??", rec[2:]
    return "", ""


def _status_entry(path: str, orig_path: str, xy: str) -> dict[str, Any]:
    idx = xy[0] if xy else "."
    wt = xy[1] if len(xy) > 1 else "."
    if xy == "??":
        label = "?"
    elif "U" in xy or xy in ("AA", "DD"):
        label = "U"
    elif "R" in idx:
        label = "R"
    elif wt not in (".", " "):
        label = wt
    else:
        label = idx
    return {
        "path": path,
        "orig_path": orig_path,
        "index_status": idx,
        "worktree_status": wt,
        "status": label,
        "staged": idx not in (".", " ", "?"),
        "unstaged": wt not in (".", " ") or idx == "?",
        "sensitive": False,
    }
