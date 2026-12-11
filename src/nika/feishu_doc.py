"""Feishu document H2-section reader/editor with mandatory read-back check.

Spec / Ownership:
- Owns fence-aware H2 Markdown parsing/rendering, per-document write locking,
  consult read-only guard, and post-write read-back verification.
- LarkCliFeishuDocTransport translates bounded lark-cli responses and auth
  failures at the production transport boundary.
- Invariant failures raise ValueError and flow through ToolRegistry.execute.
"""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn, Protocol

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
)

from .contracts import TaskKind
from .doc_lint import format_doc_lint_notice, lint_document_markdown
from .lark_tools import (
    CliResult,
    _default_lark_cli_runner,
    _format_auth_failure,
    _parse_lark_response,
)
from .markdown_sections import find_h2_indices as _find_h2_indices
from .plan_mode import plan_mode_guard
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime, read_only_refiner

_FLAG_DOC = "--doc"
_FLAG_AS = "--as"


class FeishuDocTransport(Protocol):
    """Transport boundary for reading and overwriting Feishu Markdown docs."""

    async def read_doc(self, doc_token: str) -> str: ...
    async def write_doc(self, doc_token: str, markdown: str) -> None: ...


LarkCliDocRunner = Callable[[Sequence[str], bytes | None], Awaitable[CliResult]]


def _raise_lark_cli_doc_error(
    result: CliResult, payload: Mapping[str, Any] | str | None
) -> NoReturn:
    if isinstance(payload, Mapping):
        auth_error = _format_auth_failure(payload)
        if auth_error is not None:
            raise RuntimeError(auth_error)
    if result.returncode == 3:
        raise RuntimeError(
            "[LARK_AUTH_REQUIRED] lark-cli user authentication is missing "
            "or expired. Run `lark-cli auth login --recommend` on the host."
        )
    if isinstance(payload, Mapping):
        detail = json.dumps(payload, ensure_ascii=False)
    else:
        detail = payload or result.stdout or result.stderr
    raise RuntimeError(
        f"lark-cli document command failed (exit {result.returncode}): "
        f"{detail[:2000]}"
    )


def _parse_lark_json(raw: str) -> tuple[Any, bool]:
    try:
        return json.loads(raw), True
    except ValueError:
        return None, False


def _decode_lark_doc_markdown(result: CliResult) -> str:
    if result.returncode == 0:
        return result.stdout
    payload, _ = _parse_lark_json(result.stdout or result.stderr)
    _raise_lark_cli_doc_error(result, payload)


@dataclass(frozen=True)
class _SectionChange:
    kind: str
    title: str
    body: str

    @property
    def markdown(self) -> str:
        if self.body:
            return f"## {self.title}\n{self.body}"
        return f"## {self.title}"


def _diff_sections(before: str, after: str) -> _SectionChange:
    pre_before, secs_before = _parse_h2_blocks(before)
    pre_after, secs_after = _parse_h2_blocks(after)
    if pre_before != pre_after:
        raise ValueError(
            "Only H2 section edits are supported (preamble changed)"
        )
    if (
        len(secs_after) == len(secs_before) + 1
        and secs_after[: len(secs_before)] == secs_before
    ):
        title, body = secs_after[-1]
        return _SectionChange(kind="append", title=title, body=body)
    if len(secs_before) != len(secs_after):
        raise ValueError("Only single H2 replacement or append is supported")
    changed = [
        _SectionChange(kind="replace", title=new_title, body=new_body)
        for (old_title, old_body), (new_title, new_body) in zip(
            secs_before, secs_after, strict=True
        )
        if old_title == new_title and old_body != new_body
    ]
    if len(changed) != 1:
        raise ValueError("Expected exactly one changed H2 section")
    return changed[0]


def _block_id(elem: ET.Element) -> str:
    return elem.attrib.get("block-id") or elem.attrib.get("id") or ""


def _top_block_anchor(elem: ET.Element) -> str:
    direct = _block_id(elem)
    if direct:
        return direct
    if elem.tag == "excerpt":
        return str(elem.attrib.get("top-block-id", ""))
    return ""


def _parse_xml_blocks(content: str) -> list[ET.Element]:
    try:
        wrapper = ET.fromstring(f"<root>{content}</root>")
    except ET.ParseError as exc:
        raise RuntimeError(f"lark-cli returned invalid XML: {exc}") from exc
    if len(wrapper) == 1 and wrapper[0].tag == "fragment":
        return list(wrapper[0])
    return list(wrapper)


def _check_update_result(result: CliResult) -> None:
    ok, parsed = _parse_lark_response(result)
    if result.returncode != 0 or not ok:
        _raise_lark_cli_doc_error(result, parsed)
    data = parsed.get("data")
    status = str(data.get("result", "")) if isinstance(data, Mapping) else ""
    warnings = data.get("warnings") if isinstance(data, Mapping) else None
    if status != "success" or warnings:
        detail = json.dumps(parsed, ensure_ascii=False)[:1000]
        raise RuntimeError(
            f"lark-cli update not clean ({status or 'missing_result'}): {detail}"
        )


def _extract_slice_document(result: CliResult) -> Mapping[str, Any]:
    ok, parsed = _parse_lark_response(result)
    if result.returncode != 0 or not ok:
        _raise_lark_cli_doc_error(result, parsed)
    data = parsed.get("data")
    doc = data.get("document") if isinstance(data, Mapping) else None
    if not isinstance(doc, Mapping):
        raise RuntimeError("lark-cli slice returned no document")
    return doc


def _decode_xml_slice_page(
    result: CliResult,
) -> tuple[list[ET.Element], int, bool, str]:
    doc = _extract_slice_document(result)
    rev = doc.get("revision_id")
    content = doc.get("content")
    if not isinstance(rev, int) or rev < 0 or not isinstance(content, str):
        raise RuntimeError("lark-cli slice returned no revision or content")
    if doc.get("complete") is False or doc.get("truncated") is True:
        raise RuntimeError("lark-cli returned an incomplete document slice")
    next_cursor = doc.get("next_page_token") or doc.get("page_token") or ""
    return (
        _parse_xml_blocks(content),
        rev,
        bool(doc.get("has_more", False)),
        str(next_cursor),
    )


class LarkCliFeishuDocTransport:
    """Production Feishu transport applying targeted H2 block edits via lark-cli."""

    def __init__(
        self, *, runner: LarkCliDocRunner = _default_lark_cli_runner
    ) -> None:
        self._runner = runner
        self._snapshots: dict[str, str] = {}

    async def read_doc(self, doc_token: str) -> str:
        result = await self._runner(
            (
                "docs",
                "+fetch",
                _FLAG_DOC,
                doc_token,
                "--doc-format",
                "markdown",
                _FLAG_AS,
                "user",
                "--jq",
                ".data.document.content",
            ),
            None,
        )
        content = _decode_lark_doc_markdown(result)
        self._snapshots[doc_token] = content
        return content

    async def _fetch_xml_slice(
        self, doc_token: str, scope_args: Sequence[str]
    ) -> tuple[list[ET.Element], int]:
        blocks: list[ET.Element] = []
        revision: int | None = None
        cursor = ""
        seen: set[str] = set()
        while True:
            cursor_args = ("--page-token", cursor) if cursor else ()
            result = await self._runner(
                (
                    "docs",
                    "+fetch",
                    _FLAG_DOC,
                    doc_token,
                    *scope_args,
                    *cursor_args,
                    "--detail",
                    "with-ids",
                    _FLAG_AS,
                    "user",
                ),
                None,
            )
            page, rev, has_more, next_cursor = _decode_xml_slice_page(result)
            if revision is not None and rev != revision:
                raise RuntimeError(
                    "lark-cli slice revision changed during pagination"
                )
            revision = rev
            blocks.extend(page)
            if not has_more:
                return blocks, rev
            if not next_cursor or next_cursor == cursor or next_cursor in seen:
                raise RuntimeError("lark-cli slice pagination cursor invalid")
            seen.add(next_cursor)
            cursor = next_cursor

    async def _resolve_section_span(
        self, doc_token: str, title: str
    ) -> tuple[str, str, int]:
        outline, rev = await self._fetch_xml_slice(
            doc_token, ("--scope", "outline", "--max-depth", "2")
        )
        matches = [
            block_id
            for block in outline
            for elem in block.iter("h2")
            if _normalize_heading("".join(elem.itertext())) == title
            and (block_id := _block_id(elem))
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"Cannot uniquely locate H2 block '## {title}' in {doc_token}"
            )
        start_id = matches[0]
        children, section_rev = await self._fetch_xml_slice(
            doc_token, ("--scope", "section", "--start-block-id", start_id)
        )
        if section_rev != rev:
            raise RuntimeError(
                f"Document {doc_token} changed while resolving section {start_id}"
            )
        anchors = [_top_block_anchor(child) for child in children]
        if not anchors or not all(anchors) or anchors[0] != start_id:
            raise RuntimeError(
                f"Unanchored or unexpected section slice for block {start_id}"
            )
        return start_id, anchors[-1], rev

    async def write_doc(self, doc_token: str, markdown: str) -> None:
        if doc_token not in self._snapshots:
            await self.read_doc(doc_token)
        before = self._snapshots[doc_token]
        if markdown.strip() == before.strip():
            return
        change = _diff_sections(before, markdown)
        cmd = [
            "docs",
            "+update",
            _FLAG_DOC,
            doc_token,
            "--command",
            "append" if change.kind == "append" else "block_replace",
            "--doc-format",
            "markdown",
        ]
        if change.kind == "replace":
            start_id, end_id, rev = await self._resolve_section_span(
                doc_token, change.title
            )
            cmd.extend(
                [
                    "--start-block-id",
                    start_id,
                    "--end-block-id",
                    end_id,
                    "--revision-id",
                    str(rev),
                ]
            )
        cmd.extend(["--content", "-", _FLAG_AS, "user"])
        result = await self._runner(cmd, change.markdown.encode("utf-8"))
        _check_update_result(result)


@dataclass(frozen=True)
class _DocEdit:
    """Validated H2 section mutation payload for a single Feishu document."""

    action: str
    heading: str
    content: str


def _normalize_heading(raw: str) -> str:
    return raw.strip().lstrip("#").strip()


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


_EDIT_PROPS: dict[str, dict[str, Any]] = {
    "heading": {
        "type": "string",
        "description": "二级标题名称（不含 ## 前缀）",
    },
    "content": {"type": "string", "description": "章节正文（不含标题行）"},
}

FEISHU_DOC_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "read": ActionSpec(),
        "replace_section": ActionSpec(
            required=("heading", "content"), properties=_EDIT_PROPS
        ),
        "append": ActionSpec(
            required=("heading", "content"), properties=_EDIT_PROPS
        ),
    },
)

FEISHU_DOC_SPEC = ToolSpec(
    name="feishu_doc",
    description="按二级标题读取或局部修改飞书文档",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["read", "replace_section", "append"],
                "description": "读取、替换指定章节或追加新章节",
            },
            "doc_token": {"type": "string", "minLength": 1},
            "heading": {"type": "string"},
            "content": {
                "type": "string",
                "description": "章节正文（不含标题行）",
            },
        },
        "required": ["action", "doc_token"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


_refine_doc_spec = read_only_refiner(frozenset({"read"}))


async def _reconcile_readback(
    store: FeishuDocTransport,
    token: str,
    *,
    expected_md: str,
    write_error: Exception | None,
) -> UncertainSettled | None:
    """Verify remote doc matches expected Markdown after a write attempt."""
    detail = f" Submit error: {write_error}." if write_error else ""
    try:
        after_md = await store.read_doc(token)
    except Exception as exc:
        return UncertainSettled(
            f"Write to {token} may have persisted; mandatory read-back "
            f"verification failed: {exc}.{detail} Query current state before "
            "retrying."
        )
    if after_md.strip() != expected_md.strip():
        return UncertainSettled(
            f"Write to {token} may have persisted; mandatory read-back "
            f"verification mismatched.{detail} Query current state before "
            "retrying."
        )
    return None


async def _mutate_doc_locked(
    store: FeishuDocTransport,
    lock: asyncio.Lock,
    token: str,
    edit: _DocEdit,
) -> ToolOutcome:
    """Serialize read -> patch -> write -> mandatory read-back on one doc."""
    write_error: Exception | None = None
    async with lock:
        before_md = await store.read_doc(token)
        expected_md = _build_section_update(before_md, edit)
        try:
            await store.write_doc(token, expected_md)
        except Exception as exc:
            write_error = exc
        uncertain = await _reconcile_readback(
            store, token, expected_md=expected_md, write_error=write_error
        )
        if uncertain is not None:
            return uncertain
    clean_h = _normalize_heading(edit.heading)
    lint_target = expected_md if edit.action == "append" else edit.content
    notice = format_doc_lint_notice(
        lint_document_markdown(
            lint_target, check_section_count=edit.action == "append"
        )
    )
    warning = (
        f" (write error reconciled via read-back: {write_error})"
        if write_error
        else ""
    )
    return Completed(
        f"Updated {token} section '## {clean_h}' (read-back verified)"
        f"{notice}{warning}"
    )


def register_feishu_doc_tools(
    runtime: NikaToolRuntime, store: FeishuDocTransport
) -> None:
    """Register 'feishu_doc' tool with per-token write locking onto runtime."""
    doc_locks: dict[str, asyncio.Lock] = {}

    async def _handle_doc(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        action = str(args["action"])
        token = str(args["doc_token"]).strip()
        if not token:
            raise ValueError("doc_token must be a non-empty string")
        if action == "read":
            return Completed(_format_doc_read(await store.read_doc(token)))
        guard = plan_mode_guard(runtime, ctx.session_id)
        if guard is not None:
            return guard
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.kind == TaskKind.CONSULT:
            raise PermissionError("Consult peer review is read-only")
        edit = _DocEdit(
            action=action,
            heading=str(args.get("heading", "")),
            content=str(args.get("content", "")),
        )
        lock = doc_locks.setdefault(token, asyncio.Lock())
        outcome = await _mutate_doc_locked(store, lock, token, edit)
        if isinstance(outcome, Completed):
            clean_h = _normalize_heading(edit.heading)
            try:
                runtime.record_wiki_receipt(
                    ctx.session_id,
                    f"📄 Doc: {token} · ## {clean_h} 已回读校验",
                )
            except Exception as exc:
                return UncertainSettled(
                    f"Write to {token} was read-back verified, but recording "
                    f"the receipt failed: {exc}. The edit already persisted."
                )
        return outcome

    runtime.register(
        FEISHU_DOC_SPEC,
        _handle_doc,
        refiner=_refine_doc_spec,
        roles=["main", "doc_research"],
        actions=FEISHU_DOC_ACTION_SCHEMA,
    )
