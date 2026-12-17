"""Tool definition compaction and size-based disclosure strategy selection.

Spec / Ownership:
- Prunes self-explanatory JSON Schema field descriptions while preserving
  constraint-bearing docs (units, formats, defaults, enums, action fields).
- Selects between `off`, `compact`, and `pinned_disclosure` from configured
  mode (`auto` / `on` / `off`) using catalog count and compact byte thresholds
  calibrated on the 120-run live benchmark.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from nextloop import (
    ToolCall,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)

MAX_OUTER_DESC_CHARS = 60
AUTO_TOOL_COUNT_THRESHOLD = 30
# Recalibrated for discriminated-union oneOf schemas: the small real main
# catalog (~13KB compact) must stay 'compact', while oversized probe catalogs
# (15 tools x ~1KB = ~17.7KB) still switch to 'pinned_disclosure'.
AUTO_SCHEMA_BYTES_THRESHOLD = 16_000
DEFAULT_CORE_PINNED = frozenset({"read", "write", "edit", "grep", "bash"})

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.。!！?？])\s+|\n+")
_SUBSCHEMA_MAP_KEYS = frozenset(
    {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    }
)
_SUBSCHEMA_LIST_KEYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SUBSCHEMA_SINGLE_KEYS = frozenset(
    {
        "items",
        "additionalProperties",
        "unevaluatedProperties",
        "propertyNames",
        "contains",
        "additionalItems",
        "unevaluatedItems",
        "not",
        "if",
        "then",
        "else",
        "contentSchema",
    }
)
_KEEP_FIELD_NAMES = frozenset({"action", "method", "refer"})
_KEEP_MARKERS = (
    "默认",
    "单位",
    "yyyy",
    "hh:mm",
    "cron",
    "不含",
    "回执",
    "范围",
    "可选值",
    "子命令",
    "操作类型",
    "编码",
    "需授权",
    "先查",
    "<repo>:",
    "数组",
    "验收",
    "done ",
    "回读",
    "时的",
    "工作区内",
    "default",
    "unit",
    "in cents",
    "iso ",
    "must",
    "only",
    "without",
    "prefix",
    "format",
    "required for",
)


def normalize_disclosure_mode(raw: str | bool) -> str:
    """Normalize bool/str config into 'auto', 'on', or 'off' (fail-closed)."""
    if isinstance(raw, bool):
        return "on" if raw else "off"
    cleaned = str(raw).strip().lower()
    aliases = {"true": "on", "false": "off", "yes": "on", "no": "off"}
    mode = aliases.get(cleaned, cleaned)
    if mode not in ("auto", "on", "off"):
        raise ValueError(
            f"Invalid tool_disclosure mode '{raw}'; expected auto, on, or off"
        )
    return mode


def short_description(text: str) -> str:
    """Return the first sentence of a description capped at 60 characters."""
    first = _SENTENCE_SPLIT_RE.split(text.strip(), maxsplit=1)[0]
    cleaned = " ".join(first.split())
    if len(cleaned) <= MAX_OUTER_DESC_CHARS:
        return cleaned
    cut = cleaned[: MAX_OUTER_DESC_CHARS - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "…"


def _keep_field_doc(field_name: str, doc: str) -> bool:
    if field_name in _KEEP_FIELD_NAMES:
        return True
    low = doc.lower()
    return any(marker in low for marker in _KEEP_MARKERS)


def _fast_copy(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if isinstance(value, list):
        return [_fast_copy(item) for item in value]
    if isinstance(value, dict):
        return {k: _fast_copy(v) for k, v in value.items()}
    return copy.deepcopy(value)


def _compact_value(key: str, value: Any) -> Any:
    if key in _SUBSCHEMA_MAP_KEYS and isinstance(value, Mapping):
        return {
            str(name): (
                _compact_subschema(sub, str(name))
                if isinstance(sub, Mapping)
                else _fast_copy(sub)
            )
            for name, sub in value.items()
        }
    if key in _SUBSCHEMA_LIST_KEYS and isinstance(value, list):
        return [
            _compact_subschema(item)
            if isinstance(item, Mapping)
            else _fast_copy(item)
            for item in value
        ]
    if key in _SUBSCHEMA_SINGLE_KEYS and isinstance(value, Mapping):
        return _compact_subschema(value)
    return _fast_copy(value)


def _compact_subschema(
    node: Mapping[str, Any], field_name: str = ""
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "description":
            if isinstance(value, str) and _keep_field_doc(field_name, value):
                out[key] = value
            continue
        out[key] = _compact_value(key, value)
    return out


def compact_parameters(parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Return a schema copy keeping only constraint-bearing field docs."""
    return _compact_subschema(parameters)


def compact_catalog_bytes(specs: Sequence[ToolSpec]) -> int:
    """Measure UTF-8 wire bytes of the compacted tool catalog."""
    payload = [
        {
            "name": s.name,
            "description": short_description(s.description),
            "parameters": compact_parameters(s.parameters),
        }
        for s in specs
    ]
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def select_disclosure_strategy(
    specs: Sequence[ToolSpec], mode: str | bool
) -> str:
    """Return 'off', 'compact', or 'pinned_disclosure' for the given catalog."""
    normalized = normalize_disclosure_mode(mode)
    if normalized == "off":
        return "off"
    if normalized == "on":
        return "pinned_disclosure"
    if (
        len(specs) >= AUTO_TOOL_COUNT_THRESHOLD
        or compact_catalog_bytes(specs) >= AUTO_SCHEMA_BYTES_THRESHOLD
    ):
        return "pinned_disclosure"
    return "compact"


class CompactToolRuntime:
    """Read-only spec projection stripping noisy docs without changing validation."""

    def __init__(
        self,
        inner: ToolRuntime,
        *,
        refine: Callable[[tuple[ValidatedCall, ...]], tuple[ValidatedCall, ...]]
        | None = None,
    ) -> None:
        self._inner = inner
        self._refine = refine
        self._catalog = self._build_catalog()

    def _build_catalog(self) -> tuple[ToolSpec, ...]:
        return tuple(
            replace(
                s,
                description=short_description(s.description),
                parameters=compact_parameters(s.parameters),
            )
            for s in self._inner.catalog()
        )

    async def start(self) -> None:
        start_fn = getattr(self._inner, "start", None)
        if callable(start_fn):
            await start_fn()
            self._catalog = self._build_catalog()

    async def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            await close_fn()

    def catalog(self) -> Sequence[ToolSpec]:
        return self._catalog

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        validated, issues = self._inner.validate(calls)
        if self._refine is not None and validated:
            validated = self._refine(validated)
        return validated, issues

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        return await self._inner.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )
