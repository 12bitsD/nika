"""Typed records shared by the DSH market reader and compatibility converter."""

from __future__ import annotations

from dataclasses import dataclass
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

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "plan_id": self.plan_id,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "summary": self.summary,
            "warnings": list(self.warnings),
        }
