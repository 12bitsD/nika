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
import difflib
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import stat
import tempfile
import uuid
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import (
    Cancelled,
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
)

from nika.contracts import SpecialistId, is_btw_session

if TYPE_CHECKING:
    from .local_jobs import LocalJobManager

from nika.core.tool_actions import tool_error
from nika.core.tools import NikaToolRuntime
from nika.proc import (
    BoundedProcessResult,
    bash_spill_dir_path,
    is_registered_spill_file,
    run_bounded_process,
)

from .device_link import (
    DEFAULT_REMOTE_DETACH_TIMEOUT,
    DEFAULT_REMOTE_SYNC_TIMEOUT,
    MAX_REMOTE_DETACH_TIMEOUT,
    DeviceLinkRunner,
    RemoteExecRequest,
)
from .memory_gate import (
    MemoryAdmissionError,
    get_memory_gate,
    job_rss_limit_mb,
)

PROTECTED_LOWER = frozenset(
    {"agents.md", "claude.md", ".agents", "skills", "specialists", ".git"}
)
PROTECTED_ANYWHERE = frozenset({"agents.md", "claude.md", ".git", ".nika"})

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
    wiki_repos: Mapping[str, Path] = field(default_factory=dict)


@dataclass(frozen=True)
class ReadScope:
    """Unified read-only root set shared by read, grep, and wiki search."""

    roots: tuple[Path, ...]
    wiki_repos: Mapping[str, Path] = field(default_factory=dict)
    restrict_scratch_only: bool = False

    def allowed_roots(self) -> tuple[Path, ...]:
        resolved_roots = [
            r.expanduser().resolve()
            for r in (
                self.roots
                if self.restrict_scratch_only
                else (*self.roots, *self.wiki_repos.values())
            )
        ]
        deduped: list[Path] = []
        for root in resolved_roots:
            if root not in deduped:
                deduped.append(root)
        return tuple(deduped)

    def resolve(self, raw_path: str) -> tuple[Path, Path | None]:
        if self.restrict_scratch_only:
            if ":" in raw_path and not raw_path.startswith("/"):
                raise PermissionError(
                    tool_error(
                        "PATH_OUTSIDE_ROOTS",
                        "top_talent read is limited to scratch directories",
                        fields=[_roots_field(self.allowed_roots())],
                        hint="top_talent 仅可读 scratch 目录",
                    )
                )
            target = resolve_read_path(raw_path, self.roots)
            return target, _matching_root(target, self.roots)
        wiki_map = {
            str(name): path.expanduser().resolve()
            for name, path in self.wiki_repos.items()
        }
        if ":" in raw_path:
            prefix, rel = raw_path.split(":", 1)
            if prefix in wiki_map:
                root = wiki_map[prefix]
                target = resolve_read_path(rel.lstrip("/"), (root,))
                return target, root
        allowed = self.allowed_roots()
        target = resolve_read_path(raw_path, allowed)
        return target, _matching_root(target, allowed)


def _matching_root(
    target: Path, roots: Sequence[Path]
) -> Path | None:
    matches = [
        r
        for r in (root.expanduser().resolve() for root in roots)
        if target == r or r in target.parents
    ]
    return max(matches, key=lambda r: len(r.parts)) if matches else None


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


def _refine_bash_readonly(
    spec: ToolSpec, args: Mapping[str, Any]
) -> ToolSpec:
    """Downgrade provably read-only local bash commands to PARALLEL/READ_ONLY."""
    from .bash_guard import is_pure_readonly_bash

    if (
        spec.mode == ToolExecutionMode.PARALLEL
        and spec.effect == ToolEffect.READ_ONLY
    ):
        return spec
    if str(args.get("detach") or "").strip().lower() in {"1", "true"}:
        return spec
    device = str(args.get("device") or "").strip()
    if device and device != "local":
        return spec
    if not is_pure_readonly_bash(str(args.get("command") or "")):
        return spec
    return replace(
        spec,
        mode=ToolExecutionMode.PARALLEL,
        effect=ToolEffect.READ_ONLY,
    )


def _session_worktree(runtime: NikaToolRuntime, session_id: str) -> Any | None:
    lookup = getattr(runtime, "session_worktree", None)
    return lookup(session_id) if callable(lookup) else None


def _allowed_roots_for(
    runtime: NikaToolRuntime, session_id: str, mount: WorkspaceMount
) -> tuple[Path, ...]:
    """Resolve readable/writable roots for caller (top_talent -> scratch only)."""
    ident = runtime.get_identity(session_id)
    if ident is not None and ident.specialist == SpecialistId.TOP_TALENT:
        return tuple(r.expanduser().resolve() for r in mount.scratch_roots)
    wt = _session_worktree(runtime, session_id)
    prefix = (wt.path,) if wt is not None else ()
    combined = (*prefix, *mount.roots, *mount.scratch_roots)
    return tuple(r.expanduser().resolve() for r in combined)


def _resolved_roots(roots: Sequence[Path]) -> tuple[Path, ...]:
    return tuple(r.expanduser().resolve() for r in roots)


def _merged_wiki_repos(
    mount: WorkspaceMount | None, wiki_repos: Mapping[str, Path] | None
) -> dict[str, Path]:
    repos = dict(wiki_repos or {})
    if mount is not None and mount.wiki_repos:
        return {**repos, **mount.wiki_repos}
    return repos


async def _scope_roots_for(
    runtime: NikaToolRuntime,
    session_id: str,
    mount: WorkspaceMount | None,
    read_roots: Sequence[Path],
    scratch_roots: Sequence[Path],
    ledger: Any | None,
) -> tuple[Path, ...]:
    if mount is not None:
        roots = _allowed_roots_for(runtime, session_id, mount)
        if _session_worktree(runtime, session_id) is not None:
            return roots
        ws_roots: Sequence[Path] = mount.roots
    else:
        roots = _resolved_roots(read_roots)
        scratch_set = set(_resolved_roots(scratch_roots))
        ws_roots = tuple(r for r in roots if r not in scratch_set) or roots
    ws = await _session_explicit_workspace(
        runtime, session_id, ws_roots, ledger
    )
    if ws is not None and ws not in roots:
        return (ws, *roots)
    return roots


async def resolve_read_scope(
    runtime: NikaToolRuntime,
    session_id: str,
    *,
    mount: WorkspaceMount | None = None,
    read_roots: Sequence[Path] = (),
    scratch_roots: Sequence[Path] = (),
    wiki_repos: Mapping[str, Path] | None = None,
    ledger: Any | None = None,
) -> ReadScope:
    """Build the unified read scope for read / grep / wiki search."""
    ident = runtime.get_identity(session_id)
    repos = _merged_wiki_repos(mount, wiki_repos)
    if ident is not None and ident.specialist == SpecialistId.TOP_TALENT:
        scratch = mount.scratch_roots if mount is not None else scratch_roots
        return ReadScope(
            roots=_resolved_roots(scratch), restrict_scratch_only=True
        )
    roots = await _scope_roots_for(
        runtime, session_id, mount, read_roots, scratch_roots, ledger
    )
    return ReadScope(roots=roots, wiki_repos=repos)


async def _session_route(
    runtime: NikaToolRuntime,
    session_id: str,
    ledger: Any | None = None,
) -> tuple[str, str]:
    """Return (raw_workspace, device) pinned to the running task, if any."""
    if not session_id:
        return "", "local"
    ident = runtime.get_identity(session_id)
    if ident is None or not ident.task_id:
        return "", "local"
    pinned = runtime.task_route(ident.task_id)
    if pinned is not None:
        return pinned[0] or "", pinned[1] or "local"
    led = runtime.watch_ledger or runtime.plan_ledger or ledger
    if led is None:
        return "", "local"
    task = await led.get_task(ident.task_id)
    if task is None:
        return "", "local"
    if getattr(task, "device", "") and str(
        getattr(task, "status", "")
    ) not in ("queued", "TaskStatus.QUEUED"):
        return (getattr(task, "workspace", "") or ""), str(task.device)
    thread = await led.get_thread(task.thread_key)
    if thread is None:
        return "", "local"
    return (thread.workspace or ""), (thread.device or "local")


