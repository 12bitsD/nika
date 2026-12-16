"""Lightweight `/prove` prompt expansion (Arm A prompt-only cadence).

Expands `/prove <task>` into a `[prove_mode]` marker followed by the shared
`specialists/_shared/PROVE.md` beat fragment and the user's task body. No tools,
hooks, or database schema changes are introduced in Arm A.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from nika.contracts import PROVE_USAGE_TEXT, extract_prove_body, is_prove_prompt

PROVE_MODE_MARKER = "[prove_mode] 请按 /prove 验证节拍执行（见下）"


def _default_specialists_root() -> Path:
    return Path(__file__).resolve().parents[3] / "specialists"


@lru_cache(maxsize=4)
def _read_prove_fragment(root: str) -> str:
    path = Path(root) / "_shared" / "PROVE.md"
    if not path.is_file():
        raise FileNotFoundError(f"Missing shared /prove beat fragment: {path}")
    return path.read_text(encoding="utf-8")


def load_prove_fragment(specialists_root: Path | None = None) -> str:
    root = (
        specialists_root.expanduser().resolve()
        if specialists_root is not None
        else _default_specialists_root()
    )
    return _read_prove_fragment(str(root))


def expand_prove_prompt(
    raw: str, *, specialists_root: Path | None = None
) -> str:
    """Expand `/prove <task>`; leave all other prompts byte-identical."""
    if not is_prove_prompt(raw):
        return raw
    body = extract_prove_body(raw)
    if not body:
        return PROVE_USAGE_TEXT
    fragment = load_prove_fragment(specialists_root).rstrip("\n")
    return f"{PROVE_MODE_MARKER}\n{fragment}\n\n{body}"
