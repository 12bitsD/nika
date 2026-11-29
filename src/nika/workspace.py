"""Workspace filesystem/bash tools and single-source path sandbox.

Spec / Ownership:
- Single source of truth for read/write path containment, symlink denial,
  `..` traversal denial, and protected behavior-file guards (reused by wiki).
- Owns env-var secret stripping and isolated process-group bash execution.
- JSON Schema types/ranges are validated upstream by nextloop.validate_calls;
  unhandled Path/re/OSError failures pass through ToolRegistry.execute.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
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
from .proc import BoundedProcessResult, run_bounded_process
from .shell_guard import validate_host_bash as _validate_host_bash
from .shell_guard.policy import PROTECTED_ANYWHERE, PROTECTED_LOWER
from .tools import NikaToolRuntime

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


def resolve_read_path(raw_path: str, allowed_roots: Sequence[Path]) -> Path:
    """Resolve a read target and enforce containment within allowed_roots."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError("No permitted read roots or empty path")
    raw = Path(raw_path).expanduser()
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
    matching_root = next((r for r in roots if r in resolved.parents), None)
    if matching_root is None:
        raise PermissionError(f"Write target escapes allowed root: {raw_path}")
    resolved_denied = [d.expanduser().resolve() for d in denied_roots]
    if any(resolved == d or d in resolved.parents for d in resolved_denied):
        raise PermissionError(
            f"Denied write root (use dedicated tool): {raw_path}"
        )
    if lexical.is_symlink() or _has_symlink_below_root(matching_root, lexical):
        raise PermissionError(f"Symlink write denied: {raw_path}")
    _check_protected_rel(resolved.relative_to(matching_root).parts, raw_path)
    return resolved


def _validate_bash_command(
    command: str,
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
) -> str | None:
    return _validate_host_bash(
        command,
        cwd=cwd,
        resolve_read_target=lambda target: resolve_read_path(target, roots),
        resolve_write_target=lambda target: resolve_write_path(
            target, roots, denied_roots
        ),
    )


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
    target.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
    return Completed(f"Edited {target}")


def _grep_single_file(
    file_path: Path, rx: re.Pattern[str], max_hits: int = 60
) -> list[str]:
    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    hits: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if not rx.search(line):
            continue
        hits.append(f"{file_path}:L{idx}: {line.strip()[:140]}")
        if len(hits) >= max_hits:
            break
    return hits


def _collect_grep_files(target: Path) -> list[Path]:
    """Collect regular non-symlink, non-.git files under target."""
    if target.is_file():
        return [] if target.is_symlink() else [target]
    root = target.resolve()
    return [
        f
        for f in sorted(root.rglob("*"))
        if not f.is_symlink()
        and not _has_symlink_below_root(root, f)
        and f.is_file()
        and ".git" not in f.relative_to(root).parts
    ]


def _run_grep_sync(target: Path, pattern: str) -> Completed:
    """Search regex pattern across regular files; invalid regex propagates."""
    rx = re.compile(pattern)
    hits: list[str] = []
    for f in _collect_grep_files(target):
        try:
            if f.stat().st_size > 2 * 1024 * 1024:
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


async def _run_bash_command(
    command: str,
    cwd: Path,
    clean_env: Mapping[str, str],
    limit: _BashLimit,
) -> ToolOutcome:
    """Execute bash in a new session; SIGKILL entire pgid on cancel or timeout."""
    result = await run_bounded_process(
        ["/bin/bash", "-lc", command],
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
    description="在工作区内执行 shell 命令",
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "cwd": {
                "type": "string",
                "description": "执行目录，默认工作区根目录",
            },
            "timeout_seconds": {
                "type": ["number", "null"],
                "minimum": 0.1,
                "maximum": 300,
                "description": "超时秒数（0.1-300，默认 30）",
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
    ) -> None:
        self._runtime = runtime
        self._mount = mount
        self._env = clean_env

    def write(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(args["content"]), encoding="utf-8")
        return Completed(f"Wrote {target}")

    def edit(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        return _apply_edit(target, str(args["old_text"]), str(args["new_text"]))

    async def grep(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        raw_p = str(args.get("path") or "") or (str(roots[0]) if roots else "")
        target = resolve_read_path(raw_p, roots)
        return await asyncio.to_thread(
            _run_grep_sync, target, str(args["pattern"])
        )

    async def bash(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        raw_timeout = args.get("timeout_seconds")
        timeout = 30.0 if raw_timeout is None else float(raw_timeout)
        if not math.isfinite(timeout):
            raise ValueError("timeout_seconds must be finite")
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        raw_cwd = str(args.get("cwd") or "") or (str(roots[0]) if roots else "")
        cwd = resolve_read_path(raw_cwd, roots)
        if not cwd.is_dir():
            return Completed(f"cwd is not a directory: {cwd}", is_error=True)
        guard_error = _validate_bash_command(
            str(args["command"]),
            cwd,
            roots,
            self._mount.denied_write_roots,
        )
        if guard_error is not None:
            return Completed(f"[BASH_BLOCKED] {guard_error}", is_error=True)
        limit = _BashLimit(cancel=ctx.cancel, timeout=timeout)
        return await _run_bash_command(
            str(args["command"]), cwd, self._env, limit
        )


def register_workspace_tools(
    runtime: NikaToolRuntime,
    mount: WorkspaceMount,
    *,
    base_env: Mapping[str, str] | None = None,
) -> None:
    """Register write/edit/grep/bash with sanitized subprocess environment."""
    clean_env = _sanitize_env(
        base_env if base_env is not None else {"PATH": "/usr/bin:/bin"}
    )
    toolset = _WorkspaceToolSet(runtime, mount, clean_env)
    fs_roles = ["coder", "top_talent"]
    read_roles = ["main", "coder", "doc_research", "eval", "top_talent"]
    runtime.register(WRITE_SPEC, toolset.write, roles=fs_roles)
    runtime.register(EDIT_SPEC, toolset.edit, roles=fs_roles)
    runtime.register(GREP_SPEC, toolset.grep, roles=read_roles)
    runtime.register(BASH_SPEC, toolset.bash, roles=fs_roles)
