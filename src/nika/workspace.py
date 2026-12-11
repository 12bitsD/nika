"""Workspace filesystem tools and unrestricted host bash.

Spec / Ownership:
- File tools own read/write path containment, symlink denial, `..` traversal
  denial, and protected behavior-file guards (reused by wiki).
- Bash runs commands directly in the deployment environment with sanitized
  environment variables and isolated process-group cleanup.
- JSON Schema types/ranges are validated upstream by nextloop.validate_calls;
  unhandled Path/re/OSError failures pass through ToolRegistry.execute.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import shlex
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Cancelled,
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
)

from .contracts import SpecialistId
from .device_link import (
    DEFAULT_REMOTE_DETACH_TIMEOUT,
    DEFAULT_REMOTE_SYNC_TIMEOUT,
    MAX_REMOTE_DETACH_TIMEOUT,
    DeviceLinkRunner,
    RemoteExecRequest,
)
from .proc import BoundedProcessResult, run_bounded_process
from .tools import NikaToolRuntime

PROTECTED_LOWER = frozenset(
    {"agents.md", "claude.md", ".agents", "skills", "specialists", ".git"}
)
PROTECTED_ANYWHERE = frozenset({"agents.md", "claude.md", ".git"})

SECRET_PREFIXES = (
    "NIKA_",
    "FEISHU_",
    "POCKET_",
    "OPENAI_",
    "ANTHROPIC_",
    "MOONSHOT_",
    "KIMI_",
    "AWS_",
)
SECRET_SUFFIXES = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_COOKIE",
    "_PRIVATE",
)
SECRET_EXACT_KEYS = frozenset({"SSH_AUTH_SOCK"})
ALLOWED_ENV_KEYS = frozenset({"SAFE_KEY"})


@dataclass(frozen=True)
class WorkspaceMount:
    """Allowed workspace roots, scratch roots, and write-denied subtrees."""

    roots: tuple[Path, ...]
    scratch_roots: tuple[Path, ...] = ()
    denied_write_roots: tuple[Path, ...] = ()


@dataclass(frozen=True)
class _BashLimit:
    """Cancellation event and wall-clock timeout for a bash subprocess."""

    cancel: asyncio.Event
    timeout: float


def _is_secret_env_key(key: str) -> bool:
    up = key.upper()
    if up in ALLOWED_ENV_KEYS:
        return False
    return (
        up in SECRET_EXACT_KEYS
        or up.startswith(SECRET_PREFIXES)
        or up.endswith(SECRET_SUFFIXES)
        or "_CREDENTIAL" in up
    )


def _sanitize_env(base_env: Mapping[str, str]) -> dict[str, str]:
    """Strip provider/channel secrets before spawning child shell processes."""
    return {k: v for k, v in base_env.items() if not _is_secret_env_key(k)}


def _allowed_roots_for(
    runtime: NikaToolRuntime, session_id: str, mount: WorkspaceMount
) -> tuple[Path, ...]:
    """Resolve readable/writable roots for caller (top_talent -> scratch only)."""
    ident = runtime.get_identity(session_id)
    if ident is not None and ident.specialist == SpecialistId.TOP_TALENT:
        return tuple(r.expanduser().resolve() for r in mount.scratch_roots)
    combined = (*mount.roots, *mount.scratch_roots)
    return tuple(r.expanduser().resolve() for r in combined)


def _has_symlink_below_root(matching_root: Path, lexical: Path) -> bool:
    """Detect any symlink component strictly below the outermost root alias."""
    matches = [
        a for a in (lexical, *lexical.parents) if a.resolve() == matching_root
    ]
    if not matches:
        return True
    base = next(
        (a for a in reversed(matches) if not a.is_symlink()), matches[-1]
    )
    rel_parts = lexical.relative_to(base).parts
    return any(
        base.joinpath(*rel_parts[: idx + 1]).is_symlink()
        for idx in range(len(rel_parts))
    )


def _check_protected_rel(rel_parts: Sequence[str], raw_path: str) -> None:
    """Reject writes targeting repo root or protected behavior paths."""
    lowered = [p.lower() for p in rel_parts]
    if not lowered:
        raise PermissionError(f"Cannot overwrite root directory: {raw_path}")
    if lowered[0] in PROTECTED_LOWER or any(
        p in PROTECTED_ANYWHERE for p in lowered
    ):
        raise PermissionError(f"Protected behavior path denied: {raw_path}")


def _first_existing_in_roots(raw: Path, roots: Sequence[Path]) -> Path | None:
    if raw.is_absolute():
        return None
    for root in roots:
        candidate = (root / raw).resolve()
        contained = candidate == root or root in candidate.parents
        if contained and candidate.exists():
            return candidate
    return None


def resolve_read_path(raw_path: str, allowed_roots: Sequence[Path]) -> Path:
    """Resolve a read target and enforce containment within allowed_roots."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError("No permitted read roots or empty path")
    raw = Path(raw_path).expanduser()
    existing = _first_existing_in_roots(raw, roots)
    if existing is not None:
        return existing
    resolved = (raw if raw.is_absolute() else (roots[0] / raw)).resolve()
    if any(resolved == root or root in resolved.parents for root in roots):
        return resolved
    raise PermissionError(f"Path outside allowed roots: {raw_path}")


