"""Locate a local Chromium/Chrome binary for headless CDP browser tests."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

_MAC_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def chromium_bin() -> str | None:
    """Return an executable Chromium/Chrome path, or None when unavailable."""
    env_bin = os.environ.get("CHROMIUM_BIN", "").strip()
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin
    for name in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _MAC_CANDIDATES:
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None
