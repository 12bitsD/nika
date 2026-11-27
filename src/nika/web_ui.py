"""Static Web/PWA frontend asset loader.

Spec / Ownership:
- Reads responsive SPA assets from src/nika/static/ so HTML/CSS/JS live in
  native web files instead of long Python string literals.
"""

from __future__ import annotations

from pathlib import Path

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def load_web_asset(filename: str) -> str:
    """Read one bundled static Web/PWA asset by exact filename."""
    return (_STATIC_DIR / filename).read_text(encoding="utf-8")
