"""Fence-aware Markdown H2 discovery and section extraction."""

from __future__ import annotations

from collections.abc import Sequence


def _strip_fence_indent(line: str, max_fence_indent: int | None) -> str:
    if max_fence_indent is None:
        return line.lstrip()
    indent = len(line) - len(line.lstrip(" "))
    return line[indent:] if indent <= max_fence_indent else ""


def _fence_run(
    line: str, max_fence_indent: int | None
) -> tuple[str, int] | None:
    stripped = _strip_fence_indent(line, max_fence_indent)
    if not stripped or stripped[0] not in ("`", "~"):
        return None
    char = stripped[0]
    run_len = len(stripped) - len(stripped.lstrip(char))
    return (char, run_len) if run_len >= 3 else None


def _next_fence_state(
    active: tuple[str, int] | None,
    line: str,
    max_fence_indent: int | None,
) -> tuple[str, int] | None:
    stripped = _strip_fence_indent(line, max_fence_indent)
    marker = _fence_run(line, max_fence_indent)
    if active is None:
        if marker is None:
            return None
        char, run_len = marker
        if char == "`" and "`" in stripped[run_len:]:
            return None
        return marker
    if marker is None:
        return active
    char, run_len = marker
    if (
        char == active[0]
        and run_len >= active[1]
        and not stripped[run_len:].strip()
    ):
        return None
    return active


def _iter_unfenced_lines(
    lines: Sequence[str], max_fence_indent: int | None
) -> list[tuple[int, str]]:
    visible: list[tuple[int, str]] = []
    fence: tuple[str, int] | None = None
    for idx, line in enumerate(lines):
        previous = fence
        fence = _next_fence_state(fence, line, max_fence_indent)
        if previous is None and fence is None:
            visible.append((idx, line))
    return visible


def find_h2_indices(
    lines: Sequence[str], *, max_fence_indent: int | None = None
) -> list[int]:
    """Return zero-based H2 indices, accepting arbitrary fence indent by default."""
    return [
        idx
        for idx, line in _iter_unfenced_lines(lines, max_fence_indent)
        if line.startswith("## ")
    ]


def h2_outline(
    lines: Sequence[str], *, max_fence_indent: int | None = 3
) -> list[tuple[int, str]]:
    """Return zero-based H2 lines using CommonMark fence indentation."""
    return [
        (idx, line)
        for idx, line in _iter_unfenced_lines(lines, max_fence_indent)
        if line.startswith("## ")
    ]


def extract_h2_section(
    text: str, section: str, *, max_fence_indent: int | None = 3
) -> str:
    """Extract one case-insensitively named H2 section, or an empty string."""
    lines = text.splitlines()
    visible = _iter_unfenced_lines(lines, max_fence_indent)
    wanted = section.strip().lower()
    start = next(
        (
            idx
            for idx, line in visible
            if line.startswith("## ") and line[3:].strip().lower() == wanted
        ),
        -1,
    )
    if start < 0:
        return ""
    end = next(
        (
            idx
            for idx, line in visible
            if idx > start and line.startswith("## ")
        ),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()
