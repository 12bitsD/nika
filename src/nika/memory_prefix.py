"""KV-cache-safe System Prefix assembler and soft runtime awareness formatter.

Spec / Ownership:
- Freezes one byte-identical System Prefix per session_id at Session creation
  in strict order: pack prompt (SYSTEM.md -> <specialist>/AGENTS.md) ->
  ~/.nika/memory/MEMORY.md (<= 200 lines).
- Subsequent edits to MEMORY.md affect ONLY new sessions, preserving 100%
  prompt-cache hits for ongoing multi-turn sessions.
- Formats lightweight runtime awareness (source, workspace, step/time hint)
  for user-turn context without mutating the frozen System Prefix.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MAX_MEMORY_MD_LINES = 200


@dataclass(frozen=True)
class SoftAwareness:
    """Lightweight per-turn runtime context injected outside System Prefix."""

    specialist: str
    source: str
    workspace: str = ""
    elapsed_seconds: float = 0.0
    step_count: int = 0
    device: str = "local"


def format_soft_awareness(info: SoftAwareness) -> str:
    """Render compact one-line awareness metadata without rigid rules."""
    parts = [f"role={info.specialist}", f"source={info.source}"]
    if info.workspace:
        parts.append(f"workspace={info.workspace}")
    if info.step_count > 0:
        parts.append(f"steps={info.step_count}")
    if info.elapsed_seconds > 0:
        parts.append(f"elapsed={int(info.elapsed_seconds)}s")
    device = (info.device or "local").strip() or "local"
    if device != "local":
        parts.append(f"device={device}")
    line = f"[RuntimeContext: {' | '.join(parts)}]"
    if device != "local":
        line += (
            f" | bash 默认在远端设备 {device} 执行，"
            "read/write/edit/grep 与工作区面板仍操作本机工作区，"
            "显式传 device='local' 回本机执行"
        )
    return line


def _read_capped_lines(path: Path, max_lines: int | None = None) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8").splitlines()
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
    return "\n".join(lines).strip()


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
    """Builds and caches immutable per-session system prompts for KV cache."""

    def __init__(self, memory_dir: Path | None) -> None:
        self._memory_dir = (
            memory_dir.expanduser().resolve() if memory_dir else None
        )
        self._cache: dict[str, str] = {}

    def assemble(self, *, session_id: str, base_system_prompt: str) -> str:
        """Return frozen system prompt for session_id (100% cache-stable)."""
        cached = self._cache.get(session_id)
        if cached is not None:
            return cached
        sections = [base_system_prompt.strip()]
        if self._memory_dir is not None:
            memory_path = _resolve_contained_file(
                self._memory_dir, self._memory_dir / "MEMORY.md"
            )
            memory_text = (
                _read_capped_lines(memory_path, max_lines=MAX_MEMORY_MD_LINES)
                if memory_path
                else ""
            )
            if memory_text:
                sections.append(memory_text)
        frozen = "\n\n".join(s for s in sections if s)
        self._cache[session_id] = frozen
        return frozen

    def release(self, session_id: str) -> None:
        """Evict cached prefix once a session is permanently closed."""
        self._cache.pop(session_id, None)
