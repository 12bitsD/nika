"""User-managed model catalog overlay (~/.nika/model_catalog.toml)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALIAS_RE = re.compile(r"[A-Za-z0-9_.-]+")
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9_.:/-]+")
DEFAULT_CONTEXT_WINDOW = 970_000
MIN_CONTEXT_WINDOW = 1024


@dataclass(frozen=True)
class CatalogEntry:
    """Serializable model definition stored in the user catalog overlay."""

    alias: str
    provider: str
    model_id: str
    fallback: str = ""
    vision: bool = False
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ModelCatalog:
    """Overlay model entries, default alias, and base-config tombstones."""

    entries: dict[str, CatalogEntry]
    default: str = ""
    removed: frozenset[str] = frozenset()


def normalize_context_window(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("context_window must be an integer")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("context_window must be an integer") from exc
    if not number.is_integer():
        raise ValueError("context_window must be an integer")
    window = int(number)
    if window < MIN_CONTEXT_WINDOW:
        raise ValueError(
            f"context_window must be at least {MIN_CONTEXT_WINDOW}"
        )
    return window


def normalize_max_output_tokens(value: Any) -> int | None:
    """Validate an optional positive integer output-token cap."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("max_output_tokens must be a positive integer")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("max_output_tokens must be a positive integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "max_output_tokens must be a positive integer"
        ) from exc
    if number < 1:
        raise ValueError("max_output_tokens must be a positive integer")
    return number


def validate_catalog_entry(entry: CatalogEntry) -> CatalogEntry:
    """Normalize and validate a user-supplied model definition."""
    alias = entry.alias.strip()
    model_id = entry.model_id.strip()
    provider = entry.provider.strip()
    fallback = entry.fallback.strip()
    if not _ALIAS_RE.fullmatch(alias):
        raise ValueError(f"Invalid model alias: {entry.alias!r}")
    if not _MODEL_ID_RE.fullmatch(model_id):
        raise ValueError(f"Invalid model_id: {entry.model_id!r}")
    if not _ALIAS_RE.fullmatch(provider):
        raise ValueError(f"Invalid provider name: {entry.provider!r}")
    if fallback and not _ALIAS_RE.fullmatch(fallback):
        raise ValueError(f"Invalid fallback alias: {entry.fallback!r}")
    if fallback == alias:
        raise ValueError("fallback cannot point to itself")
    return CatalogEntry(
        alias=alias,
        provider=provider,
        model_id=model_id,
        fallback=fallback,
        vision=bool(entry.vision),
        input_cost_per_1m=max(0.0, float(entry.input_cost_per_1m)),
        output_cost_per_1m=max(0.0, float(entry.output_cost_per_1m)),
        context_window=normalize_context_window(entry.context_window),
        max_output_tokens=normalize_max_output_tokens(
            entry.max_output_tokens
        ),
    )


def _parse_catalog_entry(alias: str, raw: Mapping[str, Any]) -> CatalogEntry:
    return validate_catalog_entry(
        CatalogEntry(
            alias=alias,
            provider=str(raw.get("provider", "")),
            model_id=str(raw.get("model_id", "")),
            fallback=str(raw.get("fallback", "")),
            vision=bool(raw.get("vision", False)),
            input_cost_per_1m=float(raw.get("input_cost_per_1m", 0.0)),
            output_cost_per_1m=float(raw.get("output_cost_per_1m", 0.0)),
            context_window=raw.get(
                "context_window",
                raw.get("context_size", DEFAULT_CONTEXT_WINDOW),
            ),
            max_output_tokens=raw.get("max_output_tokens"),
        )
    )


def _serialize_entry(entry: CatalogEntry) -> list[str]:
    lines = [
        f"[models.{json.dumps(entry.alias)}]",
        f"provider = {json.dumps(entry.provider)}",
        f"model_id = {json.dumps(entry.model_id)}",
        f"vision = {'true' if entry.vision else 'false'}",
        f"context_window = {entry.context_window}",
    ]
    if entry.fallback:
        lines.append(f"fallback = {json.dumps(entry.fallback)}")
    if entry.input_cost_per_1m:
        lines.append(f"input_cost_per_1m = {entry.input_cost_per_1m}")
    if entry.output_cost_per_1m:
        lines.append(f"output_cost_per_1m = {entry.output_cost_per_1m}")
    if entry.max_output_tokens is not None:
        lines.append(f"max_output_tokens = {entry.max_output_tokens}")
    lines.append("")
    return lines


def _read_removed(raw: Mapping[str, Any]) -> frozenset[str]:
    removed_raw = raw.get("removed") or {}
    aliases = (
        removed_raw.get("aliases", [])
        if isinstance(removed_raw, Mapping)
        else []
    )
    return frozenset(
        str(a).strip()
        for a in aliases
        if _ALIAS_RE.fullmatch(str(a).strip())
    )