async def _session_explicit_workspace(
    runtime: NikaToolRuntime,
    session_id: str,
    roots: Sequence[Path],
    ledger: Any | None = None,
) -> Path | None:
    """Resolve a valid explicit /ws binding when no worktree owns this session.

    Invalid, missing, or out-of-roots bindings return None so callers keep
    their original safe fallback.
    """
    if not session_id or not roots:
        return None
    if _session_worktree(runtime, session_id) is not None:
        return None
    ident = runtime.get_identity(session_id)
    if ident is None or ident.specialist == SpecialistId.TOP_TALENT:
        return None
    raw_ws, _ = await _session_route(runtime, session_id, ledger)
    raw = raw_ws.strip()
    if not raw:
        return None
    from .workspace_browser import EffectiveRoot, resolve_effective_root

    eff = await asyncio.to_thread(resolve_effective_root, tuple(roots), raw)
    return eff.root_path if isinstance(eff, EffectiveRoot) else None


def _guard_main_checkout_write(
    runtime: NikaToolRuntime, session_id: str, raw_path: str
) -> Completed | None:
    """Redirect coder file-tool writes from the shared checkout to its worktree."""
    wt = _session_worktree(runtime, session_id)
    if wt is None:
        return None
    raw = Path(raw_path).expanduser()
    if not raw.is_absolute():
        return None
    try:
        resolved = raw.resolve()
        rel = resolved.relative_to(wt.main_repo)
    except ValueError:
        return None
    if wt.path == wt.main_repo or wt.path in resolved.parents:
        return None
    return Completed(
        f"主仓目录为共享只读视图，请改写到本卡片独立 worktree：{wt.path / rel}",
        is_error=True,
    )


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


def _roots_field(roots: Sequence[Path]) -> tuple[str, str]:
    return ("allowed_roots", json.dumps([str(r) for r in roots]))


def _check_protected_rel(rel_parts: Sequence[str], raw_path: str) -> None:
    """Reject writes targeting repo root or protected behavior paths."""
    lowered = [p.lower() for p in rel_parts]
    if not lowered:
        raise PermissionError(
            tool_error(
                "PATH_PROTECTED",
                f"Cannot overwrite root directory: {raw_path}",
                hint="请指定根目录内的具体文件路径",
            )
        )
    if lowered[0] in PROTECTED_LOWER or any(
        p in PROTECTED_ANYWHERE for p in lowered
    ):
        raise PermissionError(
            tool_error(
                "PATH_PROTECTED",
                f"Protected behavior path denied: {raw_path}",
                hint="该路径受保护，请改用其他文件路径",
            )
        )


def _first_existing_in_roots(raw: Path, roots: Sequence[Path]) -> Path | None:
    if raw.is_absolute():
        return None
    for root in roots:
        candidate = (root / raw).resolve()
        contained = candidate == root or root in candidate.parents
        if contained and candidate.exists():
            return candidate
    return None


HAS_NOFOLLOW_DIR_FD = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _is_bash_spill_file(resolved: Path) -> bool:
    return (
        resolved.parent == bash_spill_dir_path()
        and resolved.is_file()
        and is_registered_spill_file(resolved)
    )


def resolve_read_path(raw_path: str, allowed_roots: Sequence[Path]) -> Path:
    """Resolve a read target and enforce containment within allowed_roots."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError(
            tool_error(
                "NO_ALLOWED_ROOTS",
                "No permitted read roots or empty path",
                hint="请先配置 workspace.roots 或传入允许根目录内的路径",
            )
        )
    raw = Path(raw_path).expanduser()
    existing = _first_existing_in_roots(raw, roots)
    if existing is not None:
        return existing
    resolved = (raw if raw.is_absolute() else (roots[0] / raw)).resolve()
    if any(resolved == root or root in resolved.parents for root in roots):
        return resolved
    if raw.is_absolute() and _is_bash_spill_file(resolved):
        return resolved
    raise PermissionError(
        tool_error(
            "PATH_OUTSIDE_ROOTS",
            f"Path outside allowed roots: {raw_path}",
            fields=[_roots_field(roots)],
            hint="请在允许的根目录内指定路径，或改用相对路径",
        )
    )


def resolve_write_path(
    raw_path: str,
    allowed_roots: Sequence[Path],
    denied_roots: Sequence[Path] = (),
) -> Path:
    """Resolve a write target: deny '..', escapes, denied roots, symlinks, protected files."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError(
            tool_error(
                "NO_ALLOWED_ROOTS",
                "No permitted write roots or empty path",
                hint="请先配置 workspace.roots 或在允许根目录内指定文件",
            )
        )
    raw = Path(raw_path).expanduser()
    if ".." in raw.parts:
        raise PermissionError(
            tool_error(
                "PATH_TRAVERSAL",
                f"Parent traversal '..' denied: {raw_path}",
                fields=[_roots_field(roots)],
                hint="路径不能包含 '..'，请改用允许根目录内的直接路径",
            )
        )
    lexical = raw if raw.is_absolute() else (roots[0] / raw)
    resolved = lexical.resolve()
    matching_roots = [r for r in roots if r in resolved.parents]
    if not matching_roots:
        raise PermissionError(
            tool_error(
                "PATH_OUTSIDE_ROOTS",
                f"Write target escapes allowed root: {raw_path}",
                fields=[_roots_field(roots)],
                hint="请在允许的根目录内指定写入目标",
            )
        )
    matching_root = max(matching_roots, key=lambda r: len(r.parts))
    resolved_denied = [d.expanduser().resolve() for d in denied_roots]
    if any(resolved == d or d in resolved.parents for d in resolved_denied):
        raise PermissionError(
            tool_error(
                "PATH_DENIED",
                f"Denied write root (use dedicated tool): {raw_path}",
                fields=[_roots_field(roots)],
                hint="该根目录由专用工具管理，请改用对应工具",
            )
        )
    if lexical.is_symlink() or _has_symlink_below_root(matching_root, lexical):
        raise PermissionError(
            tool_error(
                "PATH_SYMLINK_DENIED",
                f"Symlink write denied: {raw_path}",
                hint="禁止通过符号链接写入，请改为真实路径",
            )
        )
    _check_protected_rel(resolved.relative_to(matching_root).parts, raw_path)
    return resolved


def resolve_dir_nofollow(
    root: Path, rel_parts: Sequence[str], *, create: bool = False
) -> Path:
    """Walk rel_parts below root without dir_fd, denying symlinks/junctions."""
    base = root.resolve()
    current = base
    isjunction = getattr(os.path, "isjunction", None)
    for seg in rel_parts:
        if (
            seg in ("", ".", "..")
            or any(ch in seg for ch in ("/", "\\", ":"))
            or seg != seg.rstrip(" .")
        ):
            raise PermissionError(f"Invalid path segment: {seg!r}")
        candidate = current / seg
        parent_st = os.lstat(current)
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            if not create:
                raise
            if os.lstat(current).st_ino != parent_st.st_ino:
                raise PermissionError(
                    f"Parent directory changed: {current}"
                ) from None
            candidate.mkdir(exist_ok=True)
            st = os.lstat(candidate)
        if stat.S_ISLNK(st.st_mode) or (
            isjunction is not None and isjunction(candidate)
        ):
            raise PermissionError(f"Symlink directory denied: {candidate}")
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(str(candidate))
        current = candidate
    resolved = current.resolve()
    if resolved != base and base not in resolved.parents:
        raise PermissionError(f"Directory escapes root: {current}")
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


