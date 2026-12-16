"""KV-cache-safe System Prefix assembler and soft runtime awareness formatter.

Spec / Ownership:
- Freezes a byte-identical System Prefix per (session_id, specialist) while
  MEMORY.md / domains/ signatures stay unchanged (100% KV-cache hits).
- When MEMORY.md or canonical domains change, the next turn re-assembles the
  scoped, redacted L0 prefix (<= 200 lines and <= 6000 UTF-8 bytes).
- Formats lightweight runtime awareness (source, workspace, step/time hint)
  for user-turn context without mutating the frozen System Prefix.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .memory_store import (
    SCOPE_TAG_RE,
    disk_auto_block_was_edited,
    list_all_atoms,
    memory_md_is_hand_edited,
    render_l0,
    sanitize_l0_text,
    scope_visible,
)

MAX_MEMORY_MD_LINES = 200
MAX_MEMORY_MD_BYTES = 6000
MANUAL_MEMORY_MAX_LINES = 40
MANUAL_MEMORY_MAX_BYTES = 1500
_AUTO_MARKER_LINES = frozenset({"<!-- auto:start -->", "<!-- auto:end -->"})


@dataclass(frozen=True)
class SoftAwareness:
    """Lightweight per-turn runtime context injected outside System Prefix."""

    specialist: str
    source: str
    workspace: str = ""
    elapsed_seconds: float = 0.0
    step_count: int = 0


def format_soft_awareness(info: SoftAwareness) -> str:
    """Render compact one-line awareness metadata without rigid rules."""
    parts = [f"role={info.specialist}", f"source={info.source}"]
    if info.workspace:
        parts.append(f"workspace={info.workspace}")
    if info.step_count > 0:
        parts.append(f"steps={info.step_count}")
    if info.elapsed_seconds > 0:
        parts.append(f"elapsed={int(info.elapsed_seconds)}s")
    return f"[RuntimeContext: {' | '.join(parts)}]"


def _read_scoped_memory(
    path: Path,
    *,
    specialist: str,
    max_lines: int = MAX_MEMORY_MD_LINES,
    max_bytes: int = MAX_MEMORY_MD_BYTES,
) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    return _filter_scoped_lines(
        raw_lines,
        specialist=specialist,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def _filter_scoped_lines(
    raw_lines: Sequence[str],
    *,
    specialist: str,
    max_lines: int,
    max_bytes: int,
) -> str:
    out: list[str] = []
    used_bytes = 0
    for raw_line in raw_lines:
        if len(out) >= max_lines:
            break
        if raw_line.strip() in _AUTO_MARKER_LINES:
            continue
        match = SCOPE_TAG_RE.search(raw_line)
        scope = match.group(1) if match else "global"
        if not scope_visible(scope, specialist):
            continue
        line = SCOPE_TAG_RE.sub("", raw_line).rstrip()
        if line.startswith("- "):
            line = "- " + sanitize_l0_text(line[2:])
        line_bytes = len(line.encode())
        cost = line_bytes + (1 if out else 0)
        if out and used_bytes + cost > max_bytes:
            break
        if not out and line_bytes > max_bytes:
            break
        out.append(line)
        used_bytes += cost
    while out and not out[-1]:
        out.pop()
    return "\n".join(out).strip()


def _resolve_contained_file(root: Path, candidate: Path) -> Path | None:
    try:
        if root.is_symlink():
            return None
        relative = candidate.relative_to(root)
        if ".." in relative.parts:
            return None
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        resolved_root = root.resolve()
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved_root not in resolved.parents:
        return None
    return resolved


class FrozenPrefixAssembler:
    """Cache per-session system prompts with content-hash invalidation."""

    def __init__(self, memory_dir: Path | None) -> None:
        self._memory_dir = (
            memory_dir.expanduser().resolve() if memory_dir else None
        )
        self._cache: dict[tuple[str, str], tuple[Any, str]] = {}

    def _memory_signature(self) -> Any:
        root = self._memory_dir
        if root is None or root.is_symlink():
            return None
        mem_path = _resolve_contained_file(root, root / "MEMORY.md")
        mem_sig: tuple[int, int, int, str] | None = None
        if mem_path is not None and mem_path.is_file():
            try:
                st = mem_path.stat()
                digest = hashlib.sha256(mem_path.read_bytes()).hexdigest()
                mem_sig = (st.st_mtime_ns, st.st_size, st.st_ino, digest)
            except OSError:
                mem_sig = None
        dom_sigs: list[tuple[str, int, int, int]] = []
        dom_dir = root / "domains"
        if not dom_dir.is_symlink() and dom_dir.is_dir():
            try:
                entries = sorted(dom_dir.glob("*.md"))
            except OSError:
                entries = []
            for entry in entries:
                resolved = _resolve_contained_file(root, entry)
                if resolved is None:
                    continue
                try:
                    st = resolved.stat()
                except OSError:
                    continue
                dom_sigs.append(
                    (entry.name, st.st_mtime_ns, st.st_size, st.st_ino)
                )
        return (mem_sig, tuple(dom_sigs))

    def _load_memory_text(self, role: str) -> str:
        root = self._memory_dir
        if root is None:
            return ""
        mem_path = _resolve_contained_file(root, root / "MEMORY.md")
        if mem_path is None:
            return ""
        dom_dir = root / "domains"
        if (
            not dom_dir.is_symlink()
            and dom_dir.is_dir()
            and any(dom_dir.glob("*.md"))
        ):
            if mem_path.is_file():
                canonical = render_l0(root, specialist="main", write=False)
                if memory_md_is_hand_edited(root, canonical):
                    combined = _compose_manual_and_role_l0(root, role)
                    if combined:
                        return combined
            rendered = render_l0(root, specialist=role, write=False)
            lines = [
                SCOPE_TAG_RE.sub("", ln).rstrip()
                for ln in rendered.splitlines()
            ]
            return "\n".join(lines).strip()
        return _read_scoped_memory(mem_path, specialist=role)

    def assemble(
        self,
        *,
        session_id: str,
        base_system_prompt: str,
        specialist: str = "main",
    ) -> str:
        """Return cached prefix if memory unchanged; rebuild on change."""
        role = specialist or "main"
        cache_key = (session_id, role)
        signature = self._memory_signature()
        cached = self._cache.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        sections = [base_system_prompt.strip()]
        memory_text = self._load_memory_text(role)
        if memory_text:
            sections.append(memory_text)
        frozen = "\n\n".join(s for s in sections if s)
        self._cache[cache_key] = (signature, frozen)
        return frozen

    def release(self, session_id: str) -> None:
        """Evict cached prefix once a session is permanently closed."""
        for key in [k for k in self._cache if k[0] == session_id]:
            self._cache.pop(key, None)


def _compose_manual_and_role_l0(root: Path, role: str) -> str:
    manual_raw, disk_inner, inner_edited = disk_auto_block_was_edited(root)
    manual = (
        _filter_scoped_lines(
            manual_raw.splitlines(),
            specialist=role,
            max_lines=MANUAL_MEMORY_MAX_LINES,
            max_bytes=MANUAL_MEMORY_MAX_BYTES,
        )
        if manual_raw
        else ""
    )
    manual_bytes = len(manual.encode("utf-8"))
    manual_lines = len(manual.splitlines())
    auto_bytes = max(1000, MAX_MEMORY_MD_BYTES - manual_bytes - 2)
    auto_lines = max(30, MAX_MEMORY_MD_LINES - manual_lines - 1)
    if inner_edited and disk_inner:
        auto_part = _filter_scoped_lines(
            disk_inner.splitlines(),
            specialist=role,
            max_lines=auto_lines,
            max_bytes=auto_bytes,
        )
    else:
        rendered = render_l0(
            root,
            specialist=role,
            write=False,
            max_bytes=auto_bytes,
            max_lines=auto_lines,
        )
        auto_part = "\n".join(
            SCOPE_TAG_RE.sub("", ln).rstrip() for ln in rendered.splitlines()
        ).strip()
    return "\n\n".join(part for part in (manual, auto_part) if part)


TASK_SNAPSHOT_MAX_BYTES = 2048
_TERMINAL_WATCH_STATES = frozenset({"done", "failed", "paused"})


@dataclass(frozen=True)
class TaskContext:
    """Authorized task scope used to select memory buckets and Watch state."""

    role: str
    workspace: str = ""
    context_hint: str = ""
    watches: Sequence[Any] = ()


def _workspace_slug(workspace: str) -> str:
    cleaned = workspace.strip().rstrip("/")
    if not cleaned:
        return ""
    name = cleaned.rsplit("/", 1)[-1]
    return re.sub(r"[^\w.+-]+", "-", name).strip("-").lower()[:64]


def _atom_bucket(atom: Any, role: str) -> str:
    if atom.scope not in ("global", role):
        return "exception"
    if atom.kind == "fact" and "wiki:" in atom.text.lower():
        return "wiki_pointer"
    if atom.kind == "preference":
        return "preference"
    return "lesson"


def _scope_allowed(scope: str, base_scopes: set[str], hint_lower: str) -> bool:
    if scope in base_scopes:
        return True
    return (
        scope.startswith("course:")
        and len(scope) > 7
        and scope[7:].lower() in hint_lower
    )


def _format_task_snapshot(
    buckets: dict[str, list[str]], watch_lines: list[str]
) -> str:
    titles = (
        ("preference", "## 用户偏好与红线（全局 / 当前角色）"),
        ("exception", "## 当前任务作用域例外（优先于全局）"),
        ("wiki_pointer", "## Wiki 原件索引指针（细节用 wiki_read 查原件）"),
        ("lesson", "## 相关经验与边界"),
    )
    parts = ["# Task Memory Snapshot"]
    for key, heading in titles:
        lines = buckets.get(key) or []
        if lines:
            parts.extend([heading, *lines])
    if watch_lines:
        parts.extend(
            ["## Watch 当前状态（进行中任务事实，非用户偏好）", *watch_lines]
        )
    text = "\n\n".join(parts) if len(parts) > 1 else ""
    encoded = text.encode("utf-8")
    if len(encoded) <= TASK_SNAPSHOT_MAX_BYTES:
        return text
    head = encoded[: TASK_SNAPSHOT_MAX_BYTES - 3].decode(
        "utf-8", errors="ignore"
    )
    return head + "..."


def _collect_buckets(
    memory_dir: Path, ctx: TaskContext
) -> dict[str, list[str]]:
    scopes = {"global", ctx.role}
    ws_slug = _workspace_slug(ctx.workspace)
    if ws_slug:
        scopes.add(f"workspace:{ws_slug}")
    hint_lower = ctx.context_hint.lower()
    docs = list_all_atoms(memory_dir)
    buckets: dict[str, list[str]] = {}
    for key in sorted(docs):
        for atom in docs[key].atoms:
            if atom.status != "active":
                continue
            if not _scope_allowed(atom.scope, scopes, hint_lower):
                continue
            bucket = _atom_bucket(atom, ctx.role)
            tag = f"[{atom.scope}] " if bucket == "exception" else ""
            buckets.setdefault(bucket, []).append(
                f"- {tag}{sanitize_l0_text(atom.text)}"
            )
    return buckets


def _format_watch_lines(watches: Sequence[Any]) -> list[str]:
    lines: list[str] = []
    for w in watches:
        state = str(getattr(w, "state", ""))
        if state in _TERMINAL_WATCH_STATES:
            continue
        name = getattr(w, "name", "")
        wakes = getattr(w, "wake_count", 0)
        lines.append(f"- {name} ({state}, wakes={wakes})")
        if len(lines) >= 6:
            break
    return lines


def build_task_memory_snapshot(memory_dir: Path, ctx: TaskContext) -> str:
    """Render a <=2KB task-scoped snapshot from authorized active atoms."""
    buckets = _collect_buckets(memory_dir, ctx)
    return _format_task_snapshot(buckets, _format_watch_lines(ctx.watches))


class TaskMemorySnapshotter:
    """Per-task frozen scoped snapshot plus mid-task tail notices."""

    def __init__(self, memory_dir: Path) -> None:
        self._memory_dir = memory_dir
        self._snapshots: dict[str, str] = {}
        self._tails: dict[str, list[str]] = {}

    def snapshot(self, task_id: str, ctx: TaskContext) -> str:
        if task_id not in self._snapshots:
            self._snapshots[task_id] = build_task_memory_snapshot(
                self._memory_dir, ctx
            )
        return self._snapshots[task_id]

    def record_update(self, task_id: str, notice: str) -> None:
        items = self._tails.setdefault(task_id, [])
        items.append(notice)
        del items[:-8]

    def tail_notice(self, task_id: str) -> str:
        items = self._tails.get(task_id) or []
        if not items:
            return ""
        lines = "\n".join(f"- {n}" for n in items[-5:])
        return (
            "[Memory Tail Notice: 本任务内更新的记忆已落盘并立即生效]\n"
            f"{lines}\n"
        )

    def release_task(self, task_id: str) -> None:
        self._snapshots.pop(task_id, None)
        self._tails.pop(task_id, None)
