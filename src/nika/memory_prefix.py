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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .memory_store import (
    SCOPE_TAG_RE,
    render_l0,
    sanitize_l0_text,
    scope_visible,
)

MAX_MEMORY_MD_LINES = 200
MAX_MEMORY_MD_BYTES = 6000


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
    out: list[str] = []
    used_bytes = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if len(out) >= max_lines:
            break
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