def resolve_write_path(
    raw_path: str,
    allowed_roots: Sequence[Path],
    denied_roots: Sequence[Path] = (),
) -> Path:
    """Resolve a write target: deny '..', escapes, denied roots, symlinks, protected files."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError("No permitted write roots or empty path")
    raw = Path(raw_path).expanduser()
    if ".." in raw.parts:
        raise PermissionError(f"Parent traversal '..' denied: {raw_path}")
    lexical = raw if raw.is_absolute() else (roots[0] / raw)
    resolved = lexical.resolve()
    matching_roots = [r for r in roots if r in resolved.parents]
    if not matching_roots:
        raise PermissionError(f"Write target escapes allowed root: {raw_path}")
    matching_root = max(matching_roots, key=lambda r: len(r.parts))
    resolved_denied = [d.expanduser().resolve() for d in denied_roots]
    if any(resolved == d or d in resolved.parents for d in resolved_denied):
        raise PermissionError(
            f"Denied write root (use dedicated tool): {raw_path}"
        )
    if lexical.is_symlink() or _has_symlink_below_root(matching_root, lexical):
        raise PermissionError(f"Symlink write denied: {raw_path}")
    _check_protected_rel(resolved.relative_to(matching_root).parts, raw_path)
    return resolved


def write_text_atomic(target: Path, content: str) -> None:
    """Atomically write UTF-8 text via sibling temp + replace, keeping mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    mode: int | None = None
    with suppress(FileNotFoundError):
        mode = stat.S_IMODE(target.stat().st_mode)
    if mode is None:
        mask = os.umask(0)
        os.umask(mask)
        mode = 0o666 & ~mask
    fd, tmp = tempfile.mkstemp(prefix=".wish_", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with suppress(OSError):
            Path(tmp).unlink()
        raise


def _apply_edit(target: Path, old_text: str, new_text: str) -> Completed:
    """Replace an exact unique block in target; fail if missing or ambiguous."""
    if not target.is_file():
        return Completed(f"File not found: {target}", is_error=True)
    content = target.read_text(encoding="utf-8")
    occurrences = content.count(old_text)
    if occurrences == 0:
        return Completed("old_text not found in file", is_error=True)
    if occurrences > 1:
        return Completed(
            f"old_text matched {occurrences} times; add context", is_error=True
        )
    write_text_atomic(target, content.replace(old_text, new_text, 1))
    return Completed(f"Edited {target}")


_PRUNED_WALK_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".next",
        ".worktrees",
        ".tower",
        ".idea",
    }
)
_PRUNED_GREP_DIRS = frozenset(
    {"dist", "build", ".local", ".ryugi", ".artideck"}
)
_MAX_GREP_FILE_BYTES = 2 * 1024 * 1024


def _grep_single_file(
    file_path: Path, rx: re.Pattern[str], max_hits: int = 60
) -> list[str]:
    hits: list[str] = []
    with file_path.open("rb") as raw:
        first = raw.read(4096)
        if b"\x00" in first:
            return []
        raw.seek(0)
        for idx, raw_line in enumerate(raw, start=1):
            line = raw_line.decode("utf-8", errors="ignore").rstrip("\r\n")
            if not rx.search(line):
                continue
            hits.append(f"{file_path}:L{idx}: {line.strip()[:140]}")
            if len(hits) >= max_hits:
                break
    return hits


