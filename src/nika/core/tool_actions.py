"""Pure parameter contracts, validation, and inline rendering for multi-action tools.

Spec / Ownership:
- Owns `ActionSpec` / `ActionSchema` declarations and resolves the selected
  action (including nested parameter objects such as `pocket.params`).
- Computes missing required fields and unfilled described optional fields for
  the selected action, renders inline Chinese field guides, and validates
  complete arguments with cached JSON Schema validators.
- Pure computation only: no async, no ToolRuntime wrappers, no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import jsonschema  # type: ignore[import-untyped]
from nextloop import ToolSpec


@dataclass(frozen=True)
class ActionSpec:
    """Required and optional parameter contract for one tool action."""

    required: tuple[str, ...] = ()
    properties: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionSchema:
    """Dispatch metadata for a multi-action tool."""

    field: str
    actions: Mapping[str, ActionSpec]
    nested_field: str = ""


FieldEntry = tuple[str, Mapping[str, Any]]


def _selected_action(
    actions: ActionSchema | None, args: Mapping[str, Any]
) -> tuple[str, ActionSpec | None]:
    if actions is None:
        return "", None
    key = str(args.get(actions.field, "")).strip()
    return key, actions.actions.get(key)


def _target_args(
    actions: ActionSchema | None,
    spec: ActionSpec | None,
    args: Mapping[str, Any],
) -> Mapping[str, Any]:
    if actions is None or spec is None or not actions.nested_field:
        return args
    nested = args.get(actions.nested_field)
    return nested if isinstance(nested, Mapping) else {}


def _type_label(schema: Mapping[str, Any]) -> str:
    raw = schema.get("type", "any")
    label = "/".join(str(t) for t in raw) if isinstance(raw, list) else str(raw)
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        label += " 可选值=" + "|".join(str(v) for v in enum)
    return label


def _field_lines(
    properties: Mapping[str, Any],
    required: Iterable[str],
    *,
    only: Iterable[str] | None = None,
) -> list[str]:
    req_set = frozenset(required)
    names = list(only) if only is not None else list(properties)
    lines: list[str] = []
    for name in names:
        prop = properties.get(name)
        if not isinstance(prop, Mapping):
            continue
        tag = "必填" if name in req_set else "选填"
        desc = str(prop.get("description", "")).strip()
        suffix = f": {desc}" if desc else ""
        lines.append(f"- {name} ({_type_label(prop)}, {tag}){suffix}")
    return lines


def action_key(actions: ActionSchema | None, args: Mapping[str, Any]) -> str:
    """Return the selected action discriminator for hint deduplication."""
    key, _ = _selected_action(actions, args)
    return key


def is_zero_arg_tool(spec: ToolSpec, actions: ActionSchema | None) -> bool:
    """Whether a tool takes no top-level fields and has no action dispatch."""
    return (
        actions is None
        and not spec.parameters.get("properties")
        and not spec.parameters.get("required")
    )


def _missing_required(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    top_props = spec.parameters.get("properties", {})
    top_req = spec.parameters.get("required", ())
    missing = [
        (name, top_props.get(name, {})) for name in top_req if name not in args
    ]
    _, action_spec = _selected_action(actions, args)
    if action_spec is not None and actions is not None:
        target = _target_args(actions, action_spec, args)
        missing.extend(
            (name, action_spec.properties.get(name, {}))
            for name in action_spec.required
            if name not in target
        )
    return missing


def missing_required_names(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> list[str]:
    """List missing top-level and selected-action required field names."""
    return [name for name, _ in _missing_required(spec, actions, args)]


def missing_required_message(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> str:
    """Render the inline missing-required guide, or '' when complete."""
    missing = _missing_required(spec, actions, args)
    if not missing:
        return ""
    names = [name for name, _ in missing]
    lines = _field_lines(dict(missing), names, only=names)
    return f"缺少必填字段，请补充后调用 {spec.name}:\n" + "\n".join(lines)


def _filter_unfilled(
    props: Mapping[str, Any],
    required: Iterable[str],
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    req_set = frozenset(required)
    return [
        (name, prop)
        for name, prop in props.items()
        if name not in req_set
        and name not in args
        and isinstance(prop, Mapping)
        and str(prop.get("description", "")).strip()
    ]


def _top_optional_props(
    spec: ToolSpec, actions: ActionSchema | None
) -> dict[str, Any]:
    top_req = frozenset(spec.parameters.get("required", ()))
    skip = (
        {actions.field, actions.nested_field} if actions is not None else set()
    )
    return {
        name: prop
        for name, prop in spec.parameters.get("properties", {}).items()
        if name not in top_req and name not in skip
    }


def optional_hint(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> str:
    """Render the unfilled optional-parameter hint for the selected action."""
    _, action_spec = _selected_action(actions, args)
    if (
        actions is not None
        and action_spec is not None
        and not actions.nested_field
    ):
        unfilled = _filter_unfilled(
            action_spec.properties, action_spec.required, args
        )
    else:
        merged = _top_optional_props(spec, actions)
        target = args
        required: Iterable[str] = ()
        if actions is not None and action_spec is not None:
            target = _target_args(actions, action_spec, args)
            required = action_spec.required
            for name, prop in action_spec.properties.items():
                merged.setdefault(name, prop)
        unfilled = _filter_unfilled(merged, required, target)
    if not unfilled:
        return ""
    lines = _field_lines(
        dict(unfilled), (), only=[name for name, _ in unfilled]
    )
    return "[未填的可选参数（本次未传，可按需使用）]\n" + "\n".join(lines)


def _render_one_action(name: str, actions: ActionSchema, wanted: str) -> str:
    chosen = actions.actions.get(wanted)
    if chosen is None:
        known = ", ".join(sorted(actions.actions))
        return f"未知动作 '{wanted}'。{name} 支持的 {actions.field}: {known}"
    lines = _field_lines(chosen.properties, chosen.required)
    body = "\n".join(lines) or "- （无需额外参数）"
    return f"{name} ({actions.field}='{wanted}') 字段:\n{body}"


def render_schema(
    spec: ToolSpec, actions: ActionSchema | None, refer: str | None
) -> str:
    """Render the full parameter guide or a single requested action guide."""
    wanted = (refer or "").strip()
    if actions is not None and wanted and wanted != "*":
        return _render_one_action(spec.name, actions, wanted)
    props = spec.parameters.get("properties", {})
    req = spec.parameters.get("required", ())
    lines = [f"{spec.name} 字段说明:"]
    lines.extend(_field_lines(props, req) or ["- （无固定顶层字段）"])
    if actions is not None:
        for action_name, action_spec in actions.actions.items():
            lines.append(f"[{actions.field}='{action_name}']")
            lines.extend(
                _field_lines(action_spec.properties, action_spec.required)
                or ["- （无需额外参数）"]
            )
    return "\n".join(lines)


_VALIDATOR_BY_ID: dict[
    int, tuple[Mapping[str, Any], jsonschema.Draft202012Validator]
] = {}


@lru_cache(maxsize=256)
def _schema_validator(schema_json: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(schema_json))


def _validator_for(
    schema: Mapping[str, Any],
) -> jsonschema.Draft202012Validator:
    cached = _VALIDATOR_BY_ID.get(id(schema))
    if cached is not None and cached[0] is schema:
        return cached[1]
    validator = _schema_validator(json.dumps(schema, sort_keys=True))
    if len(_VALIDATOR_BY_ID) >= 512:
        _VALIDATOR_BY_ID.clear()
    _VALIDATOR_BY_ID[id(schema)] = (schema, validator)
    return validator


def validate_types(
    spec: ToolSpec, actions: ActionSchema | None, args: Mapping[str, Any]
) -> str:
    """Validate top-level and selected-action types; return '' when valid."""
    validator = _validator_for(spec.parameters)
    errors = sorted(validator.iter_errors(args), key=lambda e: list(e.path))
    _, action_spec = _selected_action(actions, args)
    if (
        action_spec is not None
        and actions is not None
        and action_spec.properties
    ):
        target = _target_args(actions, action_spec, args)
        nested_validator = _validator_for(
            {"type": "object", "properties": dict(action_spec.properties)}
        )
        errors.extend(
            sorted(
                nested_validator.iter_errors(target), key=lambda e: list(e.path)
            )
        )
    if not errors:
        return ""
    first = errors[0]
    path = ".".join(str(p) for p in first.path) or "$"
    return f"参数校验失败 ({spec.name}.{path}): {first.message}"
