"""Atomic per-specialist model alias overrides (~/.nika/model_routes.toml)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_ROLE_RE = re.compile(r"[A-Za-z0-9_-]+")
_ALIAS_RE = re.compile(r"[A-Za-z0-9_.:-]+")


class ModelRouteStore:
    """Persists /model overrides so switches apply next turn and survive restarts."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _guard(self) -> None:
        if self._path.is_symlink():
            raise PermissionError(f"Refusing symlink routes file: {self._path}")

    def all(self) -> dict[str, str]:
        self._guard()
        if not self._path.is_file():
            return {}
        raw: dict[str, Any] = tomllib.loads(
            self._path.read_text(encoding="utf-8")
        )
        section = raw.get("specialists") or {}
        if not isinstance(section, Mapping):
            raise ValueError("model_routes.toml: [specialists] must be a table")
        out: dict[str, str] = {}
        for role, entry in section.items():
            valid_role = bool(_ROLE_RE.fullmatch(str(role)))
            if not valid_role or not isinstance(entry, Mapping):
                raise ValueError(f"Invalid model route entry: {role}")
            alias = str(entry.get("model", "")).strip()
            if alias:
                if not _ALIAS_RE.fullmatch(alias):
                    raise ValueError(f"Invalid model alias: {alias}")
                out[str(role)] = alias
        return out

    def get(self, role: str) -> str:
        if not _ROLE_RE.fullmatch(role.strip()):
            return ""
        return self.all().get(role.strip(), "")

    def _write_all(self, routes: Mapping[str, str]) -> None:
        self._guard()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Managed by Nika /model; applies on the next turn without restart."
        ]
        for role in sorted(routes):
            lines.append(f"[specialists.{role}]")
            lines.append(f"model = {json.dumps(routes[role])}")
            lines.append("")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".model-routes-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write("\n".join(lines) + "\n")
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def set(self, role: str, alias: str | None) -> None:
        cleaned_role = role.strip()
        if not _ROLE_RE.fullmatch(cleaned_role):
            raise ValueError(f"Invalid specialist name: {role}")
        routes = self.all()
        cleaned_alias = (alias or "").strip()
        if not cleaned_alias or cleaned_alias in ("default", "reset"):
            routes.pop(cleaned_role, None)
        else:
            if not _ALIAS_RE.fullmatch(cleaned_alias):
                raise ValueError(f"Invalid model alias: {alias}")
            routes[cleaned_role] = cleaned_alias
        self._write_all(routes)
