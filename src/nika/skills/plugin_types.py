"""Typed records shared by the DSH market reader and compatibility converter."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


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