def _is_pruned_dir(name: str, extra: frozenset[str]) -> bool:
    low = name.lower()
    return (
        low in _PRUNED_WALK_DIRS
        or low in extra
        or low.endswith(".egg-info")
    )


def _iter_safe_files(
    root: Path,
    *,
    suffix: str = "",
    extra_prune: frozenset[str] = frozenset(),
) -> Iterator[Path]:
    try:
        with os.scandir(root) as entries:
            ordered = sorted(entries, key=lambda e: e.name)
    except OSError:
        return
    for entry in ordered:
        try:
            if entry.is_dir(follow_symlinks=False):
                if not _is_pruned_dir(entry.name, extra_prune):
                    yield from _iter_safe_files(
                        Path(entry.path), suffix=suffix, extra_prune=extra_prune
                    )
            elif entry.is_file(follow_symlinks=False):
                if not suffix or entry.name.endswith(suffix):
                    yield Path(entry.path)
        except OSError:
            continue


def walk_safe_files(root: Path, *, suffix: str = "") -> list[Path]:
    """Walk regular non-symlink files, pruning VCS/dependency/cache dirs."""
    resolved_root = root.expanduser().resolve()
    if not resolved_root.is_dir():
        return []
    return list(_iter_safe_files(resolved_root, suffix=suffix))


_INDEX_PRUNE_DIRS = frozenset(
    {
        "dist",
        "build",
        "target",
        "coverage",
        ".tox",
        ".nox",
        ".cache",
        ".hg",
        ".svn",
        ".turbo",
        ".nika",
        ".ssh",
        ".gnupg",
        ".aws",
    }
)
_INDEX_MAX_VISITED = 60_000
_INDEX_MAX_FILES = 20_000
_INDEX_MAX_MERGED = 40_000
_INDEX_MAX_DEPTH = 12
_INDEX_SCAN_SECONDS = 0.25
_INDEX_CACHE_SIZE = 16
_INDEX_FALLBACK_TTL = 3.0
_INDEX_FALLBACK_CACHE_SIZE = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# (ref, ref_lower, name_lower, depth)
_FileEntry = tuple[str, str, str, int]


def _is_sensitive_index_name(name: str) -> bool:
    low = name.lower()
    return (
        low.startswith(".env")
        or low == "secrets.env"
        or low.endswith((".pem", ".key"))
        or low.startswith(("id_rsa", "id_ed25519"))
    )


def _resolve_workspace_root(
    raw_ws: str, roots: Sequence[Path]
) -> tuple[Path, Path] | None:
    """Resolve a workspace alias strictly inside configured workspace roots."""
    resolved: list[Path] = []
    for root in roots:
        try:
            cand = root.expanduser().resolve()
            if cand.is_dir():
                resolved.append(cand)
        except OSError:
            continue
    if not resolved:
        return None
    if not raw_ws:
        return resolved[0], resolved[0]
    raw = Path(raw_ws).expanduser()
    if raw.is_absolute():
        try:
            cand = raw.resolve()
        except OSError:
            return None
        matches = [r for r in resolved if cand == r or r in cand.parents]
        if not matches or not cand.is_dir():
            return None
        return cand, max(matches, key=lambda r: len(r.parts))
    for r in resolved:
        try:
            cand = (r / raw).resolve()
            if (cand == r or r in cand.parents) and cand.is_dir():
                return cand, r
        except OSError:
            continue
    return None


def _scan_workspace_files(
    ws_root: Path,
    mount_root: Path,
    deadline: float,
    *,
    ordered: bool = False,
    match_query: str = "",
) -> tuple[tuple[_FileEntry, ...], bool]:
    """Iteratively scan regular files within depth/entry/file/time budgets."""
    entries: list[_FileEntry] = []
    stack: list[tuple[Path, int]] = [(ws_root, 0)]
    visited = 0
    truncated = False
    while stack:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                items = (
                    sorted(it, key=lambda e: e.name, reverse=True)
                    if ordered
                    else list(it)
                )
        except OSError:
            continue
        for entry in items:
            visited += 1
            if visited > _INDEX_MAX_VISITED:
                return tuple(entries), True
            if visited % 256 == 0 and time.monotonic() > deadline:
                return tuple(entries), True
            name = entry.name
            if _CONTROL_CHARS.search(name):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if _is_pruned_dir(name, _INDEX_PRUNE_DIRS):
                        continue
                    if depth < _INDEX_MAX_DEPTH:
                        stack.append((Path(entry.path), depth + 1))
                    else:
                        truncated = True
                elif entry.is_file(follow_symlinks=False):
                    if _is_sensitive_index_name(name):
                        continue
                    ref = Path(entry.path).relative_to(mount_root).as_posix()
                    low_ref = ref.lower()
                    low_name = name.lower()
                    if (
                        match_query
                        and _score_file(match_query, ref, low_ref, low_name)
                        is None
                    ):
                        continue
                    entries.append((ref, low_ref, low_name, depth))
                    if len(entries) >= _INDEX_MAX_FILES:
                        return tuple(entries), True
            except OSError:
                continue
    return tuple(entries), truncated


def _has_pruned_component(parts: Sequence[str]) -> bool:
    return any(_is_pruned_dir(p, _INDEX_PRUNE_DIRS) for p in parts)


def _is_allowed_index_ref(ref: str, ws_prefix: str) -> bool:
    """Verify no directory below ws_root is pruned and filename is safe."""
    rel = ref[len(ws_prefix) :] if ws_prefix else ref
    parts = rel.split("/")
    if _has_pruned_component(parts[:-1]):
        return False
    name = parts[-1]
    return not (
        _is_sensitive_index_name(name) or _CONTROL_CHARS.search(name)
    )


def _safe_query_subdir(ws_root: Path, query: str) -> Path | None:
    """Resolve a literal directory prefix from query strictly inside ws_root."""
    if "/" not in query or "\x00" in query:
        return None
    raw = query.strip().strip("/")
    if not raw:
        return None
    parts = raw.split("/")[:-1]
    if (
        not parts
        or any(p in ("", ".", "..") for p in parts)
        or _has_pruned_component(parts)
    ):
        return None
    try:
        cand = ws_root.joinpath(*parts).resolve()
        if not ((cand == ws_root or ws_root in cand.parents) and cand.is_dir()):
            return None
        if _has_pruned_component(cand.relative_to(ws_root).parts):
            return None
        return cand
    except OSError:
        return None


def _rank_entries(
    entries: Sequence[_FileEntry], query_lower: str, limit: int
) -> list[_FileEntry]:
    if not query_lower:
        return sorted(entries, key=lambda e: (e[3], e[0]))[:limit]
    q = query_lower
    scored: list[tuple[int, str, _FileEntry]] = []
    seen: set[str] = set()
    for entry in entries:
        if q in entry[1]:
            sc = _score_file(q, entry[0], entry[1], entry[2])
            if sc is not None:
                seen.add(entry[0])
                scored.append((-sc, entry[0], entry))
    if len(scored) < limit:
        for entry in entries:
            if entry[0] in seen:
                continue
            sc = _score_file(q, entry[0], entry[1], entry[2])
            if sc is not None:
                scored.append((-sc, entry[0], entry))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _score_file(
    query: str, ref: str, ref_lower: str, name_lower: str
) -> int | None:
    """Subsequence match query against ref; higher score is a better hit."""
    pos = 0
    score = 100 - min(len(ref), 100)
    prev_idx = -2
    for ch in query:
        idx = ref_lower.find(ch, pos)
        if idx < 0:
            return None
        if idx == prev_idx + 1:
            score += 3
        if idx == 0 or ref_lower[idx - 1] in "/_-.":
            score += 2
        prev_idx = idx
        pos = idx + 1
    if name_lower.startswith(query):
        score += 200
    elif query in name_lower:
        score += 120
    elif query in ref_lower:
        score += 60
    return score


class WorkspaceFileIndex:
    """Short-TTL single-flight LRU snapshot index for composer file mentions."""

    def __init__(
        self,
        *,
        ttl: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._cond = threading.Condition(threading.Lock())
        self._cache: OrderedDict[
            str, tuple[float, tuple[_FileEntry, ...], bool]
        ] = OrderedDict()
        self._inflight: set[str] = set()
        self._fallback_cache: OrderedDict[
            tuple[str, str], tuple[float, tuple[_FileEntry, ...]]
        ] = OrderedDict()

    def _snapshot(
        self, ws_root: Path, mount_root: Path
    ) -> tuple[tuple[_FileEntry, ...], bool]:
        key = str(ws_root)
        with self._cond:
            while True:
                hit = self._cache.get(key)
                if hit is not None and hit[0] > self._clock():
                    self._cache.move_to_end(key)
                    return hit[1], hit[2]
                if key not in self._inflight:
                    self._inflight.add(key)
                    break
                self._cond.wait(timeout=1.0)
        try:
            deadline = self._clock() + _INDEX_SCAN_SECONDS
            entries, truncated = _scan_workspace_files(
                ws_root, mount_root, deadline
            )
            with self._cond:
                expires = self._clock() + self._ttl
                self._cache[key] = (expires, entries, truncated)
                self._cache.move_to_end(key)
                while len(self._cache) > _INDEX_CACHE_SIZE:
                    self._cache.popitem(last=False)
            return entries, truncated
        finally:
            with self._cond:
                self._inflight.discard(key)
                self._cond.notify_all()

    def _ws_prefix(self, ws_root: Path, mount_root: Path) -> str:
        if ws_root == mount_root:
            return ""
        return ws_root.relative_to(mount_root).as_posix() + "/"

    def _fallback_entries(
        self, ws_root: Path, mount_root: Path, query: str
    ) -> tuple[_FileEntry, ...]:
        ws_prefix = self._ws_prefix(ws_root, mount_root)
        deadline = self._clock() + _INDEX_SCAN_SECONDS
        q = query.lower()
        subdir = _safe_query_subdir(ws_root, query)
        entries: tuple[_FileEntry, ...] = ()
        if subdir is not None:
            entries, _ = _scan_workspace_files(
                subdir, mount_root, deadline, ordered=True, match_query=q
            )
        if not entries:
            entries, _ = _scan_workspace_files(
                ws_root, mount_root, deadline, ordered=True, match_query=q
            )
        return tuple(
            e for e in entries if _is_allowed_index_ref(e[0], ws_prefix)
        )

    def _cached_fallback(
        self, key: tuple[str, str]
    ) -> tuple[_FileEntry, ...] | None:
        with self._cond:
            hit = self._fallback_cache.get(key)
            if hit is None:
                return None
            if hit[0] <= self._clock():
                del self._fallback_cache[key]
                return None
            self._fallback_cache.move_to_end(key)
            return hit[1]

    def _store_fallback(
        self, key: tuple[str, str], entries: tuple[_FileEntry, ...]
    ) -> None:
        expires = self._clock() + min(self._ttl, _INDEX_FALLBACK_TTL)
        with self._cond:
            self._fallback_cache[key] = (expires, entries)
            self._fallback_cache.move_to_end(key)
            while len(self._fallback_cache) > _INDEX_FALLBACK_CACHE_SIZE:
                self._fallback_cache.popitem(last=False)

    def _merge_snapshot(
        self,
        ws_root: Path,
        mount_root: Path,
        entries: tuple[_FileEntry, ...],
        extra: tuple[_FileEntry, ...],
    ) -> tuple[_FileEntry, ...]:
        ws_prefix = self._ws_prefix(ws_root, mount_root)
        seen = {e[0] for e in entries}
        merged = list(entries)
        for item in extra:
            if item[0] not in seen and _is_allowed_index_ref(
                item[0], ws_prefix
            ):
                seen.add(item[0])
                merged.append(item)
                if len(merged) >= _INDEX_MAX_MERGED:
                    break
        out = tuple(merged)
        key = str(ws_root)
        with self._cond:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache[key] = (hit[0], out, hit[2])
                self._cache.move_to_end(key)
        return out

    def search(
        self,
        raw_ws: str,
        roots: Sequence[Path],
        query: str,
        limit: int,
    ) -> dict[str, Any]:
        """Resolve workspace, scan via cache, and return ranked file hits."""
        resolved = _resolve_workspace_root(raw_ws, roots)
        if resolved is None:
            return {
                "workspace": raw_ws,
                "workspace_found": False,
                "truncated": False,
                "files": [],
            }
        ws_root, mount_root = resolved
        entries, truncated = self._snapshot(ws_root, mount_root)
        q = query.lower()
        picked = _rank_entries(entries, q, limit)
        if q and truncated and len(picked) < limit:
            fb_key = (str(ws_root), q)
            extra = self._cached_fallback(fb_key)
            if extra is None:
                extra = self._fallback_entries(ws_root, mount_root, query)
                self._store_fallback(fb_key, extra)
            if extra:
                entries = self._merge_snapshot(
                    ws_root, mount_root, entries, extra
                )
                picked = _rank_entries(entries, q, limit)
        prefix = self._ws_prefix(ws_root, mount_root)
        files = [
            {
                "path": ref[len(prefix) :],
                "ref": ref,
                "name": ref.rsplit("/", 1)[-1],
                "dir": ref[len(prefix) :].rpartition("/")[0],
            }
            for ref, _, _, _ in picked
        ]
        return {
            "workspace": raw_ws,
            "workspace_found": True,
            "truncated": truncated,
            "files": files,
        }


def _collect_grep_files(target: Path) -> Iterable[Path]:
    """Lazily yield regular files under target, pruning build/output dirs."""
    if target.is_file():
        return () if target.is_symlink() else (target,)
    if not target.is_dir():
        return ()
    return _iter_safe_files(target, extra_prune=_PRUNED_GREP_DIRS)


def _run_grep_sync(target: Path, pattern: str) -> Completed:
    """Search regex pattern across regular files; invalid regex propagates."""
    rx = re.compile(pattern)
    hits: list[str] = []
    for f in _collect_grep_files(target):
        try:
            if f.stat().st_size > _MAX_GREP_FILE_BYTES:
                continue
            hits.extend(_grep_single_file(f, rx, 60 - len(hits)))
        except OSError:
            continue
        if len(hits) >= 60:
            break
    if not hits:
        return Completed(f"No matches for pattern: {pattern}")
    return Completed("\n".join(hits[:60]))


def _decode_bash_result(result: BoundedProcessResult) -> Completed:
    combined = (result.stdout[:32_000] + result.stderr[:32_000]).strip()
    return Completed(
        combined or f"(exit {result.returncode})",
        is_error=(result.returncode != 0),
    )


_LOCAL_DEFAULT_TIMEOUT = 30.0
_LOCAL_MAX_TIMEOUT = 300.0


def _resolve_bash_cwd(raw_cwd: str) -> Path:
    return Path(raw_cwd).expanduser().resolve() if raw_cwd else Path.cwd()


def _local_bash_timeout(raw_timeout: Any) -> float:
    timeout = (
        _LOCAL_DEFAULT_TIMEOUT if raw_timeout is None else float(raw_timeout)
    )
    invalid = (
        not math.isfinite(timeout)
        or timeout <= 0
        or timeout > _LOCAL_MAX_TIMEOUT
    )
    if invalid:
        raise ValueError(
            f"timeout_seconds must be finite and in (0, {_LOCAL_MAX_TIMEOUT:g}]"
        )
    return timeout


_GIT_PLAN_OVERRIDES = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "diff.external=",
    "-c",
    "color.ui=false",
)


def _minimal_plan_env(clean_env: Mapping[str, str]) -> dict[str, str]:
    """Minimal non-inheriting environment that blocks repo/env config RCE."""
    raw_path = str(clean_env.get("PATH") or "/usr/local/bin:/usr/bin:/bin")
    safe_parts = [
        p for p in raw_path.split(":") if p.startswith("/") and ".." not in p
    ]
    return {
        "PATH": ":".join(safe_parts) or "/usr/bin:/bin",
        "HOME": str(clean_env.get("HOME") or Path.home()),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "RG_NO_CONFIG": "1",
        "GREP_OPTIONS": "",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
    }


async def run_plan_readonly_command(
    command: str,
    cwd: Path,
    clean_env: Mapping[str, str],
    limit: _BashLimit,
) -> ToolOutcome:
    """Execute a Plan-Mode read-only command WITHOUT invoking any shell."""
    from .plan_mode import classify_plan_bash

    allowed, reason = classify_plan_bash(command)
    if not allowed:
        return Completed(reason, is_error=True)
    argv = shlex.split(command, posix=True)
    if argv and argv[0].rsplit("/", 1)[-1] == "git":
        argv = [argv[0], *_GIT_PLAN_OVERRIDES, *argv[1:]]
    env = _minimal_plan_env(clean_env)
    result = await run_bounded_process(
        argv,
        cwd=cwd,
        env=env,
        max_seconds=min(limit.timeout, 30.0),
        cancel=limit.cancel,
    )
    if result.cancelled:
        return Cancelled(
            settled=True, partial_content="Command cancelled; pgid killed"
        )
    if result.timed_out:
        return Completed(
            f"Command timed out after {limit.timeout}s (process group killed)",
            is_error=True,
        )
    return _decode_bash_result(result)


async def _run_bash_command(
    command: str,
    cwd: Path,
    clean_env: Mapping[str, str],
    limit: _BashLimit,
) -> ToolOutcome:
    """Execute bash in a new session; SIGKILL entire pgid on cancel or timeout."""
    result = await run_bounded_process(
        ["/bin/bash", "-c", command],
        cwd=cwd,
        env=clean_env,
        max_seconds=limit.timeout,
        cancel=limit.cancel,
    )
    if result.cancelled:
        return Cancelled(
            settled=True, partial_content="Command cancelled; pgid killed"
        )
    if result.timed_out:
        return Completed(
            f"Command timed out after {limit.timeout}s (process group killed)",
            is_error=True,
        )
    return _decode_bash_result(result)


WRITE_SPEC = ToolSpec(
    name="write",
    description="在工作区内新建或覆盖文件",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

EDIT_SPEC = ToolSpec(
    name="edit",
    description="替换工作区文件中唯一匹配的文本块",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "old_text": {"type": "string", "minLength": 1},
            "new_text": {"type": "string"},
        },
        "required": ["path", "old_text", "new_text"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

BATCH_EDIT_SPEC = ToolSpec(
    name="batch_edit",
    description="单次原子应用多段 old_text/new_text 替换到同一工作区文件",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "edits": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "old_text": {"type": "string", "minLength": 1},
                        "new_text": {"type": "string"},
                    },
                    "required": ["old_text", "new_text"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["path", "edits"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

GREP_SPEC = ToolSpec(
    name="grep",
    description="在工作区文件中使用正则表达式搜索内容",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1},
            "path": {
                "type": "string",
                "description": "搜索起点文件或目录，默认工作区根目录",
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

BASH_SPEC = ToolSpec(
    name="bash",
    description="在本机或指定 Device Link 设备执行 shell 命令（默认同步，超时杀进程）",
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "cwd": {
                "type": "string",
                "description": "执行目录，本机默认当前目录，远端由节点校验",
            },
            "timeout_seconds": {
                "type": ["number", "null"],
                "minimum": 0,
                "maximum": MAX_REMOTE_DETACH_TIMEOUT,
                "description": (
                    "超时秒数：同步默认 30（范围 0.1-300）；detach=true 时 "
                    "默认 3600（0 表示不限时，上限 86400）"
                ),
            },
            "device": {
                "type": ["string", "null"],
                "description": "Device Link 设备名；不填或 local 表示本机执行",
            },
            "detach": {
                "type": "boolean",
                "description": (
                    "仅配合 device 使用：true 立即返回 job_id 后台运行，"
                    "用 device_link 的 job_status/job_logs/job_kill 跟踪"
                ),
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


class _WorkspaceToolSet:
    """Handlers for write/edit/grep/bash; schema-validated args trusted upstream."""

    def __init__(
        self,
        runtime: NikaToolRuntime,
        mount: WorkspaceMount,
        clean_env: Mapping[str, str],
        device_link: DeviceLinkRunner | None = None,
    ) -> None:
        self._runtime = runtime
        self._mount = mount
        self._env = clean_env
        self._device_link = device_link

    def _journal_task_id(self, session_id: str) -> str:
        ident = self._runtime.get_identity(session_id)
        return ident.task_id if ident is not None else ""

    def write(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        journal = self._runtime.write_journal
        task_id = self._journal_task_id(ctx.session_id)
        journal.capture_before(task_id, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = str(args["content"]).encode("utf-8")
        target.write_bytes(raw)
        journal.record_after(task_id, target, data=raw)
        return Completed(f"Wrote {target}")

    def edit(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        journal = self._runtime.write_journal
        task_id = self._journal_task_id(ctx.session_id)
        journal.capture_before(task_id, target)
        result = _apply_edit(
            target, str(args["old_text"]), str(args["new_text"])
        )
        if not result.is_error:
            journal.record_after(task_id, target)
        return result

    async def grep(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        raw_p = str(args.get("path") or "") or (str(roots[0]) if roots else "")
        target = resolve_read_path(raw_p, roots)
        return await asyncio.to_thread(
            _run_grep_sync, target, str(args["pattern"])
        )

    async def _bash_remote(
        self, device: str, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        if self._device_link is None:
            return Completed(
                "Remote bash requires [device_link] configuration and the "
                "`dl` binary; omit 'device' to run locally.",
                is_error=True,
            )
        detach = bool(args.get("detach", False))
        fallback = (
            DEFAULT_REMOTE_DETACH_TIMEOUT
            if detach
            else DEFAULT_REMOTE_SYNC_TIMEOUT
        )
        raw_timeout = args.get("timeout_seconds")
        timeout = fallback if raw_timeout is None else float(raw_timeout)
        req = RemoteExecRequest(
            device=device,
            command=str(args["command"]),
            cwd=str(args.get("cwd") or "").strip(),
            timeout_seconds=timeout,
            detach=detach,
        )
        return await self._device_link.exec_remote(req, ctx.cancel)

    async def bash(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        device = str(args.get("device") or "").strip()
        if device and device != "local":
            return await self._bash_remote(device, args, ctx)
        if args.get("detach"):
            return Completed(
                "detach=true requires a Device Link node name in 'device'; "
                "use `nohup ... &` for untracked local background commands.",
                is_error=True,
            )
        timeout = _local_bash_timeout(args.get("timeout_seconds"))
        raw_cwd = str(args.get("cwd") or "").strip()
        cwd = await asyncio.to_thread(_resolve_bash_cwd, raw_cwd)
        if not cwd.is_dir():
            return Completed(f"cwd is not a directory: {cwd}", is_error=True)
        limit = _BashLimit(cancel=ctx.cancel, timeout=timeout)
        ledger = getattr(self._runtime, "watch_ledger", None) or getattr(
            self._runtime, "plan_ledger", None
        )
        if ledger is not None:
            import tempfile

            from .plan_mode import is_session_in_plan
            from .watch_guard import isolated_watch_env, resolve_session_watch

            _, watch_autonomy = await resolve_session_watch(
                ledger, self._runtime, ctx.session_id
            )
            readonly = watch_autonomy == "read_only" or await is_session_in_plan(
                ledger, self._runtime, ctx.session_id
            )
            if watch_autonomy in ("read_only", "pr_only"):
                with tempfile.TemporaryDirectory(
                    prefix="nika-watch-gh-"
                ) as gh_dir:
                    env = isolated_watch_env(self._env, gh_dir)
                    if readonly:
                        return await run_plan_readonly_command(
                            str(args["command"]), cwd, env, limit
                        )
                    return await _run_bash_command(
                        str(args["command"]), cwd, env, limit
                    )
            if readonly:
                return await run_plan_readonly_command(
                    str(args["command"]), cwd, self._env, limit
                )
        return await _run_bash_command(
            str(args["command"]), cwd, self._env, limit
        )


def register_workspace_tools(
    runtime: NikaToolRuntime,
    mount: WorkspaceMount,
    *,
    base_env: Mapping[str, str] | None = None,
    device_link: DeviceLinkRunner | None = None,
) -> None:
    """Register write/edit/grep/bash with sanitized subprocess environment."""
    clean_env = _sanitize_env(
        base_env if base_env is not None else {"PATH": "/usr/bin:/bin"}
    )
    toolset = _WorkspaceToolSet(runtime, mount, clean_env, device_link)
    fs_roles = ["coder", "top_talent"]
    read_roles = ["main", "coder", "doc_research", "eval", "top_talent"]
    runtime.register(WRITE_SPEC, toolset.write, roles=fs_roles)
    runtime.register(EDIT_SPEC, toolset.edit, roles=fs_roles)
    runtime.register(GREP_SPEC, toolset.grep, roles=read_roles)
    runtime.register(BASH_SPEC, toolset.bash, roles=read_roles)