_DIFF_MAX_BYTES = 128 * 1024
_DIFF_PREVIEW_LINES = 200
_DIFF_OFFLOAD_BYTES = 8 * 1024


def _truncated_edit_metadata(target: Path) -> dict[str, Any]:
    return {
        "path": str(target),
        "diff": "",
        "diff_truncated": True,
        "added_lines": 0,
        "removed_lines": 0,
        "stats_truncated": True,
    }


def _over_diff_byte_cap(text: str) -> bool:
    if len(text) > _DIFF_MAX_BYTES:
        return True
    if text.isascii():
        return False
    return len(text.encode("utf-8", errors="surrogatepass")) > _DIFF_MAX_BYTES


def _count_line_changes(before: list[str], after: list[str]) -> tuple[int, int]:
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=True)
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def _edit_metadata(
    target: Path, before_text: str | None, after_text: str | None
) -> dict[str, Any]:
    """Build a bounded unified diff plus exact +/- line counts for Studio."""
    if (
        before_text is None
        or after_text is None
        or _over_diff_byte_cap(before_text)
        or _over_diff_byte_cap(after_text)
    ):
        return _truncated_edit_metadata(target)
    before_lines = before_text.splitlines(keepends=True)
    after_lines = after_text.splitlines(keepends=True)
    added, removed = _count_line_changes(before_lines, after_lines)
    kept: list[str] = []
    truncated = False
    stream = difflib.unified_diff(
        before_lines,
        after_lines,
        fromfile=f"a/{target.name}",
        tofile=f"b/{target.name}",
        n=3,
    )
    for line in stream:
        if len(kept) < _DIFF_PREVIEW_LINES:
            kept.append(line)
        else:
            truncated = True
            break
    if truncated:
        kept.append("\n… [diff truncated]\n")
    return {
        "path": str(target),
        "diff": "".join(kept),
        "diff_truncated": truncated,
        "added_lines": added,
        "removed_lines": removed,
        "stats_truncated": False,
    }


def _read_before_write(target: Path) -> str | None:
    if not target.is_file():
        return ""
    try:
        if target.stat().st_size > _DIFF_MAX_BYTES:
            return None
        return target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


async def _edit_metadata_async(
    target: Path, before: str | None, after: str | None
) -> dict[str, Any]:
    size = (len(before or "")) + (len(after or ""))
    if size > _DIFF_OFFLOAD_BYTES:
        return await asyncio.to_thread(_edit_metadata, target, before, after)
    return _edit_metadata(target, before, after)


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
    updated = content.replace(old_text, new_text, 1)
    write_text_atomic(target, updated)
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


_GREP_LINE_MAX_CHARS = 4000
_GREP_SAFE_OUTPUT_BYTES = 40_000


@dataclass(frozen=True)
class _GrepEntry:
    file_path: Path
    line_no: int
    text: str
    is_match: bool

    def format(self) -> str:
        sep = ": " if self.is_match else "- "
        text = self.text.strip()
        if len(text) > _GREP_LINE_MAX_CHARS:
            total = len(text)
            text = (
                f"{text[:_GREP_LINE_MAX_CHARS]}"
                f" … [line truncated at {_GREP_LINE_MAX_CHARS}/{total} chars;"
                f" use read(path={self.file_path},"
                f" start_line={self.line_no}, end_line={self.line_no})]"
            )
        return f"{self.file_path}:L{self.line_no}{sep}{text}"


def _open_text_lines(file_path: Path) -> Iterator[tuple[int, str]]:
    raw = file_path.open("rb")
    try:
        first = raw.read(4096)
        if b"\x00" in first:
            return
        raw.seek(0)
        for idx, raw_line in enumerate(raw, start=1):
            yield idx, raw_line.decode("utf-8", errors="ignore").rstrip("\r\n")
    finally:
        raw.close()


def _grep_file_plain(
    file_path: Path, rx: re.Pattern[str], max_hits: int
) -> list[_GrepEntry]:
    hits: list[_GrepEntry] = []
    for idx, line in _open_text_lines(file_path):
        if rx.search(line):
            hits.append(_GrepEntry(file_path, idx, line, True))
            if len(hits) >= max_hits:
                break
    return hits


@dataclass
class _GrepContextBuffer:
    context: int
    hits: list[_GrepEntry]
    before: deque[_GrepEntry]
    matched: int = 0
    after: int = 0
    last_emitted: int = -1

    def emit_hit(self, file_path: Path, idx: int, line: str) -> None:
        for entry in self.before:
            if entry.line_no > self.last_emitted:
                self.hits.append(entry)
                self.last_emitted = entry.line_no
        self.hits.append(_GrepEntry(file_path, idx, line, True))
        self.last_emitted = idx
        self.matched += 1
        self.after = self.context

    def emit_non_hit(self, file_path: Path, idx: int, line: str) -> None:
        entry = _GrepEntry(file_path, idx, line, False)
        if self.after > 0:
            self.hits.append(entry)
            self.last_emitted = idx
            self.after -= 1
        else:
            self.before.append(entry)


def _grep_file_with_context(
    file_path: Path, rx: re.Pattern[str], max_hits: int, context: int
) -> list[_GrepEntry]:
    buf = _GrepContextBuffer(context, [], deque(maxlen=context))
    for idx, line in _open_text_lines(file_path):
        if rx.search(line):
            buf.emit_hit(file_path, idx, line)
        else:
            buf.emit_non_hit(file_path, idx, line)
        if buf.matched >= max_hits and buf.after == 0:
            break
    return buf.hits


def _grep_single_file(
    file_path: Path,
    rx: re.Pattern[str],
    max_hits: int = 60,
    *,
    context: int = 0,
) -> list[_GrepEntry]:
    if max_hits <= 0:
        return []
    if context > 0:
        return _grep_file_with_context(file_path, rx, max_hits, context)
    return _grep_file_plain(file_path, rx, max_hits)


