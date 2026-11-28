"""Feishu document H2-section reader/editor with mandatory read-back check.

Spec / Ownership:
- Owns fence-aware H2 Markdown parsing/rendering, per-document write locking,
  consult read-only guard, and post-write read-back verification.
- Invariant failures raise ValueError and flow through ToolRegistry.execute.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .contracts import TaskKind
from .tools import NikaToolRuntime


class FeishuDocTransport(Protocol):
    """Transport boundary for reading and overwriting Feishu Markdown docs."""

    async def read_doc(self, doc_token: str) -> str: ...
    async def write_doc(self, doc_token: str, markdown: str) -> None: ...


@dataclass(frozen=True)
class _DocEdit:
    """Validated H2 section mutation payload for a single Feishu document."""

    action: str
    heading: str
    content: str


def _normalize_heading(raw: str) -> str:
    return raw.strip().lstrip("#").strip()


def _fence_run(line: str) -> tuple[str, int] | None:
    stripped = line.lstrip()
    if not stripped or stripped[0] not in ("`", "~"):
        return None
    char = stripped[0]
    run_len = len(stripped) - len(stripped.lstrip(char))
    return (char, run_len) if run_len >= 3 else None


def _next_fence_state(
    active: tuple[str, int] | None, line: str
) -> tuple[str, int] | None:
    stripped = line.lstrip()
    marker = _fence_run(stripped)
    if active is None:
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


def _find_h2_indices(lines: Sequence[str]) -> list[int]:
    """Locate '## ' headings outside fenced code blocks."""
    indices: list[int] = []
    fence: tuple[str, int] | None = None
    for idx, line in enumerate(lines):
        prev_fence = fence
        fence = _next_fence_state(fence, line)
        if prev_fence is None and fence is None and line.startswith("## "):
            indices.append(idx)
    return indices


def _parse_h2_blocks(markdown: str) -> tuple[str, list[tuple[str, str]]]:
    lines = markdown.splitlines()
    h2_indices = _find_h2_indices(lines)
    if not h2_indices:
        return markdown.strip(), []
    preamble = "\n".join(lines[: h2_indices[0]]).strip()
    sections: list[tuple[str, str]] = []
    for pos, start in enumerate(h2_indices):
        end = h2_indices[pos + 1] if pos + 1 < len(h2_indices) else len(lines)
        title = _normalize_heading(lines[start])
        body = "\n".join(lines[start + 1 : end]).strip()
        sections.append((title, body))
    return preamble, sections


def _render_h2_blocks(preamble: str, sections: list[tuple[str, str]]) -> str:
    rendered = [
        f"## {title}\n{body}" if body else f"## {title}"
        for title, body in sections
    ]
    chunks = [preamble, *rendered] if preamble else rendered
    return "\n\n".join(chunks) + "\n"


def _format_doc_read(markdown: str) -> str:
    """Format doc with H2 table of contents and 1-indexed line numbers."""
    _, sections = _parse_h2_blocks(markdown)
    toc = ", ".join(title for title, _ in sections) or "(none)"
    numbered = "\n".join(
        f"L{i}: {ln}" for i, ln in enumerate(markdown.splitlines(), start=1)
    )
    return f"[H2 Sections: {toc}]\n{numbered}"


def _build_section_update(before_md: str, edit: _DocEdit) -> str:
    """Compute updated Markdown for append or unique H2 section replacement."""
    clean_h = _normalize_heading(edit.heading)
    if not clean_h:
        raise ValueError("heading is required")
    clean_body = edit.content.strip()
    preamble, sections = _parse_h2_blocks(before_md)
    if edit.action == "append":
        if any(title == clean_h for title, _ in sections):
            raise ValueError(f"Section '## {clean_h}' already exists")
        sections.append((clean_h, clean_body))
        return _render_h2_blocks(preamble, sections)
    matches = [i for i, (t, _) in enumerate(sections) if t == clean_h]
    if len(matches) != 1:
        raise ValueError(f"Section '## {clean_h}' not uniquely found")
    lines = before_md.splitlines()
    h2_indices = _find_h2_indices(lines)
    start = h2_indices[matches[0]]
    end = (
        h2_indices[matches[0] + 1]
        if matches[0] + 1 < len(h2_indices)
        else len(lines)
    )
    old_span = lines[start:end]
    trailing_blank: list[str] = []
    while len(old_span) > 1 and not old_span[-1].strip():
        trailing_blank.insert(0, old_span.pop())
    replacement = [f"## {clean_h}", *clean_body.splitlines()]
    updated = [*lines[:start], *replacement, *trailing_blank, *lines[end:]]
    return "\n".join(updated) + "\n"


FEISHU_DOC_SPEC = ToolSpec(
    name="feishu_doc",
    description=(
        "Read or edit a Feishu document by H2 section ('read', "
        "'replace_section', 'append') with read-back check. Omit the "
        "'## ' heading line in content; leave neighboring sections untouched."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["read", "replace_section", "append"],
            },
            "doc_token": {"type": "string", "minLength": 1},
            "heading": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["action", "doc_token"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _refine_doc_spec(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
    """Downgrade read actions to PARALLEL/READ_ONLY for concurrent execution."""
    if args.get("action") == "read":
        return replace(
            spec,
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        )
    return spec


async def _mutate_doc_locked(
    store: FeishuDocTransport,
    lock: asyncio.Lock,
    token: str,
    edit: _DocEdit,
) -> Completed:
    """Serialize read -> patch -> write -> mandatory read-back on one doc."""
    async with lock:
        before_md = await store.read_doc(token)
        expected_md = _build_section_update(before_md, edit)
        await store.write_doc(token, expected_md)
        after_md = await store.read_doc(token)
        if after_md.strip() != expected_md.strip():
            raise RuntimeError(
                f"Mandatory read-back verification failed on {token}"
            )
    clean_h = _normalize_heading(edit.heading)
    return Completed(
        f"Updated {token} section '## {clean_h}' (read-back verified)"
    )


def register_feishu_doc_tools(
    runtime: NikaToolRuntime, store: FeishuDocTransport
) -> None:
    """Register 'feishu_doc' tool with per-token write locking onto runtime."""
    doc_locks: dict[str, asyncio.Lock] = {}

    async def _handle_doc(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        action = str(args["action"])
        token = str(args["doc_token"]).strip()
        if not token:
            raise ValueError("doc_token must be a non-empty string")
        if action == "read":
            return Completed(_format_doc_read(await store.read_doc(token)))
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.kind == TaskKind.CONSULT:
            raise PermissionError("Consult peer review is read-only")
        edit = _DocEdit(
            action=action,
            heading=str(args.get("heading", "")),
            content=str(args.get("content", "")),
        )
        lock = doc_locks.setdefault(token, asyncio.Lock())
        return await _mutate_doc_locked(store, lock, token, edit)

    runtime.register(FEISHU_DOC_SPEC, _handle_doc, refiner=_refine_doc_spec)
