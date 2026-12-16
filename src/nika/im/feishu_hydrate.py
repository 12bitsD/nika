"""Bounded ingress pre-hydration for Feishu doc links and comment anchors."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

from nika.core.markdown_sections import find_h2_indices

from .feishu import FeishuInboundEvent, FeishuTransport

logger = logging.getLogger(__name__)

DocReader = Callable[[str], Awaitable[str]]
_DOC_LINK_RE = re.compile(
    r"https?://[^\s/]+/(docx|wiki|docs)/([A-Za-z0-9]+)"
)
_HYDRATE_TIMEOUT_SECONDS = 5.0


def extract_doc_links(text: str, limit: int = 3) -> tuple[tuple[str, str], ...]:
    """Extract up to `limit` unique (doc_type, token) pairs in message order."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for match in _DOC_LINK_RE.finditer(text):
        kind, token = match.group(1), match.group(2)
        if token in seen:
            continue
        seen.add(token)
        out.append((kind, token))
        if len(out) >= limit:
            break
    return tuple(out)


def summarize_doc_markdown(markdown: str, max_chars: int = 600) -> str:
    """Extract title, H2 outline, and a short preamble snippet."""
    lines = markdown.splitlines()
    title = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            break
        if stripped:
            break
    h2_titles = [
        lines[idx].strip().lstrip("#").strip()
        for idx in find_h2_indices(lines)
    ]
    preamble = " ".join(
        ln.strip()
        for ln in lines
        if ln.strip() and not ln.strip().startswith("#")
    )[:240]
    parts = [f"标题: {title or '(未命名)'}"]
    if h2_titles:
        parts.append(f"H2: {', '.join(h2_titles[:12])}")
    if preamble:
        parts.append(f"摘要: {preamble}")
    return " | ".join(parts)[:max_chars]


async def hydrate_feishu_docs(
    text: str, *, doc_reader: DocReader | None, limit: int = 3
) -> str:
    """Append a compact [Pre-hydrated Feishu Docs] block without blocking ingress."""
    if doc_reader is None:
        return text
    links = extract_doc_links(text, limit=limit)
    if not links:
        return text
    rows: list[str] = []
    for kind, token in links:
        try:
            md = await asyncio.wait_for(
                doc_reader(token), timeout=_HYDRATE_TIMEOUT_SECONDS
            )
            rows.append(f"- {kind}:{token} | {summarize_doc_markdown(md)}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Feishu doc pre-hydration skipped for %s: %s", token, exc
            )
            rows.append(f"- {kind}:{token} | 暂不可读（需工具重试或检查权限）")
    return f"{text}\n\n[Pre-hydrated Feishu Docs]\n" + "\n".join(rows)


def slice_comment_anchor(
    markdown: str, quote: str, *, context: int = 2
) -> tuple[str, ...]:
    """Locate the quoted paragraph and return ±`context` paragraphs."""
    needle = " ".join(quote.strip().split())
    if not needle:
        return ()
    paragraphs = [
        p.strip() for p in re.split(r"\n\s*\n", markdown) if p.strip()
    ]
    hit = next(
        (
            idx
            for idx, para in enumerate(paragraphs)
            if needle in " ".join(para.split())
        ),
        None,
    )
    if hit is None and len(needle) > 12:
        short = needle[:12]
        hit = next(
            (idx for idx, para in enumerate(paragraphs) if short in para),
            None,
        )
    if hit is None:
        return ()
    start = max(0, hit - context)
    end = min(len(paragraphs), hit + context + 1)
    return tuple(paragraphs[start:end])


async def hydrate_comment_anchor(
    event: FeishuInboundEvent,
    *,
    doc_reader: DocReader | None,
    raw_quote: str = "",
) -> FeishuInboundEvent:
    """Populate Comment-as-Anchor paragraphs when the webhook omits them."""
    if doc_reader is None or event.anchor_paragraphs:
        return event
    if not (event.doc_token and event.comment_id and raw_quote.strip()):
        return event
    try:
        md = await asyncio.wait_for(
            doc_reader(event.doc_token), timeout=_HYDRATE_TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Comment anchor fetch skipped: %s", exc)
        return event
    anchors = slice_comment_anchor(md, raw_quote)
    if not anchors:
        return event
    return replace(event, anchor_paragraphs=anchors)


async def _fetch_reply_context(
    inbound: FeishuInboundEvent,
    raw_msg: Mapping[str, Any],
    transport: Any,
    allowlist: frozenset[str],
) -> tuple[str, tuple[Any, ...]]:
    quoted = ""
    parent_id = str(raw_msg.get("parent_id") or "").strip()
    if parent_id and parent_id != inbound.message_id:
        try:
            quoted = await transport.get_message_text(parent_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Feishu parent quote fetch skipped: %s", exc)
    group_ctx = inbound.group_context
    if inbound.chat_type == "group" and not group_ctx:
        try:
            group_ctx = tuple(
                await transport.list_recent_group_messages(
                    inbound.chat_id,
                    exclude_message_id=inbound.message_id,
                    limit=6,
                    owner_ids=allowlist,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Feishu group context fetch skipped: %s", exc)
    return quoted, group_ctx


async def enrich_feishu_inbound_context(
    inbound: FeishuInboundEvent,
    raw_msg: Mapping[str, Any],
    *,
    transport: FeishuTransport,
    allowlist: frozenset[str] = frozenset(),
) -> FeishuInboundEvent:
    """Attach quoted parent, escaped group context, and doc pre-hydration."""

    from .feishu_doc import LarkCliFeishuDocTransport
    from .feishu_live import MessageContextFetcher

    quoted = ""
    group_ctx = inbound.group_context
    if isinstance(transport, MessageContextFetcher):
        quoted, group_ctx = await _fetch_reply_context(
            inbound, raw_msg, transport, allowlist
        )
    doc_reader = LarkCliFeishuDocTransport().read_doc
    enriched = await hydrate_comment_anchor(
        inbound,
        doc_reader=doc_reader,
        raw_quote=str(raw_msg.get("quote") or ""),
    )
    text = enriched.text
    if quoted.strip():
        text = f"[Quoted Message]\n{quoted.strip()[:800]}\n\n{text}".strip()
    text = await hydrate_feishu_docs(text, doc_reader=doc_reader, limit=3)
    return replace(enriched, text=text, group_context=group_ctx)


