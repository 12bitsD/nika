"""Feishu CardKit 2.0 Markdown adaptation: tables, HTML, long code, chunking."""

from __future__ import annotations

import re
from dataclasses import dataclass

_FENCE_RE = re.compile(r"(```[^\n]*\n.*?```)", re.DOTALL)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_DETAILS_RE = re.compile(
    r"<details[^>]*>\s*<summary[^>]*>(.*?)</summary>(.*?)</details>",
    re.DOTALL | re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"</?(?!font\b)[A-Za-z][^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class AdaptedCardBody:
    body: str
    panels: tuple[tuple[str, str], ...] = ()


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines) or "|" not in lines[idx]:
        return False
    return bool(_TABLE_SEP_RE.match(lines[idx + 1]))


def _convert_table(lines: list[str], start: int) -> tuple[list[str], int]:
    headers = _split_table_row(lines[start])
    idx = start + 2
    rows: list[list[str]] = []
    while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
        rows.append(_split_table_row(lines[idx]))
        idx += 1
    out = [f"**{' / '.join(h for h in headers if h)}**"]
    for row in rows:
        cells = [
            f"{headers[col]}: {val}"
            for col, val in enumerate(row[: len(headers)])
            if val and headers[col]
        ]
        out.append(f"- {' · '.join(cells)}")
    return out, idx


def _clean_prose_segment(segment: str) -> str:
    text = _DETAILS_RE.sub(
        lambda m: f"\n**{m.group(1).strip()}**\n{m.group(2).strip()}\n",
        segment,
    )
    text = _BR_RE.sub("\n", text)
    lines = text.splitlines()
    out: list[str] = []
    idx = 0
    while idx < len(lines):
        if _is_table_start(lines, idx):
            converted, nxt = _convert_table(lines, idx)
            out.extend(converted)
            idx = nxt
            continue
        out.append(lines[idx])
        idx += 1
    return _HTML_TAG_RE.sub("", "\n".join(out))


def _fold_code_block(
    block: str, threshold: int, preview: int
) -> tuple[str, tuple[str, str] | None]:
    lines = block.splitlines()
    if len(lines) - 2 <= threshold:
        return block, None
    total = len(lines) - 2
    header = lines[0]
    omitted = f"…（其余 {total - preview} 行已折叠）"
    kept = "\n".join([header, *lines[1 : preview + 1], omitted, "```"])
    return kept, (f"完整代码（{total} 行）", block)


def adapt_feishu_markdown(
    text: str, *, code_fold_threshold: int = 15, code_preview_lines: int = 8
) -> AdaptedCardBody:
    """Adapt GFM tables/HTML/long code fences into mobile-friendly Feishu cards."""
    parts = _FENCE_RE.split(text)
    rendered: list[str] = []
    panels: list[tuple[str, str]] = []
    for part in parts:
        if part.startswith("```") and part.endswith("```"):
            kept, panel = _fold_code_block(
                part, code_fold_threshold, code_preview_lines
            )
            rendered.append(kept)
            if panel is not None:
                panels.append(panel)
        else:
            rendered.append(_clean_prose_segment(part))
    return AdaptedCardBody("".join(rendered).strip(), tuple(panels))


def _fence_lang(block: str) -> str:
    first = block.splitlines()[0] if block else "```"
    return first if first.startswith("```") else "```"


def _split_oversize_block(block: str, limit: int) -> list[str]:
    if len(block) <= limit:
        return [block]
    if not block.startswith("```"):
        return [block[i : i + limit] for i in range(0, len(block), limit)]
    lang = _fence_lang(block)
    inner = block[len(lang) : -3].strip("\n").splitlines()
    budget = max(40, limit - len(lang) - 12)
    chunks: list[str] = []
    cur: list[str] = []
    size = 0
    for line in inner:
        if cur and size + len(line) + 1 > budget:
            chunks.append(f"{lang}\n" + "\n".join(cur) + "\n```")
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        chunks.append(f"{lang}\n" + "\n".join(cur) + "\n```")
    return chunks


def chunk_feishu_text(text: str, limit: int = 2000) -> list[str]:
    """Split long replies on paragraph/fence boundaries with balanced fences."""
    blocks = [b for b in re.split(r"\n\s*\n", text) if b.strip()]
    pieces: list[str] = []
    for block in blocks:
        pieces.extend(_split_oversize_block(block, limit))
    packed: list[str] = []
    cur = ""
    for piece in pieces:
        candidate = f"{cur}\n\n{piece}" if cur else piece
        if cur and len(candidate) > limit:
            packed.append(cur)
            cur = piece
        else:
            cur = candidate
    if cur:
        packed.append(cur)
    if len(packed) <= 1:
        return packed
    return [
        f"{ch}\n\n*({idx}/{len(packed)})*"
        for idx, ch in enumerate(packed, 1)
    ]
