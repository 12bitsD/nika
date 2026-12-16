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
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from nika.error_view import redact_display_text
from nika.proc import run_bounded_process

from .workspace import HAS_NOFOLLOW_DIR_FD as _HAS_NOFOLLOW_DIR_FD
from .workspace import resolve_dir_nofollow

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_RAW_BYTES = 10 * 1024 * 1024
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
_MUTATING_TOOLS = frozenset({"write", "edit", "batch_edit"})
_READ_TOOLS = frozenset({"read", "grep"})
_STREAM_PATH_RE = re.compile(r'"path"\s*:\s*"((?:\\.|[^"\\])*)"')
_STREAM_CWD_RE = re.compile(r'"cwd"\s*:\s*"((?:\\.|[^"\\])*)"')
_FOLLOW_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "Gemfile",
    "composer.json",
)
_SEARCH_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "target",
        "dist",
        "build",
        "venv",
        ".next",
        ".nuxt",
        ".tox",
    }
)
_FOLLOW_SOURCE_EXTS = frozenset(
    {
        ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go",
        ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".rb", ".sh",
        ".toml", ".yaml", ".yml", ".json", ".md", ".css", ".html",
        ".sql", ".vue", ".svelte",
    }
)
_FOLLOW_BLOCKED_ROOTS = frozenset(
    {
        "/", "/etc", "/usr", "/var", "/proc", "/dev", "/sys", "/run",
        "/bin", "/sbin", "/lib", "/lib64", "/boot", "/opt", "/tmp",
    }
)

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
    "core.excludesFile=/dev/null",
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
    browse_kind: str = "workspace"
    git_roots: tuple[Path, ...] = ()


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
    if s.startswith(("id_", "credentials", "nika.storage.db")):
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
    try:
        return resolve_dir_nofollow(anchor_root, parts)
    except PermissionError:
        raise OSError(errno.ELOOP, "Symlink component denied") from None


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


def resolve_effective_root(
    workspace_roots: Sequence[Path],
    thread_workspace: str | None,
) -> EffectiveRoot | WorkspaceUnavailable:
    """Clamp thread.workspace to configured roots without CWD fallback."""
    roots: list[Path] = []
    for raw_root in workspace_roots:
        try:
            resolved = raw_root.expanduser().resolve()
            if resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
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

    if native_absolute:
        try:
            cand = Path(raw).resolve(strict=False)
        except OSError:
            return WorkspaceUnavailable("workspace_missing")
        matching = [r for r in roots if _contained(r, cand)]
        if not matching:
            return WorkspaceUnavailable("workspace_outside_roots")
        anchor = max(matching, key=lambda p: len(p.parts))
        rel_parts = cand.relative_to(anchor).parts
        if any(is_denied_segment(p) for p in rel_parts):
            return WorkspaceUnavailable("workspace_outside_roots")
    elif raw == ".":
        if len(roots) != 1:
            return WorkspaceUnavailable("workspace_outside_roots")
        anchor, rel_parts = roots[0], ()
    else:
        parts = raw.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return WorkspaceUnavailable("workspace_outside_roots")
        if any(is_denied_segment(p) for p in parts):
            return WorkspaceUnavailable("workspace_outside_roots")
        chosen = next(
            ((r, tuple(parts)) for r in roots if _can_walk(r, parts)),
            None,
        )
        if chosen is None:
            return WorkspaceUnavailable("workspace_missing")
        anchor, rel_parts = chosen

    if not _can_walk(anchor, rel_parts):
        return WorkspaceUnavailable("workspace_missing")
    root_path = anchor.joinpath(*rel_parts) if rel_parts else anchor
    return EffectiveRoot(
        anchor_root=anchor,
        root_rel_parts=tuple(rel_parts),
        root_path=root_path,
        display_name=raw,
    )


def _raw_tool_path_values(tool: Mapping[str, Any]) -> Iterator[str]:
    """Yield raw path/cwd hints before _clean_ws_value drops ~/.nika segments."""
    ws = tool.get("ws")
    if isinstance(ws, Mapping):
        for key in ("path", "cwd"):
            val = ws.get(key)
            if isinstance(val, str):
                yield val
    edit = tool.get("edit")
    if isinstance(edit, Mapping) and isinstance(edit.get("path"), str):
        yield str(edit["path"])
    args = tool.get("args")
    payload: Any = args
    if isinstance(args, str):
        try:
            payload = json.loads(args) if args else None
        except ValueError:
            payload = None
        if not isinstance(payload, Mapping):
            for rex in (_STREAM_PATH_RE, _STREAM_CWD_RE):
                m = rex.search(args[:4096])
                if m:
                    try:
                        decoded = json.loads('"' + m.group(1) + '"')
                    except ValueError:
                        continue
                    if isinstance(decoded, str):
                        yield decoded
    if isinstance(payload, Mapping):
        for key in ("path", "cwd"):
            val = payload.get(key)
            if isinstance(val, str):
                yield val


def _scratch_hint_path(raw: str, sc_root: Path) -> str | None:
    """Accept only clean absolute paths strictly inside scratch_root."""
    val = raw.strip()
    if not val or len(val) > 1024 or _has_control_or_bad_sep(val):
        return None
    redacted = redact_display_text(val)
    if redacted != val or "[REDACTED]" in redacted or "***" in redacted:
        return None
    if not val.startswith("/") or ".." in Path(val).parts:
        return None
    try:
        resolved = Path(val).resolve()
    except OSError:
        return None
    if not _contained(sc_root, resolved) or resolved == sc_root:
        return None
    rel = resolved.relative_to(sc_root).parts
    if any(is_denied_segment(seg) for seg in rel):
        return None
    return str(resolved)


def collect_thread_scratch_paths(
    conn: sqlite3.Connection,
    *,
    thread_key: str,
    scratch_root: Path | None,
    max_rows: int = 80,
) -> list[str]:
    """Extract scratch paths this thread touched from a bounded step window."""
    if scratch_root is None or not thread_key:
        return []
    try:
        sc_root = scratch_root.expanduser().resolve()
    except OSError:
        return []
    step_cap = min(max(1, max_rows), 200)
    rows = conn.execute(
        "SELECT payload_json FROM (SELECT payload_json FROM output_events "
        "WHERE thread_key = ? AND kind = 'step' "
        "ORDER BY seq DESC LIMIT ?)",
        (thread_key, step_cap),
    ).fetchall()
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, Mapping):
            continue
        candidates: list[str] = []
        tools = payload.get("tools")
        if isinstance(tools, list):
            for tool in tools:
                if isinstance(tool, Mapping) and not tool.get("is_error"):
                    candidates.extend(_raw_tool_path_values(tool))
        if payload.get("channel") == "tool_call":
            delta = str(payload.get("args_delta") or "")
            candidates.extend(_raw_tool_path_values({"args": delta}))
        for raw in candidates:
            cleaned = _scratch_hint_path(raw, sc_root)
            if cleaned is not None and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
                if len(out) >= 64:
                    return out
    return out


def authorized_scratch_dirs(
    scratch_root: Path | None, thread_paths: Sequence[str]
) -> list[Path]:
    """Derive scratch subdirectories this thread has touched (server hints)."""
    if scratch_root is None:
        return []
    try:
        root = scratch_root.expanduser().resolve()
    except OSError:
        return []
    out: list[Path] = []
    for raw in thread_paths:
        if not raw or not Path(raw).is_absolute() or ".." in Path(raw).parts:
            continue
        try:
            norm = Path(raw).resolve()
        except OSError:
            continue
        if not _contained(root, norm) or norm == root:
            continue
        rel = norm.relative_to(root).parts
        if any(is_denied_segment(seg) for seg in rel):
            continue
        for depth in range(1, len(rel) + 1):
            cand = root.joinpath(*rel[:depth])
            if cand not in out:
                out.append(cand)
    return out


