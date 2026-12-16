"""Typed records shared by the DSH market reader and compatibility converter."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_WIN_RESERVED_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE
)


def validate_safe_rel_path(raw: str) -> tuple[str, ...]:
    """Reject traversal, Windows drives/ADS, control chars, and reserved names."""
    if (
        not raw
        or "\\" in raw
        or ":" in raw
        or raw.startswith("/")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValueError(f"不安全路径: {raw!r}")
    parts = raw.rstrip("/").split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"不安全路径: {raw!r}")
    for part in parts:
        stem = part.rstrip(". ")
        if not stem or _WIN_RESERVED_RE.match(stem):
            raise ValueError(f"包含 Windows 保留名称: {raw!r}")
    return tuple(parts)


@dataclass(frozen=True)
class PackageSnapshot:
    name: str
    version: str
    manifest: dict[str, Any]
    files: dict[str, bytes]


@dataclass(frozen=True)
class ConversionPlan:
    plan_id: str
    kind: str
    name: str
    version: str
    summary: str
    warnings: tuple[str, ...]
    stage_dir: Path
    command: tuple[str, ...] = ()
    env_keys: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "plan_id": self.plan_id,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "summary": self.summary,
            "warnings": list(self.warnings),
            "command": list(self.command),
            "env_keys": list(self.env_keys),
            **self.extra,
        }
