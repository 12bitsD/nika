"""Compact full-catalog rendering for ``Available Skills:`` system prompts.

Empirical gate (16 cross-lingual/indirect-intent cases x 3 runs) showed that
exposing every visible skill name with a clean, compact description in the
system prompt beats both BM25 pre-routing (44.4% vs 92.6% holdout recall) and
local multilingual vector top-k (74.1%). This module keeps every skill name
intact, cleans YAML block-scalar / multiline descriptions, and steps down
per-entry description length when a configurable character budget is exceeded.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

_YAML_BLOCK_LINE_RE = re.compile(r"^[>|][+-]?$")
_YAML_CHOMP_PREFIX_RE = re.compile(r"^[>|][+-]\s+")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_QUOTED_RUN_RE = re.compile(
    r'((?:"[^"\n]{1,40}"\s*,\s*){3})"[^"\n]{1,40}"(?:\s*,\s*"[^"\n]*")+'
)
_ZH_QUOTED_RUN_RE = re.compile(
    r"((?:“[^”\n]{1,40}”\s*[、,，]\s*){3})“[^”\n]{1,40}”(?:\s*[、,，]\s*“[^”\n]*”)+"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?])\s*|(?<=\.)\s+|;\s*")
_TRIGGER_TAIL_RE = re.compile(
    r"(触发词[：:].*|Use when\b.*|requests?\b.*|when\b.*)$", re.IGNORECASE
)
_BOUNDARY_CHARS = "。；，、！？.!?;, "
_LEADING_DELIMS = " ;；,，、:："
_ABBREV_END_RE = re.compile(
    r"\b(?:e\.g|i\.e|etc|vs|cf|fig|approx)\.$", re.IGNORECASE
)
_WORD_CHAR_RE = re.compile(r"[a-zA-Z0-9一-鿿]")
_MIN_HEAD_CHARS = 12


def _strip_yaml_block_marker(line: str) -> str:
    stripped = line.strip()
    if _YAML_BLOCK_LINE_RE.fullmatch(stripped):
        return ""
    return _YAML_CHOMP_PREFIX_RE.sub("", stripped, count=1)


def clean_skill_description(raw: str) -> str:
    """Collapse YAML block scalars, links, and whitespace into one clean line.

    Only standalone ``>``/``|`` block headers and explicit chomping prefixes
    (``>- ``/``|+ ``) are removed, preserving comparisons like ``> 5ms``.
    """
    text = " ".join(
        cleaned
        for line in raw.splitlines()
        if (cleaned := _strip_yaml_block_marker(line))
    )
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _BACKTICK_RE.sub(r"\1", text)
    text = " ".join(text.split())
    text = _QUOTED_RUN_RE.sub(r"\1…", text)
    return _ZH_QUOTED_RUN_RE.sub(r"\1…", text)


def _cut_at_boundary(text: str, room: int) -> str:
    if room <= 1:
        return "…"[: max(0, room + 1)]
    window = text[:room]
    floor = int(room * 0.65)
    cut = max(window.rfind(ch) for ch in _BOUNDARY_CHARS)
    if cut >= floor:
        window = window[:cut]
    return window.rstrip(" ,，、;；:：") + "…"


def _usable_head(head: str, text: str) -> bool:
    h = head.strip()
    if len(h) < _MIN_HEAD_CHARS or len(h) >= len(text):
        return False
    return bool(_WORD_CHAR_RE.search(h)) and _ABBREV_END_RE.search(h) is None


def _pack_head_and_trigger(text: str, *, head: str, room: int) -> str | None:
    if len(head) >= room - 24:
        return None
    rest = text[len(head) :]
    m = _TRIGGER_TAIL_RE.search(rest)
    if not m:
        return None
    tail = m.group(0)
    skipped_middle = bool(rest[: m.start()].strip(" 。；;"))
    sep = " … " if skipped_middle else " "
    tail_room = room - len(head) - len(sep)
    if tail_room < 8:
        return None
    if len(tail) <= tail_room:
        return f"{head}{sep}{tail}"
    return f"{head}{sep}{_cut_at_boundary(tail, tail_room)}"


def _truncate_cleaned(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 4:
        return text[: max_chars - 1].rstrip() + "…"
    room = max_chars - 1
    head = _SENTENCE_SPLIT_RE.split(text, maxsplit=1)[0]
    if _usable_head(head, text):
        packed = _pack_head_and_trigger(text, head=head, room=room)
        if packed is not None:
            return packed
        if len(head) <= room:
            return head.rstrip(" ,，、;；:：") + "…"
    return _cut_at_boundary(text, room)


def compact_skill_description(raw: str, max_chars: int = 160) -> str:
    """Clean and soft-truncate one description at a word/punctuation boundary."""
    text = clean_skill_description(raw).lstrip(_LEADING_DELIMS)
    return _truncate_cleaned(text, max_chars)


def _render_at_cap(entries: Sequence[tuple[str, str]], cap: int) -> str:
    body = "\n".join(
        f"- {name}: {_truncate_cleaned(desc.lstrip(_LEADING_DELIMS), cap)}"
        for name, desc in entries
    )
    return f"Available Skills:\n{body}\n\n"


def render_compact_skills_block(
    skills: Sequence[Any],
    *,
    entry_max_chars: int = 160,
    budget_chars: int = 16000,
) -> str:
    """Render every visible skill as ``- name: desc`` within ``budget_chars``.

    ``budget_chars <= 0`` disables the total budget while still cleaning and
    soft-truncating each entry to ``entry_max_chars``. Skill names are never
    dropped, even if the budget can only fit the name-only skeleton.
    """
    entries = [
        (str(s.name), clean_skill_description(str(s.description)))
        for s in skills
    ]
    if not entries:
        return ""
    cap0 = max(8, int(entry_max_chars))
    steps = {c for c in (140, 80, 40, 16) if c < cap0}
    tiers = sorted({cap0, *steps, 1}, reverse=True)
    for cap in tiers:
        block = _render_at_cap(entries, cap)
        if budget_chars <= 0 or len(block) <= budget_chars:
            return block
    skeleton = "\n".join(f"- {name}:" for name, _ in entries)
    return f"Available Skills:\n{skeleton}\n\n"


def compact_catalog_stats(
    skills: Sequence[Any],
    *,
    entry_max_chars: int = 160,
    budget_chars: int = 16000,
) -> dict[str, int]:
    """Read-only size comparison between raw and compact catalogs."""
    raw = (
        "Available Skills:\n"
        + "\n".join(f"- {s.name}: {s.description}" for s in skills)
        + "\n\n"
        if skills
        else ""
    )
    compact = render_compact_skills_block(
        skills, entry_max_chars=entry_max_chars, budget_chars=budget_chars
    )
    return {
        "skills": len(skills),
        "raw_chars": len(raw),
        "compact_chars": len(compact),
        "raw_bytes": len(raw.encode("utf-8")),
        "compact_bytes": len(compact.encode("utf-8")),
    }