class ModelCatalogStore:
    """Atomic catalog persistence; merges over config.toml without edits."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _guard(self) -> None:
        if self._path.is_symlink():
            raise PermissionError(
                f"Refusing symlink catalog file: {self._path}"
            )

    def load(self) -> ModelCatalog:
        self._guard()
        if not self._path.is_file():
            return ModelCatalog(entries={})
        raw: dict[str, Any] = tomllib.loads(
            self._path.read_text(encoding="utf-8")
        )
        models_raw = raw.get("models") or {}
        if not isinstance(models_raw, Mapping):
            raise ValueError("model_catalog.toml: [models] must be a table")
        entries = {
            str(alias): _parse_catalog_entry(str(alias), cfg)
            for alias, cfg in models_raw.items()
            if isinstance(cfg, Mapping)
        }
        default = str(raw.get("default", "")).strip()
        if not _ALIAS_RE.fullmatch(default):
            default = ""
        return ModelCatalog(
            entries=entries,
            default=default,
            removed=_read_removed(raw),
        )

    def _write(self, catalog: ModelCatalog) -> None:
        self._guard()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Managed by Nika model settings; merged over config.toml.",
            f"default = {json.dumps(catalog.default)}",
            "",
        ]
        for alias in sorted(catalog.entries):
            lines.extend(_serialize_entry(catalog.entries[alias]))
        lines.append("[removed]")
        tombstones = sorted(catalog.removed - set(catalog.entries))
        lines.append("aliases = " + json.dumps(tombstones))
        lines.append("")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".model-catalog-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write("\n".join(lines))
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def upsert(self, entry: CatalogEntry) -> CatalogEntry:
        clean = validate_catalog_entry(entry)
        cat = self.load()
        entries = {**cat.entries, clean.alias: clean}
        removed = cat.removed - {clean.alias}
        self._write(
            ModelCatalog(
                entries=entries, default=cat.default, removed=removed
            )
        )
        return clean

    def remove(self, alias: str) -> None:
        cleaned = alias.strip()
        if not _ALIAS_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid model alias: {alias!r}")
        cat = self.load()
        entries = {k: v for k, v in cat.entries.items() if k != cleaned}
        default = "" if cat.default == cleaned else cat.default
        self._write(
            ModelCatalog(
                entries=entries,
                default=default,
                removed=cat.removed | {cleaned},
            )
        )

    def set_default(self, alias: str | None) -> None:
        cleaned = (alias or "").strip()
        if cleaned and not _ALIAS_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid model alias: {alias!r}")
        cat = self.load()
        self._write(
            ModelCatalog(
                entries=cat.entries, default=cleaned, removed=cat.removed
            )
        )

    def apply_to_raw(
        self, raw: dict[str, Any], *, base_default: str = "fast"
    ) -> None:
        """Merge catalog entries, tombstones, and default into config dict."""
        cat = self.load()
        if not cat.entries and not cat.removed and not cat.default:
            return
        base_models = raw.get("models") or {}
        models = (
            dict(base_models) if isinstance(base_models, Mapping) else {}
        )
        for alias in cat.removed:
            models.pop(alias, None)
        for alias, entry in cat.entries.items():
            models[alias] = {
                "provider": entry.provider,
                "model_id": entry.model_id,
                "fallback": entry.fallback,
                "vision": entry.vision,
                "input_cost_per_1m": entry.input_cost_per_1m,
                "output_cost_per_1m": entry.output_cost_per_1m,
                "context_window": entry.context_window,
            }
            if entry.max_output_tokens is not None:
                models[alias]["max_output_tokens"] = (
                    entry.max_output_tokens
                )
        raw["models"] = models
        if "specialists" in raw:
            self._apply_default(raw, cat, base_default)

    @staticmethod
    def _apply_default(
        raw: dict[str, Any], cat: ModelCatalog, base_default: str
    ) -> None:
        """Drop tombstoned role bindings without guessing explicitness.

        Explicit role bindings (even when equal to ``base_default`` or
        ``cat.default``) stay intact; roles without a ``model`` key follow the
        catalog default dynamically via RoutingModelProvider.
        """
        del base_default
        base_specs = raw.get("specialists") or {}
        items = (
            base_specs.items() if isinstance(base_specs, Mapping) else ()
        )
        specs = {
            str(k): dict(v) for k, v in items if isinstance(v, Mapping)
        }
        for cfg in specs.values():
            cur = str(cfg.get("model", "")).strip()
            if cur and cur in cat.removed:
                cfg.pop("model", None)
        raw["specialists"] = specs