def resolve_thread_browse_target(
    target: str,
    *,
    workspace_roots: Sequence[Path],
    card_worktree: Path | None = None,
    worktree_root: Path | None = None,
    scratch_root: Path | None = None,
    thread_scratch_paths: Sequence[str] = (),
) -> EffectiveRoot | WorkspaceUnavailable:
    """Authorize an explicit browse target from server-derived thread state.

    Allowed targets are limited to configured workspace roots, this card's
    registered worktree (never sibling cards' worktrees), and scratch
    subdirectories this thread itself touched. Unregistered scratch dirs,
    anchor roots, and ``~/.nika`` are never opened.
    """
    raw = (target or "").strip()
    if not raw:
        return WorkspaceUnavailable("workspace_not_set")
    roots = _resolved_roots(workspace_roots)
    wt_root: Path | None = None
    if worktree_root is not None:
        try:
            wt_root = worktree_root.expanduser().resolve()
        except OSError:
            wt_root = None
    sc_root: Path | None = None
    if scratch_root is not None:
        try:
            sc_root = scratch_root.expanduser().resolve()
        except OSError:
            sc_root = None
    try:
        norm_cand = Path(os.path.normpath(os.path.expanduser(raw)))
        cand = norm_cand.resolve() if norm_cand.is_absolute() else None
    except OSError:
        cand = None

    if wt_root is not None and cand is not None and _contained(wt_root, cand):
        wt_allowed: Path | None = None
        if card_worktree is not None:
            try:
                resolved_wt = card_worktree.expanduser().resolve()
            except OSError:
                resolved_wt = None
            if (
                resolved_wt is not None
                and resolved_wt != wt_root
                and _contained(wt_root, resolved_wt)
            ):
                wt_allowed = resolved_wt
        if wt_allowed is None or not _contained(wt_allowed, cand):
            return WorkspaceUnavailable("workspace_outside_roots")
        eff = resolve_effective_root((wt_root,), raw)
        if (
            isinstance(eff, WorkspaceUnavailable)
            or not _follow_root_allowed(wt_root, eff.root_rel_parts)
        ):
            return WorkspaceUnavailable("workspace_outside_roots")
        return EffectiveRoot(
            anchor_root=eff.anchor_root,
            root_rel_parts=eff.root_rel_parts,
            root_path=eff.root_path,
            display_name=eff.display_name,
            browse_kind="worktree",
            git_roots=tuple(roots),
        )

    if sc_root is not None and cand is not None and _contained(sc_root, cand):
        if cand == sc_root:
            return WorkspaceUnavailable("workspace_outside_roots")
        allowed = authorized_scratch_dirs(sc_root, thread_scratch_paths)
        if not any(_contained(d, cand) for d in allowed):
            return WorkspaceUnavailable("workspace_outside_roots")
        eff = resolve_effective_root((sc_root,), raw)
        if (
            isinstance(eff, WorkspaceUnavailable)
            or not _follow_root_allowed(sc_root, eff.root_rel_parts)
        ):
            return WorkspaceUnavailable("workspace_outside_roots")
        return EffectiveRoot(
            anchor_root=eff.anchor_root,
            root_rel_parts=eff.root_rel_parts,
            root_path=eff.root_path,
            display_name=eff.display_name,
            browse_kind="scratch",
        )

    return resolve_effective_root(roots, raw)


def _resolved_roots(workspace_roots: Sequence[Path]) -> list[Path]:
    roots: list[Path] = []
    for raw_root in workspace_roots:
        try:
            resolved = raw_root.expanduser().resolve()
            if resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
    return roots


def _has_marker_at(anchor: Path, parts: Sequence[str]) -> bool:
    try:
        with _open_dir(anchor, parts) as fd:
            for marker in _FOLLOW_MARKERS:
                try:
                    _stat_no_follow(marker, fd)
                    return True
                except (OSError, WorkspaceFsError):
                    continue
    except (OSError, WorkspaceFsError):
        return False
    return False


def _follow_root_allowed(anchor: Path, parts: Sequence[str]) -> bool:
    if not parts or any(is_denied_segment(s) for s in parts):
        return False
    cand = anchor.joinpath(*parts)
    cstr = str(cand)
    blocked = _FOLLOW_BLOCKED_ROOTS | {str(Path.home().resolve())}
    if cstr in blocked:
        return False
    if any(str(parent) in ("/etc", "/proc", "/sys", "/dev") for parent in cand.parents):
        return False
    return _can_walk(anchor, parts)


def _nearest_project_root(
    anchor: Path, parts: tuple[str, ...]
) -> tuple[str, ...] | None:
    """Climb to the nearest allowed project root; never return anchor."""
    cur = parts
    while cur:
        if _follow_root_allowed(anchor, cur) and _has_marker_at(anchor, cur):
            return cur
        cur = cur[:-1]
    return None


def _regular_file_under(anchor: Path, rel: str) -> bool:
    try:
        clean = normalize_rel_path(rel)
    except PathValidationError:
        return False
    parts = clean.split("/")
    try:
        with _open_dir(anchor, parts[:-1]) as pfd:
            st = _stat_no_follow(parts[-1], pfd)
    except (OSError, WorkspaceFsError):
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _candidate_bases(anchor: Path) -> list[tuple[str, ...]]:
    """Bounded walk (<=2 levels, <=48 dirs) for project dirs under anchor."""
    out: list[tuple[str, ...]] = []
    frontier: list[tuple[str, ...]] = [()]
    for _depth in range(2):
        nxt: list[tuple[str, ...]] = []
        for prefix in frontier:
            try:
                with _open_dir(anchor, prefix) as fd:
                    names = sorted(_list_dir(fd))[:64]
                    for name in names:
                        if len(out) >= 48:
                            return out
                        if is_denied_segment(name) or name.startswith("."):
                            continue
                        try:
                            st = _stat_no_follow(name, fd)
                        except (OSError, WorkspaceFsError):
                            continue
                        if not stat.S_ISDIR(st.st_mode):
                            continue
                        parts = (*prefix, name)
                        out.append(parts)
                        nxt.append(parts)
            except (OSError, WorkspaceFsError):
                continue
        frontier = nxt
        if not frontier or len(out) >= 48:
            break
    return out


def _locate_file_under_roots(
    roots: Sequence[Path], raw_path: str
) -> tuple[Path, tuple[str, ...]] | None:
    """Resolve a touched file path to (anchor, rel_parts) with nofollow checks."""
    if not raw_path or _has_control_or_bad_sep(raw_path):
        return None
    if raw_path.startswith(("~", "/")):
        if raw_path.startswith("~"):
            return None
        norm = Path(os.path.normpath(raw_path))
        matching = [r for r in roots if _contained(r, norm)]
        if not matching:
            return None
        anchor = max(matching, key=lambda r: len(r.parts))
        parts = norm.relative_to(anchor).parts
        if len(parts) < 2:
            return None
        if not _regular_file_under(anchor, "/".join(parts)):
            return None
        return anchor, parts
    parts = tuple(p for p in raw_path.split("/") if p and p != ".")
    if not parts or ".." in parts or any(":" in p for p in parts):
        return None
    rel = "/".join(parts)
    for anchor in roots:
        if _regular_file_under(anchor, rel):
            return anchor, parts
        for base in _candidate_bases(anchor):
            if _regular_file_under(anchor, "/".join((*base, *parts))):
                return anchor, (*base, *parts)
    return None


def _project_or_dir_root(
    anchor: Path, parts: tuple[str, ...]
) -> EffectiveRoot | None:
    if not _follow_root_allowed(anchor, parts):
        return None
    proj = _nearest_project_root(anchor, parts)
    chosen = proj if proj is not None else parts
    if not _follow_root_allowed(anchor, chosen):
        return None
    return EffectiveRoot(
        anchor_root=anchor,
        root_rel_parts=chosen,
        root_path=anchor.joinpath(*chosen),
        display_name="/".join(chosen),
    )