def _is_pruned_dir(name: str, extra: frozenset[str]) -> bool:
    return (
        name in _PRUNED_WALK_DIRS or name in extra or name.endswith(".egg-info")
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


def _collect_grep_files(target: Path) -> Iterable[Path]:
    """Lazily yield regular files under target, pruning build/output dirs."""
    if target.is_file():
        return () if target.is_symlink() else (target,)
    if not target.is_dir():
        return ()
    return _iter_safe_files(target, extra_prune=_PRUNED_GREP_DIRS)


def _skipped_large_suffix(skipped: Sequence[str]) -> str:
    if not skipped:
        return ""
    shown = ", ".join(skipped[:10])
    more = f" (+{len(skipped) - 10} more)" if len(skipped) > 10 else ""
    return f"\nskipped_large_files (>2MiB): {shown}{more}"


@dataclass
class _GrepScanResult:
    entries: list[_GrepEntry]
    match_count: int
    skipped_large: list[str]
    stopped_early: bool = False


def _matches_glob(file_path: Path, base: Path, pattern: str) -> bool:
    if not pattern:
        return True
    if fnmatch.fnmatch(file_path.name, pattern):
        return True
    rel = file_path.relative_to(base).as_posix()
    return fnmatch.fnmatch(rel, pattern)


def _scan_grep(
    target: Path,
    rx: re.Pattern[str],
    *,
    scan_cap: int,
    context: int,
    glob: str,
) -> _GrepScanResult:
    scan = _GrepScanResult([], 0, [])
    base = target.resolve() if target.is_dir() else target.parent.resolve()
    for f in _collect_grep_files(target):
        if not _matches_glob(f.resolve(), base, glob):
            continue
        try:
            if f.stat().st_size > _MAX_GREP_FILE_BYTES:
                scan.skipped_large.append(str(f))
                continue
            remaining = scan_cap - scan.match_count
            chunk = (
                _grep_single_file(f, rx, remaining)
                if context <= 0
                else _grep_single_file(f, rx, remaining, context=context)
            )
        except OSError:
            continue
        scan.entries.extend(chunk)
        scan.match_count += sum(1 for entry in chunk if entry.is_match)
        if scan.match_count >= scan_cap:
            scan.stopped_early = True
            break
    return scan


@dataclass
class _GrepPageBuffer:
    page: list[str]
    offset: int
    page_limit: int
    seen: int = 0
    taken: int = 0
    used_bytes: int = 0
    started: bool = False
    pending: list[_GrepEntry] = field(default_factory=list)
    last_entry: _GrepEntry | None = None

    def offer(self, entry: _GrepEntry) -> bool:
        """Consume one entry; return False once the page is full."""
        if entry.is_match:
            return self._offer_hit(entry)
        if not self.started:
            if self.pending and entry.line_no != self.pending[-1].line_no + 1:
                self.pending.clear()
            self.pending.append(entry)
            return True
        if self.taken >= self.page_limit and self._needs_separator(entry):
            return False
        return self._append_entry(entry)

    def _offer_hit(self, entry: _GrepEntry) -> bool:
        if not self.started:
            if self.seen < self.offset:
                self.seen += 1
                self.pending.clear()
                return True
            self.started = True
            for ctx in self.pending:
                self._append_entry(ctx)
            self.pending.clear()
        elif self.taken >= self.page_limit:
            return False
        if not self._append_entry(entry):
            return False
        self.seen += 1
        self.taken += 1
        return True

    def _needs_separator(self, entry: _GrepEntry) -> bool:
        prev = self.last_entry
        if prev is None:
            return False
        return (
            prev.file_path != entry.file_path
            or prev.line_no + 1 != entry.line_no
        )

    def _append_entry(self, entry: _GrepEntry) -> bool:
        text = entry.format()
        needs_sep = bool(self.page) and self._needs_separator(entry)
        cost = len(text.encode("utf-8")) + 1 + (4 if needs_sep else 0)
        if self.page and self.used_bytes + cost > _GREP_SAFE_OUTPUT_BYTES:
            return False
        if needs_sep:
            self.page.append("---")
        self.page.append(text)
        self.used_bytes += cost
        self.last_entry = entry
        return True


def _slice_grep_page(
    entries: Sequence[_GrepEntry], *, offset: int, page_limit: int
) -> tuple[list[str], int, int]:
    buf = _GrepPageBuffer([], offset, page_limit)
    for entry in entries:
        if not buf.offer(entry):
            break
    return buf.page, buf.seen, buf.taken


def _run_grep_sync(
    target: Path,
    pattern: str,
    *,
    offset: int = 0,
    limit: int = 100,
    ignore_case: bool = False,
    context: int = 0,
    glob: str = "",
) -> Completed:
    """Search regex pattern across regular files; invalid regex propagates."""
    if not target.exists():
        return Completed(f"Path not found: {target}", is_error=True)
    rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    page_limit = limit if limit > 0 else 1000
    scan = _scan_grep(
        target, rx, scan_cap=offset + page_limit + 1, context=context, glob=glob
    )
    skipped_note = _skipped_large_suffix(scan.skipped_large)
    if scan.match_count == 0 and offset == 0:
        return Completed(f"No matches for pattern: {pattern}{skipped_note}")
    if offset >= scan.match_count:
        return Completed(
            f"Offset {offset} out of range (total matches: {scan.match_count})"
            f"{skipped_note}",
            is_error=True,
        )
    page_lines, seen, taken = _slice_grep_page(
        scan.entries, offset=offset, page_limit=page_limit
    )
    shown_end = offset + taken
    total_str = (
        f"{scan.match_count}+" if scan.stopped_early else str(scan.match_count)
    )
    header = f"showing {offset + 1}-{shown_end} of {total_str} matches"
    if scan.stopped_early or seen < scan.match_count:
        header += f" (next_offset={shown_end})"
    return Completed(f"{header}\n" + "\n".join(page_lines) + skipped_note)


def _bash_truncation_notice(
    label: str,
    text: str,
    omitted: int,
    spill: str | None,
    *,
    captured_bytes: int = 0,
) -> str | None:
    if omitted <= 0 and not spill:
        return None
    cap = (
        captured_bytes
        if captured_bytes > 0
        else len(text.encode("utf-8"))
    )
    detail = (
        f"full log ({cap + omitted} bytes): {spill}"
        if spill
        else f"{omitted} additional bytes omitted"
    )
    return f"[{label} truncated at {cap} bytes; {detail}]"


def _memory_kill_outcome(
    result: BoundedProcessResult, limit_mb: float | None
) -> Completed:
    if result.memory_kill_reason == "pressure":
        detail = "system memory pressure"
    else:
        limit_text = (
            f"{limit_mb:g} MB" if limit_mb is not None else "configured limit"
        )
        detail = (
            f"process tree RSS exceeded limit {limit_text} "
            f"(observed {result.observed_rss_mb:.1f} MB)"
        )
    return Completed(f"Command killed: {detail}", is_error=True)


def _decode_bash_result(result: BoundedProcessResult) -> Completed:
    notices = [
        note
        for note in (
            _bash_truncation_notice(
                "stdout",
                result.stdout,
                result.stdout_truncated_bytes,
                result.stdout_spill_path,
                captured_bytes=result.stdout_captured_bytes,
            ),
            _bash_truncation_notice(
                "stderr",
                result.stderr,
                result.stderr_truncated_bytes,
                result.stderr_spill_path,
                captured_bytes=result.stderr_captured_bytes,
            ),
        )
        if note is not None
    ]
    out = result.stdout.strip()
    err = result.stderr.strip()
    body = f"{out}\n--- stderr ---\n{err}" if out and err else out or err
    if notices:
        note_text = "\n".join(notices)
        body = f"{note_text}\n{body}\n{note_text}" if body else note_text
    return Completed(
        body or f"(exit {result.returncode})",
        is_error=(result.returncode != 0),
    )


_LOCAL_DEFAULT_TIMEOUT = 30.0
_LOCAL_MAX_TIMEOUT = 300.0
_BASH_MAX_CAPTURE_BYTES = 1_048_576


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


def _bash_executable() -> str:
    if os.name != "nt":
        return "/bin/bash"
    override = os.environ.get("NIKA_BASH_PATH", "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return str(override_path)
        raise FileNotFoundError(
            f"NIKA_BASH_PATH does not point to a file: {override_path}"
        )
    candidates = [shutil.which("bash")]
    git = shutil.which("git")
    if git:
        candidates.extend(
            str(root / shell_path)
            for root in Path(git).resolve().parents
            for shell_path in (
                Path("bin/bash.exe"),
                Path("usr/bin/bash.exe"),
            )
        )
    program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    candidates.append(str(Path(program_files) / "Git" / "bin" / "bash.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise FileNotFoundError(
        "Git Bash was not found; install Git for Windows or set NIKA_BASH_PATH"
    )


# Git's built-in empty tree disables working-tree .gitattributes without
# failing (unlike GIT_ATTR_SOURCE=/dev/null, which Git 2.47 rejects with
# `fatal: bad --attr-source` on status/diff). Also blocks filter.clean RCE.
_GIT_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

_GIT_PLAN_OVERRIDES = (
    "--no-optional-locks",
    "-c",
    "core.checkStat=minimal",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "diff.external=",
    "-c",
    "core.sshCommand=",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "log.showSignature=false",
    "-c",
    "color.ui=false",
)
_GIT_TEXTCONV_SUBCOMMANDS = frozenset({"diff", "log", "show"})


def _minimal_plan_env(clean_env: Mapping[str, str]) -> dict[str, str]:
    """Minimal non-inheriting environment that blocks repo/env config RCE."""
    raw_path = str(clean_env.get("PATH") or "/usr/local/bin:/usr/bin:/bin")
    safe_parts = [
        p
        for p in raw_path.split(os.pathsep)
        if Path(p).is_absolute() and ".." not in Path(p).parts
    ]
    return {
        "PATH": os.pathsep.join(safe_parts) or "/usr/bin:/bin",
        "HOME": str(clean_env.get("HOME") or Path.home()),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "RG_NO_CONFIG": "1",
        "RIPGREP_CONFIG_PATH": "",
        "GREP_OPTIONS": "",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ATTR_SOURCE": _GIT_EMPTY_TREE,
        "GIT_SSH_COMMAND": "",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
    }


def _has_symlink_component(anchor: Path, target: Path) -> bool:
    if target.is_symlink():
        return True
    return any(p.is_symlink() for p in target.parents if p != anchor.parent)


def _resolve_gitdir_file(cur: Path, dot_git: Path) -> Path | None:
    try:
        text = dot_git.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return None
    first = text.splitlines()[0].strip() if text.splitlines() else ""
    if not first.startswith("gitdir:"):
        return None
    raw = Path(first[len("gitdir:") :].strip())
    resolved = (cur / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if _has_symlink_component(cur, resolved):
        return None
    return resolved


def _within_git_roots(path: Path, roots: Sequence[Path]) -> bool:
    return not roots or any(path == r or r in path.parents for r in roots)


def _looks_like_bare_gitdir(cur: Path) -> bool:
    return (
        (cur / "HEAD").is_file()
        and (cur / "objects").is_dir()
        and (cur / "refs").exists()
    )


def _discover_git_dirs(
    cwd: Path, roots: Sequence[Path]
) -> tuple[Path | None, Path | None, str | None]:
    """Locate (worktree_root, git_dir) without escaping allowed roots."""
    crossed = False
    for cur in (cwd, *cwd.parents):
        inside = _within_git_roots(cur, roots)
        if crossed and os.path.lexists(cur / ".git"):
            return (
                None,
                None,
                "Read-only git denied: parent repo outside allowed roots",
            )
        dot_git = cur / ".git"
        if dot_git.is_symlink():
            return None, None, "Read-only git denied: symlinked .git"
        if dot_git.is_dir():
            if not inside:
                return (
                    None,
                    None,
                    "Read-only git denied: parent repo outside allowed roots",
                )
            return cur.resolve(), dot_git.resolve(), None
        if dot_git.is_file():
            if not inside:
                return (
                    None,
                    None,
                    "Read-only git denied: parent repo outside allowed roots",
                )
            git_dir = _resolve_gitdir_file(cur, dot_git)
            if git_dir is None:
                return None, None, "Read-only git denied: unsafe .git file"
            if not _within_git_roots(git_dir, roots):
                return (
                    None,
                    None,
                    "Read-only git denied: gitdir outside allowed roots",
                )
            return cur.resolve(), git_dir, None
        if inside and _looks_like_bare_gitdir(cur):
            return None, cur.resolve(), None
        if not inside:
            crossed = True
    return None, None, None


def _git_attributes_error(
    cwd: Path,
    git_dir: Path | None,
    allowed_roots: Sequence[Path] = (),
) -> str | None:
    """Fail-closed if gitdir escapes roots or info/attributes exists."""
    if git_dir is None:
        return None
    if _has_symlink_component(cwd, git_dir):
        return "Read-only git denied: symlinked gitdir"
    common_dir = git_dir
    commondir = git_dir / "commondir"
    if commondir.is_symlink():
        return "Read-only git denied: symlinked commondir"
    if commondir.is_file():
        try:
            raw = Path(commondir.read_text(encoding="utf-8").strip())
        except OSError:
            return "Read-only git denied: unreadable commondir"
        common_dir = (
            (git_dir / raw).resolve()
            if not raw.is_absolute()
            else raw.resolve()
        )
        if _has_symlink_component(git_dir, common_dir):
            return "Read-only git denied: symlinked common dir"
        if not _within_git_roots(common_dir, allowed_roots):
            return "Read-only git denied: commondir outside allowed roots"
    for base in (git_dir, common_dir):
        info = base / "info"
        attrs = info / "attributes"
        if info.is_symlink() or attrs.is_symlink() or os.path.lexists(attrs):
            return "Read-only git denied: .git/info/attributes present"
    return None


_GIT_TOP_PATHSPEC_RE = re.compile(r":\([^)]*\btop\b[^)]*\)")
_GIT_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]")


def _bare_config_has_worktree(git_dir: Path) -> bool:
    for cfg_name in ("config", "config.worktree"):
        try:
            lines = (
                (git_dir / cfg_name)
                .read_text(encoding="utf-8", errors="replace")
                .splitlines()
            )
        except OSError:
            continue
        in_core = False
        for line in lines:
            sec = _GIT_SECTION_RE.match(line)
            if sec:
                in_core = sec.group(1).strip().lower() == "core"
                continue
            if in_core and re.match(r"^\s*worktree\s*=", line, re.IGNORECASE):
                return True
    return False


def _git_subdir_pathspec_escape(sub_args: Sequence[str]) -> bool:
    for arg in sub_args:
        if arg.startswith(":/") or _GIT_TOP_PATHSPEC_RE.match(arg):
            return True
        if not arg.startswith("-") and ":" in arg and not arg.startswith(":"):
            _, _, rel = arg.partition(":")
            if ".." in rel.split("/"):
                return True
    return False


def _git_readonly_argv(
    argv: list[str],
    cwd: Path,
    allowed_roots: Sequence[Path] = (),
) -> list[str]:
    from .plan_mode import _split_git_subcommand

    roots = tuple(r.expanduser().resolve() for r in allowed_roots)
    resolved_cwd = cwd.expanduser().resolve()
    worktree, git_dir, err = _discover_git_dirs(resolved_cwd, roots)
    if err is None:
        err = _git_attributes_error(resolved_cwd, git_dir, roots)
    if err is not None:
        raise PermissionError(err)
    sub, sub_args = _split_git_subcommand(argv[1:])
    if (
        worktree is not None
        and resolved_cwd != worktree
        and _git_subdir_pathspec_escape(sub_args)
    ):
        raise PermissionError(
            "Read-only git denied: top-level pathspec from subdirectory"
        )
    extra = (
        ("--no-textconv", "--no-ext-diff")
        if sub in _GIT_TEXTCONV_SUBCOMMANDS
        else ()
    )
    # `-c core.worktree=...` is overridden by .git/config; --work-tree wins.
    # Bare repos must stay bare: --work-tree=/dev/null flips is_bare to false,
    # while a poisoned core.worktree in config overrides -c core.bare=true.
    pin: tuple[str, ...]
    if worktree is not None:
        pin = ("-c", "core.bare=false", f"--work-tree={worktree}")
    else:
        if git_dir is not None and _bare_config_has_worktree(git_dir):
            raise PermissionError(
                "Read-only git denied: bare repo configures core.worktree"
            )
        pin = ("-c", "core.bare=true")
    return [argv[0], *_GIT_PLAN_OVERRIDES, *pin, sub, *extra, *sub_args]


_GIT_INDEX_SUBCOMMANDS = frozenset({"status", "diff", "ls-files", "grep"})


@contextmanager
def _readonly_git_index_env(
    sub: str,
    cwd: Path,
    env: dict[str, str],
    sub_args: Sequence[str] = (),
) -> Iterator[None]:
    """Isolate git index reads into a TemporaryDirectory copy.

    Even with GIT_OPTIONAL_LOCKS=0 and core.splitIndex=false, `git status`
    calls utime() on .git/sharedindex.* resolved via GIT_DIR. For index-
    reading commands, copy index (+ sharedindex.*) and, when splitIndex is
    active, expose an overlay GIT_DIR so .git stays byte/mtime untouched.
    """
    reads_stage = sub in ("show", "cat-file", "rev-parse") and any(
        a.startswith(":") for a in sub_args
    )
    if sub not in _GIT_INDEX_SUBCOMMANDS and not reads_stage:
        yield
        return
    try:
        _, git_dir, err = _discover_git_dirs(cwd.expanduser().resolve(), ())
    except OSError:
        git_dir, err = None, "oserror"
    if git_dir is None or err:
        yield
        return
    index = git_dir / "index"
    if index.is_symlink():
        raise PermissionError("Read-only git denied: symlinked .git/index")
    with tempfile.TemporaryDirectory(prefix="nika-git-ro-") as tmp:
        tmp_dir = Path(tmp)
        if not index.is_file():
            env["GIT_INDEX_FILE"] = str(tmp_dir / "index.empty")
            yield
            return
        shared_files = [
            p
            for p in git_dir.glob("sharedindex.*")
            if p.is_file() and not p.is_symlink()
        ]
        if not shared_files:
            shutil.copyfile(index, tmp_dir / "index", follow_symlinks=False)
            env["GIT_INDEX_FILE"] = str(tmp_dir / "index")
            yield
            return
        overlay = tmp_dir / "gitdir"
        overlay.mkdir()
        try:
            for item in git_dir.iterdir():
                dst = overlay / item.name
                if item.is_symlink():
                    continue
                if item.is_dir():
                    dst.symlink_to(item, target_is_directory=True)
                elif item.name == "commondir":
                    raw = Path(item.read_text(encoding="utf-8").strip())
                    common = (
                        (git_dir / raw).resolve()
                        if not raw.is_absolute()
                        else raw.resolve()
                    )
                    dst.write_text(str(common) + "\n", encoding="utf-8")
                elif item.is_file():
                    shutil.copyfile(item, dst, follow_symlinks=False)
        except OSError:
            # Platforms without symlink privileges (e.g. unprivileged
            # Windows) still get an isolated GIT_INDEX_FILE copy.
            shutil.copyfile(index, tmp_dir / "index", follow_symlinks=False)
            for shared in shared_files:
                shutil.copyfile(
                    shared, tmp_dir / shared.name, follow_symlinks=False
                )
            env["GIT_INDEX_FILE"] = str(tmp_dir / "index")
            yield
            return
        env["GIT_DIR"] = str(overlay)
        env["GIT_INDEX_FILE"] = str(overlay / "index")
        yield


async def run_plan_readonly_command(
    command: str,
    cwd: Path,
    clean_env: Mapping[str, str],
    limit: _BashLimit,
    *,
    allowed_roots: Sequence[Path] = (),
    scratch_roots: Sequence[Path] = (),
) -> ToolOutcome:
    """Execute a Plan-Mode read-only command WITHOUT invoking any shell."""
    from .plan_mode import classify_plan_bash, validate_readonly_operands

    allowed, reason = classify_plan_bash(command)
    if not allowed:
        return Completed(reason, is_error=True)
    argv = shlex.split(command, posix=True)
    if allowed_roots and not validate_readonly_operands(
        argv, cwd, allowed_roots, scratch_roots
    ):
        return Completed(
            "Read-only bash path escapes allowed workspace roots",
            is_error=True,
        )
    env = _minimal_plan_env(clean_env)
    is_git = bool(argv and argv[0].rsplit("/", 1)[-1] == "git")
    git_sub = ""
    git_args: list[str] = []
    if is_git:
        from .plan_mode import _split_git_subcommand

        git_sub, git_args = _split_git_subcommand(argv[1:])
        try:
            argv = _git_readonly_argv(argv, cwd, allowed_roots)
        except PermissionError as exc:
            return Completed(str(exc), is_error=True)
    try:
        with (
            nullcontext()
            if not is_git
            else _readonly_git_index_env(git_sub, cwd, env, git_args)
        ):
            rss_limit = job_rss_limit_mb()
            result = await run_bounded_process(
                argv,
                cwd=cwd,
                env=env,
                max_seconds=min(limit.timeout, 30.0),
                cancel=limit.cancel,
                max_output_bytes=_BASH_MAX_CAPTURE_BYTES,
                spill_output=True,
                rss_limit_mb=rss_limit,
            )
    except PermissionError as exc:
        return Completed(str(exc), is_error=True)
    if result.cancelled:
        return Cancelled(
            settled=True, partial_content="Command cancelled; pgid killed"
        )
    if result.memory_exceeded:
        return _memory_kill_outcome(result, job_rss_limit_mb())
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
    *,
    local_jobs: LocalJobManager | None = None,
    thread_key: str = "",
) -> ToolOutcome:
    """Execute bash in a new session; kill its process tree on early exit."""
    job_id = f"fg-{uuid.uuid4().hex[:12]}" if local_jobs is not None else ""

    async def _on_start(proc: asyncio.subprocess.Process) -> None:
        if local_jobs is not None:
            await local_jobs.register_foreground(
                job_id,
                proc,
                command=command,
                cwd=str(cwd),
                thread_key=thread_key,
            )

    async def _on_finish(result: BoundedProcessResult | None) -> None:
        if local_jobs is None:
            return
        status = "killed"
        if result is not None:
            if result.timed_out:
                status = "timeout"
            elif not result.cancelled:
                status = "exited"
        await local_jobs.finish_foreground(
            job_id,
            status=status,
            exit_code=result.returncode if result is not None else None,
        )

    async def _on_pgids(pgids: Mapping[int, str]) -> None:
        if local_jobs is not None:
            await local_jobs.record_foreground_pgids(job_id, pgids)

    gate = get_memory_gate()
    lease_key = job_id or f"fg-{uuid.uuid4().hex[:12]}"
    try:
        lease = await gate.acquire(lease_key)
    except MemoryAdmissionError as exc:
        return Completed(str(exc), is_error=True)
    rss_limit = job_rss_limit_mb()
    try:
        result = await run_bounded_process(
            [_bash_executable(), "-c", command],
            cwd=cwd,
            env=clean_env,
            max_seconds=limit.timeout,
            cancel=limit.cancel,
            max_output_bytes=_BASH_MAX_CAPTURE_BYTES,
            spill_output=True,
            rss_limit_mb=rss_limit,
            memory_lease=lease,
            on_start=_on_start if local_jobs is not None else None,
            on_finish=_on_finish if local_jobs is not None else None,
            on_pgids=_on_pgids if local_jobs is not None else None,
        )
    finally:
        lease.release()
    if result.cancelled:
        return Cancelled(
            settled=True, partial_content="Command cancelled; pgid killed"
        )
    if result.memory_exceeded:
        return _memory_kill_outcome(result, rss_limit)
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

GREP_SPEC = ToolSpec(
    name="grep",
    description="在工作区文件中使用正则表达式搜索内容（支持 offset/limit 分页）",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1},
            "path": {
                "type": "string",
                "description": "搜索起点文件或目录，默认工作区根目录",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "跳过的匹配条数（用于翻页）",
            },
            "limit": {
                "type": "integer",
                "minimum": 0,
                "default": 100,
                "description": "单次返回的最大匹配条数，0 表示在安全字节上限内尽量返回",
            },
            "ignore_case": {
                "type": "boolean",
                "default": False,
                "description": "忽略大小写",
            },
            "context": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "每个匹配前后各带出的上下文行数",
            },
            "glob": {
                "type": "string",
                "description": "按文件名 glob 过滤（如 *.py）",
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
    description=(
        "在本机或 Device Link 设备执行 shell 命令"
        "（默认跟随会话绑定设备，超时杀进程）"
    ),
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
                "description": (
                    "Device Link 设备名；缺省跟随会话默认设备（未绑定为本机），"
                    "显式传 'local' 强制本机执行；非本机时 "
                    "read/write/edit/grep 与工作区面板仍操作本机，"
                    "只读/Plan 模式禁止远端执行"
                ),
            },
            "detach": {
                "type": "boolean",
                "description": (
                    "true 立即返回 job_id 后台运行，本机用 job_ctl 跟踪；"
                    "配合 device 时用 device_link 的 job_status/job_logs/job_kill 跟踪"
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
        local_jobs: LocalJobManager | None = None,
        ledger: Any | None = None,
    ) -> None:
        self._runtime = runtime
        self._mount = mount
        self._env = clean_env
        self._device_link = device_link
        self._local_jobs = local_jobs
        self._ledger = ledger

    def _journal_task_id(self, session_id: str) -> str:
        ident = self._runtime.get_identity(session_id)
        return ident.task_id if ident is not None else ""

    async def _tool_roots(self, session_id: str) -> tuple[Path, ...]:
        roots = _allowed_roots_for(self._runtime, session_id, self._mount)
        if _session_worktree(self._runtime, session_id) is not None:
            return roots
        ws = await _session_explicit_workspace(
            self._runtime, session_id, self._mount.roots, self._ledger
        )
        if ws is None or ws in roots:
            return roots
        return (ws, *roots)

    async def write(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        blocked = _guard_main_checkout_write(
            self._runtime, ctx.session_id, str(args["path"])
        )
        if blocked is not None:
            return blocked
        roots = await self._tool_roots(ctx.session_id)
        try:
            target = resolve_write_path(
                str(args["path"]), roots, self._mount.denied_write_roots
            )
        except PermissionError as exc:
            return Completed(str(exc), is_error=True)
        journal = self._runtime.write_journal
        task_id = self._journal_task_id(ctx.session_id)
        journal.capture_before(task_id, target)
        before = _read_before_write(target)
        after = str(args["content"])
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = after.encode("utf-8")
        target.write_bytes(raw)
        journal.record_after(task_id, target, data=raw)
        meta = await _edit_metadata_async(target, before, after)
        return Completed(f"Wrote {target}", structured={"edit": meta})

    async def edit(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        blocked = _guard_main_checkout_write(
            self._runtime, ctx.session_id, str(args["path"])
        )
        if blocked is not None:
            return blocked
        roots = await self._tool_roots(ctx.session_id)
        try:
            target = resolve_write_path(
                str(args["path"]), roots, self._mount.denied_write_roots
            )
        except PermissionError as exc:
            return Completed(str(exc), is_error=True)
        journal = self._runtime.write_journal
        task_id = self._journal_task_id(ctx.session_id)
        journal.capture_before(task_id, target)
        if not target.is_file():
            return Completed(f"File not found: {target}", is_error=True)
        before = target.read_text(encoding="utf-8")
        result = _apply_edit(
            target, str(args["old_text"]), str(args["new_text"])
        )
        if not result.is_error:
            journal.record_after(task_id, target)
            after = target.read_text(encoding="utf-8")
            meta = await _edit_metadata_async(target, before, after)
            return Completed(result.content, structured={"edit": meta})
        return result

    async def grep(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        offset = int(args.get("offset", 0))
        limit = int(args.get("limit", 100))
        context = int(args.get("context", 0))
        if offset < 0 or limit < 0 or context < 0:
            return Completed(
                "offset, limit, and context must be >= 0", is_error=True
            )
        scope = await resolve_read_scope(
            self._runtime,
            ctx.session_id,
            mount=self._mount,
            ledger=self._ledger,
        )
        roots = scope.allowed_roots()
        raw_p = str(args.get("path") or "") or (str(roots[0]) if roots else "")
        try:
            target, _ = scope.resolve(raw_p)
        except PermissionError as exc:
            return Completed(str(exc), is_error=True)
        return await asyncio.to_thread(
            _run_grep_sync,
            target,
            str(args["pattern"]),
            offset=offset,
            limit=limit,
            ignore_case=bool(args.get("ignore_case", False)),
            context=context,
            glob=str(args.get("glob") or ""),
        )

    async def _resolve_bash_device(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> tuple[str, Completed | None]:
        from nika.contracts import normalize_requested_device

        ident = self._runtime.get_identity(ctx.session_id)
        is_top_talent = ident is not None and (
            str(ident.specialist) == SpecialistId.TOP_TALENT
        )
        raw = args.get("device")
        has_explicit = raw is not None and (
            not isinstance(raw, str) or bool(raw.strip())
        )
        if has_explicit:
            try:
                device = normalize_requested_device(raw) or "local"
            except ValueError as exc:
                return "local", Completed(str(exc), is_error=True)
            if device != "local" and is_top_talent:
                return "local", Completed(
                    "top_talent is restricted to local scratch_roots; "
                    f"remote bash on '{device}' is not permitted.",
                    is_error=True,
                )
            return device, None
        if is_top_talent or ident is None:
            return "local", None
        _, bound_device = await _session_route(
            self._runtime, ctx.session_id, self._ledger
        )
        if bound_device == "local":
            return "local", None
        runner = self._device_link or getattr(
            self._runtime, "device_link", None
        )
        if runner is None:
            return "local", Completed(
                f"[device={bound_device} · remote shell; file tools remain local]\n"
                f"Thread is bound to remote device '{bound_device}', but "
                "[device_link] is not configured; refusing local fallback. "
                "Pass device='local' explicitly to run on this machine.",
                is_error=True,
            )
        return bound_device, None

    async def _bash_remote(
        self, device: str, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        tag = f"[device={device} · remote shell; file tools remain local]"
        if self._device_link is None:
            return Completed(
                f"{tag}\nRemote bash on device '{device}' requires "
                "[device_link] configuration and the `dl` binary; "
                "refusing local fallback.",
                is_error=True,
            )
        detach = bool(args.get("detach", False))
        fallback = (
            DEFAULT_REMOTE_DETACH_TIMEOUT
            if detach
            else DEFAULT_REMOTE_SYNC_TIMEOUT
        )
        raw_timeout = args.get("timeout_seconds")
        try:
            timeout = fallback if raw_timeout is None else float(raw_timeout)
        except (TypeError, ValueError):
            return Completed(
                f"{tag}\nInvalid timeout_seconds: {raw_timeout!r}",
                is_error=True,
            )
        req = RemoteExecRequest(
            device=device,
            command=str(args["command"]),
            cwd=str(args.get("cwd") or "").strip(),
            timeout_seconds=timeout,
            detach=detach,
        )
        try:
            outcome = await self._device_link.exec_remote(req, ctx.cancel)
        except ValueError as exc:
            return Completed(f"{tag}\n{exc}", is_error=True)
        if isinstance(outcome, Completed):
            return Completed(
                f"{tag}\n{outcome.content}",
                is_error=outcome.is_error,
                structured=outcome.structured,
            )
        if isinstance(outcome, UncertainSettled):
            return UncertainSettled(f"{tag}\n{outcome.content}")
        if isinstance(outcome, Cancelled):
            return Cancelled(
                settled=outcome.settled,
                partial_content=f"{tag}\n{outcome.partial_content}",
            )
        return outcome

    async def _readonly_bash(
        self, args: Mapping[str, Any], ctx: ToolContext, raw_cwd: str
    ) -> ToolOutcome:
        from .plan_mode import (
            check_readonly_bash,
            resolve_session_readonly_bash_target,
        )

        device, device_err = await self._resolve_bash_device(args, ctx)
        if device_err is not None:
            return device_err
        if device != "local":
            return Completed(
                f"Remote bash on device '{device}' is disabled in "
                "read-only (Plan / Watch read_only) mode; pass "
                "device='local' for sandboxed local read-only commands.",
                is_error=True,
            )
        if args.get("detach"):
            return Completed(
                "detach=true requires a Device Link node name in 'device'; "
                "use `nohup ... &` for untracked local background commands.",
                is_error=True,
            )
        try:
            cwd, roots = await resolve_session_readonly_bash_target(
                self._runtime, ctx.session_id, raw_cwd, ledger=self._ledger
            )
        except (OSError, RuntimeError, PermissionError) as exc:
            return Completed(str(exc), is_error=True)
        if not cwd.is_dir():
            return Completed(f"cwd is not a directory: {cwd}", is_error=True)
        ok, reason = await check_readonly_bash(
            self._runtime, args, ctx.session_id
        )
        if not ok:
            return Completed(reason, is_error=True)
        timeout = _local_bash_timeout(args.get("timeout_seconds"))
        limit = _BashLimit(cancel=ctx.cancel, timeout=timeout)
        scratch = tuple(
            r.expanduser().resolve() for r in self._mount.scratch_roots
        )
        env = self._env
        ledger = self._runtime.watch_ledger or self._runtime.plan_ledger
        watch_autonomy = ""
        if ledger is not None:
            from .watch_guard import resolve_session_watch

            _, watch_autonomy = await resolve_session_watch(
                ledger, self._runtime, ctx.session_id
            )
        if watch_autonomy in ("read_only", "pr_only"):
            import tempfile

            from .watch_guard import isolated_watch_env

            with tempfile.TemporaryDirectory(prefix="nika-watch-gh-") as gh_dir:
                env = isolated_watch_env(self._env, gh_dir)
                return await run_plan_readonly_command(
                    str(args["command"]),
                    cwd,
                    env,
                    limit,
                    allowed_roots=roots,
                    scratch_roots=scratch,
                )
        return await run_plan_readonly_command(
            str(args["command"]),
            cwd,
            env,
            limit,
            allowed_roots=roots,
            scratch_roots=scratch,
        )

    async def _session_thread_key(self, ledger: Any, session_id: str) -> str:
        if ledger is None:
            return ""
        identity = self._runtime.get_identity(session_id)
        if identity is None or not identity.task_id:
            return ""
        task = await ledger.get_task(identity.task_id)
        return task.thread_key if task is not None else ""

    async def bash(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        from .plan_mode import is_session_in_plan
        from .watch_guard import resolve_session_watch

        ledger = (
            self._ledger
            or self._runtime.watch_ledger
            or self._runtime.plan_ledger
        )
        watch_autonomy = ""
        in_plan = False
        if ledger is not None:
            _, watch_autonomy = await resolve_session_watch(
                ledger, self._runtime, ctx.session_id
            )
            in_plan = await is_session_in_plan(
                ledger, self._runtime, ctx.session_id
            )
        readonly = (
            watch_autonomy == "read_only"
            or in_plan
            or is_btw_session(ctx.session_id)
        )
        raw_cwd = str(args.get("cwd") or "").strip()
        if readonly:
            return await self._readonly_bash(args, ctx, raw_cwd)
        device, device_err = await self._resolve_bash_device(args, ctx)
        if device_err is not None:
            return device_err
        if device != "local":
            return await self._bash_remote(device, args, ctx)
        if not raw_cwd:
            wt = _session_worktree(self._runtime, ctx.session_id)
            if wt is not None and wt.path.is_dir():
                raw_cwd = str(wt.path)
            else:
                ws = await _session_explicit_workspace(
                    self._runtime,
                    ctx.session_id,
                    self._mount.roots,
                    ledger,
                )
                if ws is not None and ws.is_dir():
                    raw_cwd = str(ws)
        cwd = await asyncio.to_thread(_resolve_bash_cwd, raw_cwd)
        if not cwd.is_dir():
            return Completed(f"cwd is not a directory: {cwd}", is_error=True)
        thread_key = await self._session_thread_key(ledger, ctx.session_id)
        if args.get("detach"):
            if self._local_jobs is None:
                return Completed(
                    "detach=true requires a Device Link node name in 'device'; "
                    "use `nohup ... &` for untracked local background commands.",
                    is_error=True,
                )
            raw_timeout = args.get("timeout_seconds")
            try:
                job = await self._local_jobs.start(
                    str(args["command"]),
                    cwd=str(cwd),
                    timeout_seconds=(
                        float(raw_timeout)
                        if raw_timeout is not None
                        else None
                    ),
                    thread_key=thread_key,
                )
            except MemoryAdmissionError as exc:
                return Completed(str(exc), is_error=True)
            return Completed(
                f"job_id={job.job_id}\nstatus={job.status}\n"
                f"log_path={job.log_path}\n"
                "Use job_ctl(action='status'|'logs'|'kill', job_id=...).",
                structured={
                    "job_id": job.job_id,
                    "status": job.status,
                    "log_path": job.log_path,
                },
            )
        timeout = _local_bash_timeout(args.get("timeout_seconds"))
        limit = _BashLimit(cancel=ctx.cancel, timeout=timeout)
        if watch_autonomy == "pr_only":
            import tempfile

            from .watch_guard import isolated_watch_env

            with tempfile.TemporaryDirectory(prefix="nika-watch-gh-") as gh_dir:
                env = isolated_watch_env(self._env, gh_dir)
                return await _run_bash_command(
                    str(args["command"]),
                    cwd,
                    env,
                    limit,
                    local_jobs=self._local_jobs,
                    thread_key=thread_key,
                )
        return await _run_bash_command(
            str(args["command"]),
            cwd,
            self._env,
            limit,
            local_jobs=self._local_jobs,
            thread_key=thread_key,
        )


def register_workspace_tools(
    runtime: NikaToolRuntime,
    mount: WorkspaceMount,
    *,
    base_env: Mapping[str, str] | None = None,
    device_link: DeviceLinkRunner | None = None,
    local_jobs: LocalJobManager | None = None,
    ledger: Any | None = None,
) -> None:
    """Register write/edit/grep/bash with sanitized subprocess environment."""
    clean_env = _sanitize_env(
        base_env if base_env is not None else {"PATH": "/usr/bin:/bin"}
    )
    runtime.workspace_mount = mount
    toolset = _WorkspaceToolSet(
        runtime, mount, clean_env, device_link, local_jobs, ledger=ledger
    )
    fs_roles = ["coder", "top_talent"]
    read_roles = ["main", "coder", "doc_research", "eval", "top_talent"]
    runtime.register(WRITE_SPEC, toolset.write, roles=fs_roles)
    runtime.register(EDIT_SPEC, toolset.edit, roles=fs_roles)
    runtime.register(GREP_SPEC, toolset.grep, roles=read_roles)
    runtime.register(
        BASH_SPEC,
        toolset.bash,
        roles=read_roles,
        refiner=_refine_bash_readonly,
    )
