"""Leaf Feishu rich-text/quote decoders shared by transport and live ingress."""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

_NODE_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "img": "[图片]",
        "media": "[媒体附件]",
    }
)


def _post_at_text(node: Mapping[str, Any], bot_open_ids: frozenset[str]) -> str:
    uid = str(node.get("user_id") or "").strip()
    if uid and uid in bot_open_ids:
        return ""
    name = str(node.get("user_name") or uid).strip()
    return f"@{name}" if name else ""


def parse_post_node(
    node: Mapping[str, Any], *, bot_open_ids: frozenset[str] = frozenset()
) -> str:
    tag = str(node.get("tag", "")).strip().lower()
    text = str(node.get("text", ""))
    if tag == "a":
        href = str(node.get("href", "")).strip()
        return f"{text} ({href})" if href and text else href or text
    if tag == "at":
        return _post_at_text(node, bot_open_ids)
    return _NODE_LABELS.get(tag, text)


def post_nodes(parsed: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    blocks = parsed.get("content")
    if not isinstance(blocks, list):
        return []
    return [
        node
        for row in blocks
        if isinstance(row, list)
        for node in row
        if isinstance(node, Mapping)
    ]


def _row_text(
    row: list[Any], *, strip_leading_at: bool, bot_open_ids: frozenset[str]
) -> str:
    nodes = [n for n in row if isinstance(n, Mapping)]
    first_is_at = nodes and str(nodes[0].get("tag", "")).lower() == "at"
    if strip_leading_at and first_is_at:
        nodes = nodes[1:]
    return "".join(
        parse_post_node(node, bot_open_ids=bot_open_ids) for node in nodes
    ).strip()


def parse_post_text(
    parsed: Mapping[str, Any], *, bot_open_ids: frozenset[str] = frozenset()
) -> str:
    blocks = parsed.get("content")
    if not isinstance(blocks, list):
        return str(parsed.get("title", "")).strip()
    parts: list[str] = []
    title = str(parsed.get("title", "")).strip()
    if title:
        parts.append(title)
    rows = [r for r in blocks if isinstance(r, list)]
    for idx, row in enumerate(rows):
        line = _row_text(
            row,
            strip_leading_at=idx == 0,
            bot_open_ids=bot_open_ids,
        )
        if line:
            parts.append(line)
    return "\n".join(parts)


def decode_lark_message_text(raw_content: str) -> str:
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return raw_content.strip()
    if not isinstance(parsed, Mapping):
        return ""
    if "text" in parsed:
        return str(parsed.get("text") or "").strip()
    if "content" in parsed or "title" in parsed:
        return parse_post_text(parsed)
    return ""