def _match_dir_anchor(
    roots: Sequence[Path], raw: str
) -> tuple[Path, tuple[str, ...]] | None:
    if not raw or _has_control_or_bad_sep(raw) or raw.startswith("~"):
        return None
    if raw.startswith("/"):
        norm = Path(os.path.normpath(raw))
        matching = [r for r in roots if _contained(r, norm)]
        if not matching:
            return None
        anchor = max(matching, key=lambda p: len(p.parts))
        return anchor, norm.relative_to(anchor).parts
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    for anchor in roots:
        if _can_walk(anchor, parts):
            return anchor, tuple(parts)
        for base in _candidate_bases(anchor):
            if _can_walk(anchor, (*base, *parts)):
                return anchor, (*base, *parts)
    return None


def _follow_from_write(
    roots: Sequence[Path], activities: Sequence[Mapping[str, Any]]
) -> EffectiveRoot | None:
    """Bind the latest written file's project root (or parent dir if unmarked)."""
    for act in reversed(activities):
        if act.get("op") != "write" or not act.get("path"):
            continue
        hit = _locate_file_under_roots(roots, str(act["path"]))
        if hit is None:
            continue
        anchor, fparts = hit
        eff = _project_or_dir_root(anchor, fparts[:-1])
        if eff is not None:
            return eff
    return None


def _follow_from_bash_cwd(
    roots: Sequence[Path], activities: Sequence[Mapping[str, Any]]
) -> EffectiveRoot | None:
    for act in reversed(activities):
        cwd_raw = str(act.get("cwd") or "")
        if act.get("op") != "bash" or not cwd_raw.startswith("/"):
            continue
        hit = _match_dir_anchor(roots, cwd_raw)
        if hit is None:
            continue
        eff = _project_or_dir_root(hit[0], hit[1])
        if eff is not None:
            return eff
    return None


def _follow_from_reads(
    roots: Sequence[Path], activities: Sequence[Mapping[str, Any]]
) -> EffectiveRoot | None:
    """Bind a project root backed by >=2 distinct touched source files."""
    by_anchor: dict[Path, dict[tuple[str, ...], set[str]]] = {}
    order: list[tuple[Path, tuple[str, ...]]] = []
    for act in activities:
        if act.get("op") not in ("read", "write") or not act.get("path"):
            continue
        raw_path = str(act["path"])
        if Path(raw_path).suffix.lower() not in _FOLLOW_SOURCE_EXTS:
            continue
        hit = _locate_file_under_roots(roots, raw_path)
        if hit is None:
            continue
        anchor, fparts = hit
        parent = fparts[:-1]
        proj = _nearest_project_root(anchor, parent)
        if proj is None:
            continue
        key = (anchor, proj)
        buckets = by_anchor.setdefault(anchor, {})
        if proj not in buckets:
            buckets[proj] = set()
            order.append(key)
        buckets[proj].add("/".join(fparts))
    for anchor, proj in reversed(order):
        if len(by_anchor[anchor][proj]) >= 2:
            return EffectiveRoot(
                anchor_root=anchor,
                root_rel_parts=proj,
                root_path=anchor.joinpath(*proj),
                display_name="/".join(proj),
            )
    return None


def resolve_followed_root(
    workspace_roots: Sequence[Path],
    thread_workspace: str | None,
    activities: Sequence[Mapping[str, Any]] = (),
) -> EffectiveRoot | WorkspaceUnavailable:
    """Explicit /ws wins when usable; otherwise auto-follow from activity.

    A stale explicit binding (missing or outside configured roots) degrades
    to activity-based follow instead of deadlocking; the original explicit
    error is returned only when no safe activity root can be found either.
    """
    explicit_err: WorkspaceUnavailable | None = None
    if (thread_workspace or "").strip():
        explicit = resolve_effective_root(workspace_roots, thread_workspace)
        if not isinstance(explicit, WorkspaceUnavailable):
            return explicit
        if explicit.reason not in (
            "workspace_missing",
            "workspace_outside_roots",
        ):
            return explicit
        explicit_err = explicit
    roots = _resolved_roots(workspace_roots)
    if not roots:
        return explicit_err or WorkspaceUnavailable("roots_not_configured")
    for probe in (_follow_from_write, _follow_from_bash_cwd, _follow_from_reads):
        eff = probe(roots, activities)
        if eff is not None:
            return eff
    return explicit_err or WorkspaceUnavailable("workspace_not_set")


def _child_dirs_no_follow(anchor: Path, parts: tuple[str, ...]) -> list[str]:
    try:
        with _open_dir(anchor, parts) as fd:
            out: list[str] = []
            for name in sorted(_list_dir(fd)):
                if name.startswith(".") or is_denied_segment(name):
                    continue
                try:
                    st = _stat_no_follow(name, fd)
                except (OSError, WorkspaceFsError):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    out.append(name)
            return out
    except (OSError, WorkspaceFsError):
        return []


_WorkspaceHit = tuple[tuple[int, int, int, str], dict[str, Any]]


def _dir_match_rank(name: str, rel: str, term: str) -> int | None:
    if not term or name == term or rel == term:
        return 0
    if name.startswith(term):
        return 1
    if term in name:
        return 2
    if term in rel:
        return 3
    return None


def _score_workspace_dir(
    anchor: Path, parts: tuple[str, ...], term: str
) -> _WorkspaceHit | None:
    rel = "/".join(parts)
    hay_name = parts[-1].lower()
    hay_rel = rel.lower()
    rank = _dir_match_rank(hay_name, hay_rel, term)
    if rank is None:
        return None
    is_proj = _has_marker_at(anchor, parts)
    return (
        (rank, 0 if is_proj else 1, len(hay_rel), hay_rel),
        {"path": rel, "name": parts[-1], "is_project": is_proj},
    )


def _scan_workspace_dirs(
    anchor: Path,
    term: str,
    *,
    budget: int,
    max_depth: int,
) -> tuple[list[_WorkspaceHit], int, bool]:
    scored: list[_WorkspaceHit] = []
    seen: set[tuple[str, ...]] = set()
    queue: deque[tuple[str, ...]] = deque([()])
    scanned = 0
    while queue and scanned < budget:
        parent = queue.popleft()
        if len(parent) >= max_depth:
            continue
        entries = _child_dirs_no_follow(anchor, parent)
        if not entries:
            continue
        scanned += 1
        for name in entries:
            if name.lower() in _SEARCH_SKIP_DIRS:
                continue
            parts = (*parent, name)
            if parts in seen:
                continue
            seen.add(parts)
            if term or len(parts) == 1:
                hit = _score_workspace_dir(anchor, parts, term)
                if hit is not None:
                    scored.append(hit)
            if term and len(parts) < max_depth:
                queue.append(parts)
    return scored, scanned, scanned >= budget and bool(queue)


def search_workspaces(
    workspace_roots: Sequence[Path],
    query: str = "",
    *,
    max_depth: int = 4,
    scan_limit: int = 600,
    limit: int = 30,
) -> dict[str, Any]:
    """Bounded, nofollow directory search under the configured roots."""
    roots = _resolved_roots(workspace_roots)
    if not roots:
        return {
            "available": True,
            "roots_configured": False,
            "results": [],
            "truncated": False,
        }
    term = (query or "").strip().lower()[:200]
    scored: list[_WorkspaceHit] = []
    remaining = scan_limit
    truncated = False
    per_root = max(120, scan_limit // len(roots))
    for anchor in roots:
        if remaining <= 0:
            truncated = True
            break
        budget = min(remaining, per_root)
        hits, used, hit_limit = _scan_workspace_dirs(
            anchor, term, budget=budget, max_depth=max_depth
        )
        scored.extend(hits)
        remaining -= used
        if hit_limit:
            truncated = True
    scored.sort(key=lambda item: item[0])
    if len(scored) > limit:
        truncated = True
    return {
        "available": True,
        "roots_configured": True,
        "results": [item for _, item in scored[:limit]],
        "truncated": truncated,
    }


def _read_regular_file(
    eff: EffectiveRoot,
    rel: str,
    *,
    byte_cap: int = MAX_FILE_BYTES,
    max_bytes: int = MAX_FILE_BYTES,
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
        if st.st_size > max_bytes:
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
    data, st = _read_regular_file(
        eff, clean, byte_cap=MAX_RAW_BYTES, max_bytes=MAX_RAW_BYTES
    )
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


@dataclass(frozen=True)
class _StatOutcome:
    """Leaf stat result separating parent/stat errors from a missing leaf."""

    st: os.stat_result | None = None
    missing_leaf: bool = False


def _probe_from_stat(outcome: _StatOutcome) -> PathProbe:
    st = outcome.st
    if st is None or stat.S_ISLNK(st.st_mode):
        return PathProbe(False)
    if stat.S_ISDIR(st.st_mode):
        return PathProbe(True, is_dir=True)
    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
        return PathProbe(True, size=st.st_size)
    return PathProbe(False)


def _stat_paths_by_parent(
    eff: EffectiveRoot, rels: Iterable[str]
) -> dict[str, _StatOutcome]:
    """Stat normalized relative paths while sharing one dir_fd per parent."""
    by_parent: dict[str, dict[str, str]] = {}
    for rel in dict.fromkeys(rels):
        if not rel:
            continue
        parent, _, leaf = rel.rpartition("/")
        by_parent.setdefault(parent, {})[leaf] = rel
    out: dict[str, _StatOutcome] = {}
    for parent, leaves in by_parent.items():
        parent_parts = (
            *eff.root_rel_parts,
            *(parent.split("/") if parent else ()),
        )
        try:
            with _open_dir(eff.anchor_root, parent_parts) as pfd:
                for leaf, rel in leaves.items():
                    try:
                        out[rel] = _StatOutcome(st=_stat_no_follow(leaf, pfd))
                    except FileNotFoundError:
                        out[rel] = _StatOutcome(missing_leaf=True)
                    except OSError:
                        out[rel] = _StatOutcome()
        except OSError:
            for rel in leaves.values():
                out[rel] = _StatOutcome()
    return out


def _probe_paths(
    eff: EffectiveRoot, rels: Iterable[str]
) -> dict[str, PathProbe]:
    clean_rels: list[str] = []
    out: dict[str, PathProbe] = {}
    for rel in dict.fromkeys(rels):
        try:
            clean_rels.append(normalize_rel_path(rel))
        except PathValidationError:
            out[rel] = PathProbe(False)
    for rel, outcome in _stat_paths_by_parent(eff, clean_rels).items():
        out[rel] = _probe_from_stat(outcome)
    return out


def probe_path(eff: EffectiveRoot, rel: str) -> PathProbe:
    """Check existence without following symlinks; unsafe paths -> absent."""
    return _probe_paths(eff, (rel,)).get(rel, PathProbe(False))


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
                if is_denied_segment(name):
                    continue
                try:
                    st = _stat_no_follow(name, dfd)
                except OSError:
                    continue
                mode = st.st_mode
                child = f"{clean}/{name}" if clean else name
                if stat.S_ISDIR(mode):
                    dirs.append({"name": name, "path": child, "kind": "dir"})
                elif stat.S_ISREG(mode) and st.st_nlink == 1:
                    files.append(
                        {
                            "name": name,
                            "path": child,
                            "kind": "file",
                            "size": st.st_size,
                            "too_large": st.st_size > MAX_FILE_BYTES,
                        }
                    )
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


def build_file_index(eff: EffectiveRoot) -> FileIndex:
    """Iteratively walk workspace dirs for the Cmd/Ctrl+P fuzzy index."""
    files: list[str] = []
    truncated = False
    frontier: list[tuple[str, int]] = [("", 0)]
    while frontier and len(files) < MAX_INDEX_FILES:
        next_frontier: list[tuple[str, int]] = []
        for prefix, depth in frontier[:400]:
            parts = tuple(prefix.split("/")) if prefix else ()
            try:
                with _open_dir(
                    eff.anchor_root, (*eff.root_rel_parts, *parts)
                ) as dfd:
                    names = sorted(_list_dir(dfd))[:4000]
                    for name in names:
                        if is_denied_segment(name):
                            continue
                        try:
                            st = _stat_no_follow(name, dfd)
                        except OSError:
                            continue
                        child = f"{prefix}/{name}" if prefix else name
                        if stat.S_ISDIR(st.st_mode):
                            if depth + 1 <= 12 and name not in _INDEX_SKIP_DIRS:
                                next_frontier.append((child, depth + 1))
                        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                            files.append(child)
                            if len(files) >= MAX_INDEX_FILES:
                                truncated = True
                                break
            except OSError:
                continue
            if len(files) >= MAX_INDEX_FILES:
                break
        if len(frontier) > 400 or len(next_frontier) > 400:
            truncated = True
        frontier = next_frontier
    if frontier and len(files) >= MAX_INDEX_FILES:
        truncated = True
    files.sort()
    return FileIndex(files=files, total=len(files), truncated=truncated)


def _normalize_touched_rel(raw_path: str, eff: EffectiveRoot) -> str | None:
    if not raw_path or len(raw_path) > 4096:
        return None
    if redact_display_text(raw_path) != raw_path or "[REDACTED]" in raw_path:
        return None
    native_absolute = Path(raw_path).is_absolute()
    if not native_absolute and _has_control_or_bad_sep(raw_path):
        return None
    if native_absolute:
        try:
            norm = Path(os.path.normpath(raw_path))
            if not _contained(eff.root_path, norm):
                return None
            rel = norm.relative_to(eff.root_path).as_posix()
        except (OSError, ValueError):
            return None
    else:
        rel = raw_path
    try:
        return normalize_rel_path(rel)
    except PathValidationError:
        return None


def _clamp_from_stat(clean: str, outcome: _StatOutcome) -> str | None:
    st = outcome.st
    if st is None:
        return clean if outcome.missing_leaf else None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return clean


def _clamp_touched_path(raw_path: str, eff: EffectiveRoot) -> str | None:
    clean = _normalize_touched_rel(raw_path, eff)
    if clean is None:
        return None
    return _clamp_from_stat(clean, _stat_paths_by_parent(eff, (clean,))[clean])


def extract_tool_ws_hint(name: str, arguments: Any) -> dict[str, str] | None:
    """Extract non-sensitive path/cwd hint from tool args or stream prefix."""
    if name in _MUTATING_TOOLS:
        op, key = "write", "path"
    elif name in _READ_TOOLS:
        op, key = "read", "path"
    elif name == "bash":
        op, key = "bash", "cwd"
    else:
        return None
    payload = arguments
    if isinstance(arguments, str):
        try:
            payload = json.loads(arguments) if arguments else None
        except ValueError:
            payload = None
    raw_val: Any = payload.get(key) if isinstance(payload, Mapping) else None
    if not isinstance(raw_val, str) and isinstance(arguments, str):
        rex = _STREAM_CWD_RE if key == "cwd" else _STREAM_PATH_RE
        m = rex.search(arguments[:4096])
        if m:
            try:
                raw_val = json.loads('"' + m.group(1) + '"')
            except ValueError:
                raw_val = None
    if not isinstance(raw_val, str):
        return None
    val = _clean_ws_value(raw_val)
    if val is None:
        return None
    return {"op": op, key: val}


def _clean_ws_value(raw: str) -> str | None:
    """Drop secret-bearing, redacted, or sensitive path/cwd hints."""
    val = raw.strip()
    if not val or len(val) > 1024 or _has_control_or_bad_sep(val):
        return None
    redacted = redact_display_text(val)
    if redacted != val or "[REDACTED]" in redacted or "***" in redacted:
        return None
    segs = val.split("/")
    if any(seg == ".." or is_denied_segment(seg) for seg in segs if seg):
        return None
    return val


class WorkspaceActivityTracker:
    """Bounded per-thread in-memory activity ledger updated on step emit."""

    def __init__(
        self,
        *,
        max_threads: int = 64,
        max_events: int = 200,
        max_session_paths: int = 1024,
    ) -> None:
        self._max_threads = max_threads
        self._max_events = max_events
        self._max_session_paths = max_session_paths
        self._threads: OrderedDict[str, deque[dict[str, Any]]] = OrderedDict()
        self._latest_seq: OrderedDict[str, int] = OrderedDict()
        self._session_paths: OrderedDict[tuple[Any, ...], tuple[str, ...]] = (
            OrderedDict()
        )
        self._lock = threading.Lock()

    def record(
        self,
        thread_key: str,
        *,
        seq: int,
        session_id: str = "",
        specialist: str = "",
        payload: Mapping[str, Any],
        created_at: str = "",
    ) -> None:
        if not thread_key:
            return
        tools = payload.get("tools")
        with self._lock:
            self._latest_seq[thread_key] = max(
                int(seq), self._latest_seq.get(thread_key, 0)
            )
            self._latest_seq.move_to_end(thread_key)
            while len(self._latest_seq) > self._max_threads:
                old_tk, _ = self._latest_seq.popitem(last=False)
                self._threads.pop(old_tk, None)
        if not isinstance(tools, list) or not tools:
            return
        spec = str(specialist or "main")
        sid = str(session_id or "")
        prepared: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, Mapping) or tool.get("is_error"):
                continue
            name = str(tool.get("name") or "")
            hint = _tool_hint_from_step(name, tool)
            if hint is None:
                continue
            path = str(hint.get("path") or "")
            cwd = str(hint.get("cwd") or "")
            if not path and not cwd:
                continue
            prepared.append(
                {
                    "seq": int(seq),
                    "sid": sid,
                    "spec": spec,
                    "tool": name or str(hint.get("op") or ""),
                    "op": str(hint.get("op") or "read"),
                    "path": path,
                    "cwd": cwd,
                    "at": str(created_at or ""),
                }
            )
        if not prepared:
            return
        with self._lock:
            buf = self._threads.get(thread_key)
            if buf is None:
                buf = deque(maxlen=self._max_events)
                self._threads[thread_key] = buf
            self._threads.move_to_end(thread_key)
            buf.extend(prepared)
            while len(self._threads) > self._max_threads:
                old_tk, _ = self._threads.popitem(last=False)
                self._latest_seq.pop(old_tk, None)

    def activities(
        self, thread_key: str, limit: int = 80
    ) -> list[dict[str, Any]]:
        with self._lock:
            buf = self._threads.get(thread_key)
            return list(buf)[-limit:] if buf else []

    def records_after(
        self, thread_key: str, after_seq: int
    ) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            latest = max(int(after_seq), self._latest_seq.get(thread_key, 0))
            buf = self._threads.get(thread_key)
            if not buf:
                return [], latest
            return [r for r in tuple(buf) if r["seq"] > after_seq], latest

    def session_paths_get(self, key: tuple[Any, ...]) -> tuple[str, ...] | None:
        """Cached raw path strings keyed by session watermark + card scope."""
        with self._lock:
            hit = self._session_paths.get(key)
            if hit is not None:
                self._session_paths.move_to_end(key)
            return hit

    def session_paths_put(
        self, key: tuple[Any, ...], paths: tuple[str, ...]
    ) -> None:
        with self._lock:
            self._session_paths[key] = paths
            self._session_paths.move_to_end(key)
            while len(self._session_paths) > self._max_session_paths:
                self._session_paths.popitem(last=False)


def _summary_path(summary: Any) -> str:
    text = str(summary or "").strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        inner = text[1:-1].strip()
        if inner and "…" not in inner and "..." not in inner:
            return inner
    return ""


def _tool_hint_from_step(
    name: str, tool: Mapping[str, Any]
) -> dict[str, str] | None:
    if tool.get("is_error"):
        return None
    ws = tool.get("ws")
    if isinstance(ws, Mapping):
        op = str(ws.get("op") or "")
        path = _clean_ws_value(str(ws.get("path") or ""))
        cwd = _clean_ws_value(str(ws.get("cwd") or ""))
        out: dict[str, str] = {}
        if op:
            out["op"] = op
        if path is not None:
            out["path"] = path
        if cwd is not None:
            out["cwd"] = cwd
        if "path" in out or "cwd" in out:
            return out
    edit = tool.get("edit")
    if isinstance(edit, Mapping) and edit.get("path"):
        hint = extract_tool_ws_hint(
            name if name in _MUTATING_TOOLS else "edit",
            {"path": edit.get("path")},
        )
        if hint is not None:
            return hint
    if tool.get("args"):
        hint = extract_tool_ws_hint(name, tool.get("args"))
        if hint is not None:
            return hint
    spath = _summary_path(tool.get("args_summary"))
    if spath and name in (_MUTATING_TOOLS | _READ_TOOLS):
        return extract_tool_ws_hint(name, {"path": spath})
    return None


def _paths_from_session_payload(payload: dict[str, Any]) -> list[str]:
    out: list[str] = []
    name = payload.get("name")
    if isinstance(name, str) and name in _MUTATING_TOOLS:
        hint = extract_tool_ws_hint(name, payload.get("arguments"))
        if hint and hint.get("path"):
            out.append(hint["path"])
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
            if isinstance(cname, str) and cname in _MUTATING_TOOLS:
                hint = extract_tool_ws_hint(cname, cargs)
                if hint and hint.get("path"):
                    out.append(hint["path"])
    return out


def _rel_cwd(eff: EffectiveRoot, raw_cwd: str) -> str:
    if not raw_cwd:
        return ""
    try:
        if raw_cwd.startswith("/"):
            norm = Path(os.path.normpath(raw_cwd))
            if not _contained(eff.root_path, norm):
                return ""
            rel = norm.relative_to(eff.root_path).as_posix()
        else:
            rel = raw_cwd
        clean = normalize_rel_path(rel, allow_empty=True)
    except (OSError, ValueError, PathValidationError):
        return ""
    if clean and not _can_walk(
        eff.anchor_root, (*eff.root_rel_parts, *clean.split("/"))
    ):
        return ""
    return clean


def compute_active_dir(
    eff: EffectiveRoot,
    ordered_files: Sequence[Mapping[str, Any]],
    cwd: str = "",
) -> str:
    """Latest write parent > in-root bash cwd > latest read parent."""
    for op_want in ("write", "bash", "read"):
        if op_want == "bash":
            rel_cwd = _rel_cwd(eff, cwd)
            if rel_cwd:
                return rel_cwd
            continue
        for item in ordered_files:
            if item.get("op") != op_want:
                continue
            parent = str(item.get("path") or "").rsplit("/", 1)
            if len(parent) == 2:
                return parent[0]
            break
    return ""


def collect_touched_files(
    conn: sqlite3.Connection,
    *,
    thread_key: str,
    eff: EffectiveRoot,
    after_seq: int = 0,
    max_rows: int = 200,
    tracker: WorkspaceActivityTracker | None = None,
    check_paths: Iterable[str] = (),
    followed: bool = False,
) -> dict[str, Any]:
    """Merge hot in-memory hints with a bounded recent step SQL window."""
    mem_records: list[dict[str, Any]] = []
    mem_latest = 0
    if tracker is not None:
        mem_records, mem_latest = tracker.records_after(thread_key, after_seq)

    min_seq = after_seq
    if after_seq == 0:
        row_max = conn.execute(
            "SELECT MAX(seq) AS m FROM output_events WHERE thread_key = ?",
            (thread_key,),
        ).fetchone()
        max_seq_val = int(row_max["m"] or 0) if row_max else 0
        min_seq = max(0, max_seq_val - 400)
    step_cap = min(max(1, max_rows), 200)
    rows = conn.execute(
        "SELECT seq, session_id, specialist, payload_json, created_at "
        "FROM (SELECT seq, session_id, specialist, payload_json, created_at "
        "FROM output_events WHERE thread_key = ? AND kind = 'step' "
        "AND seq > ? ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
        (thread_key, min_seq, step_cap),
    ).fetchall()
    if after_seq == 0 and not rows and not mem_records and min_seq > 0:
        fallback_floor = max(0, max_seq_val - 20000)
        if fallback_floor < min_seq:
            rows = conn.execute(
                "SELECT seq, session_id, specialist, payload_json, created_at "
                "FROM (SELECT seq, session_id, specialist, payload_json, "
                "created_at FROM output_events WHERE thread_key = ? "
                "AND kind = 'step' AND seq > ? "
                "ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
                (thread_key, fallback_floor, step_cap),
            ).fetchall()
    sql_latest = int(rows[-1]["seq"]) if rows else after_seq
    tail_seq = max_seq_val if after_seq == 0 else 0
    latest_seq = max(after_seq, mem_latest, sql_latest, tail_seq)

    records: list[tuple[int, str, str, str, str]] = list(
        (
            int(r["seq"]),
            str(r["sid"]),
            str(r["spec"]),
            str(r["tool"]),
            str(r["path"]),
        )
        for r in mem_records
        if r.get("path")
    )
    cwd_candidates: list[tuple[int, str]] = [
        (int(r["seq"]), str(r["cwd"])) for r in mem_records if r.get("cwd")
    ]
    session_meta: dict[str, dict[str, Any]] = {}
    active_sessions: list[str] = []
    buffers: dict[tuple[str, int, int], dict[str, Any]] = {}
    for row in rows:
        seq = int(row["seq"])
        sid = str(row["session_id"] or "")
        spec = str(row["specialist"] or "main")
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        tools = payload.get("tools")
        is_stream = payload.get("channel") == "tool_call"
        has_tools = isinstance(tools, list) and bool(tools)
        if sid and (has_tools or is_stream):
            meta = session_meta.setdefault(
                sid, {"specs": set(), "seq": seq, "tool": "", "at": ""}
            )
            if spec:
                meta["specs"].add(spec)
            meta["seq"] = max(int(meta["seq"]), seq)
            if row["created_at"]:
                meta["at"] = str(row["created_at"])
            if sid not in active_sessions:
                active_sessions.append(sid)
        if is_stream:
            try:
                step = int(payload.get("step", 0) or 0)
                idx = int(payload.get("index", 0) or 0)
            except (TypeError, ValueError):
                continue
            buf = buffers.setdefault(
                (sid, step, idx),
                {"name": "", "parts": [], "size": 0, "done": False},
            )
            if buf["done"]:
                continue
            if payload.get("name"):
                buf["name"] = str(payload["name"])
            delta = str(payload.get("args_delta", ""))
            if buf["size"] < 4096 and delta:
                buf["parts"].append(delta[: 4096 - buf["size"]])
                buf["size"] += len(delta)
            hint = extract_tool_ws_hint(str(buf["name"]), "".join(buf["parts"]))
            if hint is not None:
                if hint.get("path"):
                    records.append(
                        (seq, sid, spec, str(buf["name"]), hint["path"])
                    )
                if hint.get("cwd"):
                    cwd_candidates.append((seq, hint["cwd"]))
                buf["done"] = True
                buf["parts"] = []
        if isinstance(tools, list):
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                tname = str(tool.get("name") or "")
                if sid and tname in _MUTATING_TOOLS:
                    session_meta[sid]["tool"] = tname
                    session_meta[sid]["seq"] = max(
                        int(session_meta[sid]["seq"]), seq
                    )
                hint = _tool_hint_from_step(tname, tool)
                if hint is None:
                    continue
                if hint.get("path"):
                    records.append(
                        (
                            seq,
                            sid,
                            spec,
                            tname or hint.get("op", ""),
                            hint["path"],
                        )
                    )
                if hint.get("cwd"):
                    cwd_candidates.append((seq, hint["cwd"]))

    has_sessions = (
        conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='session_events'"
        ).fetchone()
        is not None
    )
    if has_sessions:
        card_task_rows = conn.execute(
            "SELECT session_id, origin_event_id, origin_call_id, task_id "
            "FROM tasks WHERE thread_key = ? AND session_id IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 64",
            (thread_key,),
        ).fetchall()
        card_sids = {
            str(r["session_id"]) for r in card_task_rows if r["session_id"]
        }
        card_input_ids = {
            str(r[col])
            for r in card_task_rows
            for col in ("origin_event_id", "origin_call_id", "task_id")
            if r[col]
        }
        if active_sessions:
            scan_sids = [
                s for s in active_sessions if not card_sids or s in card_sids
            ][-8:]
            per_sid = 100
        elif not rows and card_sids:
            scan_sids = list(
                dict.fromkeys(
                    str(r["session_id"])
                    for r in card_task_rows
                    if r["session_id"]
                )
            )[:4]
            per_sid = 50
        else:
            scan_sids = []
            per_sid = 0
        session_db_id = ""
        card_input_ids_fs = frozenset(card_input_ids)
        if tracker is not None and scan_sids and per_sid:
            db_file = str(
                conn.execute("PRAGMA database_list").fetchone()[2] or ""
            )
            session_db_id = db_file or f"mem:{id(conn)}"
        root_key = str(eff.root_path)
        for sid in scan_sids:
            if not per_sid:
                break
            meta = session_meta.get(sid, {})
            specs = sorted(meta.get("specs") or ())
            spec_label = specs[-1] if specs else ""
            seq_rank = int(meta.get("seq") or latest_seq or 0)
            tool_label = str(meta.get("tool") or "edit")
            shared_sid = (
                conn.execute(
                    "SELECT 1 FROM tasks WHERE session_id = ? "
                    "AND thread_key != ? LIMIT 1",
                    (sid, thread_key),
                ).fetchone()
                is not None
            )
            cache_key: tuple[Any, ...] | None = None
            paths: tuple[str, ...] | None = None
            if tracker is not None:
                wm_row = conn.execute(
                    "SELECT seq, event_id FROM session_events "
                    "WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                    (sid,),
                ).fetchone()
                watermark = (
                    (int(wm_row["seq"]), str(wm_row["event_id"]))
                    if wm_row is not None
                    else (0, "")
                )
                cache_key = (
                    session_db_id,
                    thread_key,
                    root_key,
                    sid,
                    per_sid,
                    shared_sid,
                    card_input_ids_fs,
                    watermark,
                )
                paths = tracker.session_paths_get(cache_key)
            if paths is None:
                srows = conn.execute(
                    "SELECT turn, event_type, payload_json FROM session_events "
                    "WHERE session_id = ? AND event_type IN ('input/accepted', "
                    "'tool/call', 'TOOL_CALL', 'assistant/message') "
                    "ORDER BY seq DESC LIMIT ?",
                    (sid, per_sid),
                ).fetchall()
                parsed: list[tuple[int, dict[str, Any]]] = []
                owned_turns: set[int] = set()
                if shared_sid:
                    for irow in conn.execute(
                        "SELECT turn, payload_json FROM session_events "
                        "WHERE session_id = ? AND event_type = 'input/accepted' "
                        "ORDER BY seq DESC LIMIT 64",
                        (sid,),
                    ).fetchall():
                        try:
                            ip = json.loads(str(irow["payload_json"]))
                        except ValueError:
                            continue
                        if (
                            isinstance(ip, dict)
                            and str(ip.get("input_id") or "") in card_input_ids
                        ):
                            owned_turns.add(int(irow["turn"] or 0))
                foreign_turns: set[int] = set()
                for srow in srows:
                    try:
                        sp = json.loads(str(srow["payload_json"]))
                    except ValueError:
                        continue
                    if not isinstance(sp, dict):
                        continue
                    turn_no = int(srow["turn"] or 0)
                    if str(srow["event_type"] or "") == "input/accepted":
                        input_id = str(sp.get("input_id") or "")
                        if input_id and input_id not in card_input_ids:
                            foreign_turns.add(turn_no)
                        continue
                    parsed.append((turn_no, sp))
                extracted: list[str] = []
                for turn_no, sp in parsed:
                    if turn_no in foreign_turns or (
                        shared_sid and turn_no not in owned_turns
                    ):
                        continue
                    extracted.extend(_paths_from_session_payload(sp))
                paths = tuple(extracted)
                if tracker is not None and cache_key is not None:
                    tracker.session_paths_put(cache_key, paths)
            for path in paths:
                records.append((seq_rank, sid, spec_label, tool_label, path))

    check_set: set[str] = set()
    for raw_chk in check_paths:
        try:
            check_set.add(normalize_rel_path(str(raw_chk)))
        except PathValidationError:
            continue
        if len(check_set) >= 200:
            break

    norm_cache: dict[str, str | None] = {}
    clamp_cache: dict[str, str | None] = {}
    candidate_rels: list[str] = list(check_set)
    for *_rest, raw_path in records:
        if not raw_path:
            continue
        if raw_path not in norm_cache:
            norm_cache[raw_path] = _normalize_touched_rel(raw_path, eff)
        clean_rel = norm_cache[raw_path]
        if clean_rel is not None:
            candidate_rels.append(clean_rel)
    stat_map = _stat_paths_by_parent(eff, candidate_rels)

    merged: dict[str, dict[str, Any]] = {}
    for seq, sid, spec, tname, raw_path in sorted(records, key=lambda r: r[0]):
        if not raw_path:
            continue
        if raw_path not in clamp_cache:
            clean_rel = norm_cache[raw_path]
            clamp_cache[raw_path] = (
                _clamp_from_stat(clean_rel, stat_map[clean_rel])
                if clean_rel is not None
                else None
            )
        clean = clamp_cache[raw_path]
        if clean is None:
            continue
        entry = merged.get(clean)
        if entry is None:
            probe = _probe_from_stat(stat_map[clean])
            entry = {
                "path": clean,
                "exists": probe.exists,
                "specialists": set(),
                "last_tool": tname or "edit",
                "last_touched_at": str(
                    session_meta.get(sid, {}).get("at") or ""
                ),
                "last_seq": seq,
                "ops": {"write": 0, "edit": 0, "read": 0},
            }
            merged[clean] = entry
        if spec:
            entry["specialists"].add(spec)
        if seq >= entry["last_seq"] and tname:
            entry["last_tool"] = tname
            entry["last_seq"] = seq
            at = session_meta.get(sid, {}).get("at")
            if at:
                entry["last_touched_at"] = str(at)
        if tname in _READ_TOOLS:
            entry["ops"]["read"] += 1
        elif tname == "write":
            entry["ops"]["write"] += 1
        elif tname:
            entry["ops"]["edit"] += 1

    deleted_paths: list[str] = []
    for clean in check_set:
        entry = merged.get(clean)
        exists = _probe_from_stat(stat_map[clean]).exists
        if not exists:
            deleted_paths.append(clean)
        if entry is not None:
            entry["exists"] = exists
        elif after_seq > 0:
            merged[clean] = {
                "path": clean,
                "exists": exists,
                "specialists": set(),
                "last_tool": "edit",
                "last_touched_at": "",
                "last_seq": after_seq,
                "ops": {"write": 0, "edit": 0, "read": 0},
            }

    ordered = sorted(
        merged.values(),
        key=lambda e: (int(e["last_seq"]), str(e["path"])),
        reverse=True,
    )
    cwd = ""
    for _cseq, raw_cwd in sorted(cwd_candidates, key=lambda x: x[0]):
        rel_cwd = _rel_cwd(eff, raw_cwd)
        if rel_cwd:
            cwd = rel_cwd
    out_files = []
    for entry in ordered[:200]:
        ops = entry["ops"]
        is_write = bool(ops["write"] or ops["edit"])
        out_files.append(
            {
                "path": entry["path"],
                "exists": entry["exists"],
                "specialists": sorted(entry["specialists"]) or ["main"],
                "last_tool": entry["last_tool"],
                "last_touched_at": entry["last_touched_at"],
                "last_seq": entry["last_seq"],
                "ops": ops,
                "op": "write" if is_write else "read",
            }
        )
    active_dir = compute_active_dir(eff, out_files, cwd)
    return {
        "files": out_files,
        "latest_seq": latest_seq,
        "truncated": len(ordered) > 200 or len(rows) >= step_cap,
        "cwd": cwd,
        "active_dir": active_dir,
        "followed": followed,
        "deleted": deleted_paths,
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


def _resolve_git_location(eff: EffectiveRoot, target: Path) -> Path | None:
    """Allow in-anchor git dirs, or linked worktree gitdirs of allowed repos."""
    below = _resolve_below_anchor(eff.anchor_root, target)
    if below is not None:
        return below
    if eff.browse_kind != "worktree" or not eff.git_roots:
        return None
    try:
        lexical = Path(os.path.abspath(os.path.normpath(str(target))))
        resolved = target.resolve(strict=True)
    except OSError:
        return None
    if resolved != lexical or not resolved.is_dir():
        return None
    for root in eff.git_roots:
        if resolved.name == ".git" and _contained(root, resolved.parent):
            return resolved
        if (
            resolved.parent.name == "worktrees"
            and resolved.parent.parent.name == ".git"
            and _contained(root, resolved.parent.parent.parent)
        ):
            base = resolved.parent.parent.parent
            rel = resolved.relative_to(base).parts
            if _can_walk(base, rel):
                return resolved
    return None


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
        raw = _read_small_regular(dot_git, 4096)
        if raw is None:
            return "gitdir_outside_root"
        text = raw.decode("utf-8", errors="replace").strip()
        if not text.startswith("gitdir:"):
            return "gitdir_outside_root"
        target = Path(text[len("gitdir:") :].strip())
        if not target.is_absolute():
            target = eff.root_path / target
        resolved = _resolve_git_location(eff, target)
        if resolved is None:
            return "gitdir_outside_root"
        common_raw = _read_small_regular(resolved / "commondir", 4096)
        if common_raw:
            ctext = common_raw.decode("utf-8", errors="replace").strip()
            cpath = Path(ctext)
            if not cpath.is_absolute():
                cpath = resolved / cpath
            if _resolve_git_location(eff, cpath) is None:
                return "gitdir_outside_root"
    elif not stat.S_ISDIR(st.st_mode):
        return "gitdir_outside_root"
    return ""


def lightweight_git_info(eff: EffectiveRoot) -> dict[str, Any] | None:
    """O(1) branch probe without spawning git; None when worktree/unknown."""
    pre = _preflight_dot_git(eff)
    if pre:
        ctx = GitContext(is_repo=False, degraded=True, degraded_reason=pre)
        return _git_envelope(ctx)
    dot_git = eff.root_path / ".git"
    try:
        st = os.lstat(dot_git)
    except OSError:
        return _git_envelope(GitContext(is_repo=False))
    if not stat.S_ISDIR(st.st_mode):
        return None
    if _has_info_attributes(dot_git):
        ctx = GitContext(
            is_repo=True,
            work_tree=eff.root_path,
            git_dir=dot_git,
            common_dir=dot_git,
            degraded=True,
            degraded_reason="custom_git_attributes",
        )
        return _git_envelope(ctx)
    raw = _read_small_regular(dot_git / "HEAD", 4096)
    if raw is None:
        return None
    head = raw.decode("utf-8", errors="replace").strip()
    info = _git_envelope(GitContext(is_repo=True))
    if head.startswith("ref:"):
        ref = head[4:].strip()
        info["branch"] = (
            ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        )
        try:
            has_ref = (dot_git / ref).exists() or bool(
                _read_small_regular(dot_git / "packed-refs", 65536)
            )
            info["unborn"] = not has_ref
        except OSError:
            pass
    elif re.fullmatch(r"[0-9a-fA-F]{40,64}", head):
        info["detached"] = True
        info["head"] = head
    return info


class WorkspaceGitReader:
    """Bounded, semaphore-limited read-only Git queries for one workspace."""

    def __init__(self, sem: asyncio.Semaphore) -> None:
        self._sem = sem
        self._git_version: tuple[int, int] | None = None
        self._status_cooldowns: dict[str, float] = {}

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
            gd = _resolve_git_location(eff, _abs(lines[2]))
            cd = _resolve_git_location(eff, _abs(lines[3]))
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
        root_key = str(eff.root_path)
        if self._status_cooldowns.get(root_key, 0.0) > time.monotonic():
            cd_ctx = GitContext(
                is_repo=True, degraded=True, degraded_reason="git_timeout"
            )
            return {
                **_git_envelope(cd_ctx), "files": [], "truncated": False
            }
        ctx = await self.discover(eff)
        base = _git_envelope(ctx)
        if ctx.degraded_reason == "git_timeout":
            self._status_cooldowns[root_key] = time.monotonic() + 30.0
        if not ctx.is_repo or ctx.degraded or ctx.work_tree is None:
            return {**base, "files": [], "truncated": False}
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
                "--untracked-files=all" if include_untracked else "--untracked-files=no",
                "-z",
                "--",
                ".",
            ],
        )
        if timed_out or rc is None or rc != 0:
            reason = "git_timeout" if timed_out else "git_unavailable"
            if timed_out:
                self._status_cooldowns[root_key] = time.monotonic() + 30.0
            return {
                **base,
                "degraded": True,
                "degraded_reason": reason,
                "files": [],
                "truncated": False,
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
            xy = ""
            raw_path = ""
            if rec.startswith("1 "):
                parts = rec.split(" ", 8)
                if len(parts) == 9:
                    xy, raw_path = parts[1], parts[8]
            elif rec.startswith("2 "):
                parts = rec.split(" ", 9)
                if len(parts) == 10 and i < len(tokens):
                    xy, raw_path = parts[1], parts[9]
                    orig_raw = tokens[i]
                    i += 1
            elif rec.startswith("u "):
                parts = rec.split(" ", 10)
                if len(parts) == 11:
                    xy, raw_path = parts[1], parts[10]
            elif rec.startswith("? "):
                xy, raw_path = "??", rec[2:]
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
        return {
            **base,
            "files": files[:1000],
            "truncated": len(files) > 1000,
        }

    async def _find_merge_base(
        self, eff: EffectiveRoot, base_commit: str = ""
    ) -> tuple[str, str]:
        candidates = []
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", base_commit):
            candidates.append(base_commit)
        candidates.extend(["origin/main", "main", "origin/master", "master"])
        head_rc, _head_out, _e, head_to = await self._run(
            eff, ["rev-parse", "--verify", "HEAD"]
        )
        if head_to or head_rc != 0:
            return "", ""
        for cand in candidates:
            rc, out, _err, timed_out = await self._run(
                eff, ["merge-base", "HEAD", cand]
            )
            mb = out.strip()
            if (
                not timed_out
                and rc == 0
                and re.fullmatch(r"[0-9a-f]{40}", mb)
            ):
                return cand, mb
        return "", ""

    async def card_changes(
        self, eff: EffectiveRoot, *, base_commit: str = ""
    ) -> dict[str, Any]:
        """Net changes on this branch vs base: committed, staged, unstaged, untracked.

        Files whose content matches the base are excluded even if touched by
        intermediate commits (reverted changes are not net changes).
        """
        ctx = await self.discover(eff)
        base: dict[str, Any] = {
            **_git_envelope(ctx),
            "base_ref": "",
            "merge_base": "",
            "commits": [],
            "files": [],
            "truncated": False,
        }
        if not ctx.is_repo or ctx.degraded or ctx.work_tree is None:
            return base
        if await self._recheck_attrs(ctx):
            return {
                **base,
                "degraded": True,
                "degraded_reason": "custom_git_attributes",
            }
        ref, mb = await self._find_merge_base(eff, base_commit)
        if not mb:
            return base
        base["base_ref"] = ref
        base["merge_base"] = mb
        prefix = eff.root_path.relative_to(ctx.work_tree).as_posix()
        prefix = "" if prefix == "." else prefix + "/"

        def _clean_rel(raw_path: str) -> str | None:
            rel = _strip_prefix(raw_path, prefix)
            if rel is None:
                return None
            try:
                return normalize_rel_path(rel)
            except PathValidationError:
                return None

        diff_fut = self._run(
            eff,
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--name-status",
                "-z",
                mb,
                "--",
                ".",
            ],
        )
        head_fut = self._run(
            eff,
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                f"{mb}..HEAD",
                "--",
                ".",
            ],
        )
        stat_fut = self._run(
            eff,
            ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."],
        )
        log_fut = self._run(
            eff,
            [
                "log",
                "-n",
                "30",
                "--date=iso-strict",
                "--pretty=format:%H%x00%h%x00%an%x00%ad%x00%s",
                f"{mb}..HEAD",
                "--",
            ],
        )
        (rc_d, out_d, _ed, to_d), (rc_h, out_h, _eh, to_h), (
            rc_s,
            out_s,
            _es,
            to_s,
        ), (rc_l, out_l, _el, to_l) = await asyncio.gather(
            diff_fut, head_fut, stat_fut, log_fut
        )

        committed_set: set[str] = set()
        if not to_h and rc_h == 0:
            for tok in out_h.split("\x00"):
                clean = _clean_rel(tok) if tok else None
                if clean:
                    committed_set.add(clean)

        work_state: dict[str, tuple[bool, bool, bool]] = {}
        untracked: list[str] = []
        if not to_s and rc_s == 0:
            tokens = out_s.split("\x00")
            i = 0
            while i < len(tokens):
                rec = tokens[i]
                i += 1
                if len(rec) < 4:
                    continue
                xy, raw_path = rec[:2], rec[3:]
                if xy[0] in ("R", "C") and i < len(tokens):
                    i += 1
                clean = _clean_rel(raw_path)
                if not clean:
                    continue
                is_untracked = xy == "??"
                staged = not is_untracked and xy[0] != " "
                unstaged = not is_untracked and xy[1] != " "
                work_state[clean] = (staged, unstaged, is_untracked)
                if is_untracked:
                    untracked.append(clean)

        by_path: dict[str, dict[str, Any]] = {}
        if not to_d and rc_d == 0:
            tokens = out_d.split("\x00")
            i = 0
            while i + 1 < len(tokens):
                code = tokens[i]
                raw_path = tokens[i + 1]
                i += 2
                if not code:
                    continue
                status = code[0]
                orig = ""
                if status in ("R", "C") and i < len(tokens):
                    orig = raw_path
                    raw_path = tokens[i]
                    i += 1
                clean = _clean_rel(raw_path)
                if not clean:
                    continue
                orig_clean = _clean_rel(orig) if orig else ""
                by_path[clean] = {
                    "path": clean,
                    "status": status,
                    "orig_path": orig_clean or "",
                }
        for clean in untracked:
            if clean not in by_path:
                by_path[clean] = {
                    "path": clean,
                    "status": "A",
                    "orig_path": "",
                }

        files: list[dict[str, Any]] = []
        for clean in sorted(by_path):
            staged, unstaged, is_untracked = work_state.get(
                clean, (False, False, False)
            )
            files.append(
                {
                    **by_path[clean],
                    "committed": clean in committed_set,
                    "staged": staged,
                    "unstaged": unstaged,
                    "untracked": is_untracked,
                }
            )
        commits: list[dict[str, Any]] = []
        if not to_l and rc_l == 0:
            for line in out_l.splitlines():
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
        return {
            **base,
            "commits": commits,
            "files": files[:500],
            "truncated": len(files) > 500,
        }

    async def diff(
        self,
        eff: EffectiveRoot,
        rel: str,
        *,
        staged: bool,
        card: bool = False,
        base_commit: str = "",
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
        mb = ""
        if card:
            _ref, mb = await self._find_merge_base(eff, base_commit)
        rc_ls, out_ls, _e, to_ls = await self._run(
            eff, ["ls-files", "--cached", "-z", "--", clean]
        )
        if to_ls or rc_ls is None:
            reason = "git_timeout" if to_ls else "git_unavailable"
            return {**base, "degraded": True, "degraded_reason": reason}
        tracked = bool(out_ls.strip("\x00"))
        if mb and not tracked:
            rc_b, out_b, _eb, to_b = await self._run(
                eff, ["ls-tree", "--name-only", mb, "--", clean]
            )
            tracked = not to_b and rc_b == 0 and bool(out_b.strip())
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
        if mb:
            args.append(mb)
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


def _status_entry(path: str, orig_path: str, xy: str) -> dict[str, Any]:
    idx = xy[0] if xy else "."
    wt = xy[1] if len(xy) > 1 else "."
    if xy == "??":
        label = "?"
    elif "U" in xy or xy in ("AA", "DD"):
        label = "U"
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
