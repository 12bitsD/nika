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

import jsonschema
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


def tool_error(
    code: str,
    message: str,
    *,
    fields: Iterable[tuple[str, object]] = (),
    hint: str = "",
) -> str:
    """Format a single-line structured, recoverable tool error string."""
    parts = [f"[TOOL_ERROR code={code}] {message}"]
    parts.extend(f"{key}={value}" for key, value in fields)
    if hint:
        parts.append(f"hint={hint}")
    return " | ".join(part.replace("\n", " ") for part in parts)


def _dedup(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _oneof_branches(spec: ToolSpec) -> list[Mapping[str, Any]]:
    raw = spec.parameters.get("oneOf")
    if not isinstance(raw, list):
        return []
    return [b for b in raw if isinstance(b, Mapping)]


def _allowed_action_names(
    spec: ToolSpec, actions: ActionSchema
) -> tuple[str, ...]:
    props = spec.parameters.get("properties")
    if isinstance(props, Mapping):
        disc = props.get(actions.field)
        if isinstance(disc, Mapping) and isinstance(disc.get("enum"), list):
            allowed = [str(a) for a in disc["enum"]]
            return tuple(a for a in actions.actions if a in allowed)
    return tuple(actions.actions)


def _branch_action_spec(
    branch: Mapping[str, Any], actions: ActionSchema
) -> ActionSpec | None:
    bprops = branch.get("properties")
    if not isinstance(bprops, Mapping):
        return None
    disc = bprops.get(actions.field)
    if not isinstance(disc, Mapping):
        return None
    action_name = disc.get("const")
    return (
        actions.actions.get(action_name)
        if isinstance(action_name, str)
        else None
    )


def _branch_top_required(
    branch: Mapping[str, Any], actions: ActionSchema
) -> set[str]:
    action_spec = _branch_action_spec(branch, actions)
    action_req = set(action_spec.required) if action_spec is not None else set()
    return set(str(r) for r in (branch.get("required") or ())) - action_req


def _common_top_required(
    spec: ToolSpec, actions: ActionSchema | None
) -> tuple[str, ...]:
    if actions is None:
        raw = spec.parameters.get("required")
        return tuple(str(r) for r in raw) if isinstance(raw, list) else ()
    branches = _oneof_branches(spec)
    if branches:
        common = _branch_top_required(branches[0], actions)
        for branch in branches[1:]:
            common &= _branch_top_required(branch, actions)
        skip = {actions.field, actions.nested_field}
        return tuple(sorted(common - skip))
    raw = spec.parameters.get("required")
    return tuple(
        str(r)
        for r in (raw if isinstance(raw, list) else ())
        if r != actions.field
    )


def _branch_props_lookup(
    spec: ToolSpec, name: str
) -> Mapping[str, Any]:
    props = spec.parameters.get("properties")
    if isinstance(props, Mapping):
        found = props.get(name)
        if isinstance(found, Mapping):
            return found
    for branch in _oneof_branches(spec):
        bprops = branch.get("properties")
        if isinstance(bprops, Mapping):
            found = bprops.get(name)
            if isinstance(found, Mapping):
                return found
    return {}


def _branch_for_action(
    spec: ToolSpec, actions: ActionSchema, action_name: str
) -> Mapping[str, Any] | None:
    for branch in _oneof_branches(spec):
        bprops = branch.get("properties")
        if not isinstance(bprops, Mapping):
            continue
        disc = bprops.get(actions.field)
        if isinstance(disc, Mapping) and disc.get("const") == action_name:
            return branch
    return None


def _nested_branch_props(
    actions: ActionSchema,
    action_name: str,
    action_spec: ActionSpec,
) -> dict[str, Any]:
    nested_schema: dict[str, Any] = {
        "type": "object",
        "description": f"{actions.field}='{action_name}' 的已知参数；未列出字段透传",
    }
    if action_spec.properties:
        nested_schema["properties"] = dict(action_spec.properties)
    if action_spec.required:
        nested_schema["required"] = list(action_spec.required)
    return nested_schema


def _branch_discriminator(
    base_props: Mapping[str, Any],
    actions: ActionSchema,
    action_name: str,
) -> dict[str, Any]:
    disc = dict(base_props.get(actions.field, {"type": "string"}))
    disc.pop("enum", None)
    disc.pop("description", None)
    disc["const"] = action_name
    return disc


def _merge_schema(
    base: Mapping[str, Any], override: Mapping[str, Any]
) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge_schema(merged[key], value)
        else:
            merged[key] = value
    return merged


def _nested_action_branch(
    base_props: Mapping[str, Any],
    actions: ActionSchema,
    action_name: str,
    action_spec: ActionSpec,
) -> dict[str, Any]:
    disc = _branch_discriminator(base_props, actions, action_name)
    nested_props = _nested_branch_props(actions, action_name, action_spec)
    props: dict[str, Any] = {
        actions.field: disc,
        actions.nested_field: nested_props,
    }
    required = [actions.field]
    if action_spec.required:
        required.append(actions.nested_field)
    return {
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def _flat_action_branch(
    base_props: Mapping[str, Any],
    base_required: tuple[str, ...],
    actions: ActionSchema,
    action_name: str,
    action_spec: ActionSpec,
) -> dict[str, Any]:
    disc = _branch_discriminator(base_props, actions, action_name)
    props: dict[str, Any] = {actions.field: disc}
    for name in base_required:
        if name in base_props and name != actions.field:
            props[name] = dict(base_props[name])
    for name, prop in action_spec.properties.items():
        base_prop = base_props.get(name)
        props[name] = (
            _merge_schema(base_prop, prop)
            if isinstance(base_prop, Mapping)
            else dict(prop)
        )
    for name in action_spec.required:
        if name in base_props and name not in props:
            props[name] = dict(base_props[name])
    req_names = _dedup(
        [
            actions.field,
            *(n for n in base_required if n in props),
            *(n for n in action_spec.required if n in props),
        ]
    )
    return {
        "properties": props,
        "required": list(req_names),
        "additionalProperties": False,
    }


def _branch_for_single_action(
    base_props: Mapping[str, Any],
    base_required: tuple[str, ...],
    actions: ActionSchema,
    action_name: str,
    action_spec: ActionSpec,
) -> dict[str, Any]:
    if actions.nested_field:
        return _nested_action_branch(
            base_props, actions, action_name, action_spec
        )
    return _flat_action_branch(
        base_props, base_required, actions, action_name, action_spec
    )


def build_oneof_parameters(
    spec: ToolSpec, actions: ActionSchema
) -> dict[str, Any]:
    """Build a discriminated-union ``oneOf`` schema from ``ActionSchema``."""
    base = spec.parameters
    raw_props = base.get("properties")
    base_props = dict(raw_props) if isinstance(raw_props, Mapping) else {}
    raw_req = base.get("required")
    base_required = (
        tuple(str(r) for r in raw_req) if isinstance(raw_req, list) else ()
    )
    allowed = _allowed_action_names(spec, actions)
    branches = [
        _branch_for_single_action(
            base_props, base_required, actions, name, actions.actions[name]
        )
        for name in allowed
    ]
    disc = dict(base_props.get(actions.field, {"type": "string"}))
    disc.pop("enum", None)
    disc["enum"] = list(allowed)
    top_props: dict[str, Any] = {actions.field: disc}
    if actions.nested_field and actions.nested_field in base_props:
        top_props[actions.nested_field] = dict(base_props[actions.nested_field])
    out: dict[str, Any] = {
        "type": "object",
        "properties": top_props,
        "oneOf": branches,
    }
    desc = base.get("description")
    if isinstance(desc, str) and desc.strip():
        out["description"] = desc
    return out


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


def _common_missing(
    spec: ToolSpec, actions: ActionSchema, args: Mapping[str, Any]
) -> list[FieldEntry]:
    return [
        (name, dict(_branch_props_lookup(spec, name)))
        for name in _common_top_required(spec, actions)
        if name not in args
    ]


def _action_required_missing(
    spec: ToolSpec,
    actions: ActionSchema,
    action_spec: ActionSpec,
    raw_action: str,
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    target = _target_args(actions, action_spec, args)
    branch = _branch_for_action(spec, actions, raw_action)
    bprops = branch.get("properties", {}) if branch is not None else {}
    missing: list[FieldEntry] = []
    for name in action_spec.required:
        if name in target:
            continue
        prop = action_spec.properties.get(name) or bprops.get(name) or {}
        missing.append(
            (name, dict(prop) if isinstance(prop, Mapping) else {})
        )
    return missing


def _missing_for_action_tool(
    spec: ToolSpec,
    actions: ActionSchema,
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    top_props = spec.parameters.get("properties", {})
    missing: list[FieldEntry] = []
    allowed = _allowed_action_names(spec, actions)
    if actions.field not in args:
        disc_prop = dict(top_props.get(actions.field, {}))
        if isinstance(disc_prop.get("enum"), list):
            disc_prop["enum"] = list(allowed)
        missing.append((actions.field, disc_prop))
    missing.extend(_common_missing(spec, actions, args))
    raw_action = args.get(actions.field)
    if not isinstance(raw_action, str) or raw_action not in allowed:
        return missing
    action_spec = actions.actions[raw_action]
    if (
        actions.nested_field
        and actions.nested_field not in args
        and action_spec.required
    ):
        nested_prop = top_props.get(actions.nested_field, {})
        nested_dict = (
            dict(nested_prop) if isinstance(nested_prop, Mapping) else {}
        )
        missing.append((actions.nested_field, nested_dict))
        return missing
    missing.extend(
        _action_required_missing(spec, actions, action_spec, raw_action, args)
    )
    return missing


def _missing_required(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    if actions is not None:
        return _missing_for_action_tool(spec, actions, args)
    top_props = spec.parameters.get("properties", {})
    top_req = spec.parameters.get("required", ())
    return [
        (name, dict(top_props.get(name, {})))
        for name in top_req
        if name not in args
    ]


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


def missing_required_issue_message(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> str:
    """Render a single-line structured missing-required error, or ''."""
    missing = _missing_required(spec, actions, args)
    if not missing:
        return ""
    names = ", ".join(name for name, _ in missing)
    return tool_error(
        "MISSING_REQUIRED",
        f"缺少必填字段 ({spec.name}): {names}",
        hint="请补充必填字段后重试；可先传 refer='*' 查看参数说明",
    )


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


def _hint_unfilled(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> list[FieldEntry]:
    _, action_spec = _selected_action(actions, args)
    if (
        actions is not None
        and action_spec is not None
        and not actions.nested_field
    ):
        return _filter_unfilled(
            action_spec.properties, action_spec.required, args
        )
    merged = _top_optional_props(spec, actions)
    if actions is None or action_spec is None:
        return _filter_unfilled(merged, (), args)
    target = _target_args(actions, action_spec, args)
    for name, prop in action_spec.properties.items():
        merged.setdefault(name, prop)
    return _filter_unfilled(merged, action_spec.required, target)


def optional_hint(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
) -> str:
    """Render the unfilled optional-parameter hint for the selected action."""
    unfilled = _hint_unfilled(spec, actions, args)
    if not unfilled:
        return ""
    lines = _field_lines(
        dict(unfilled), (), only=[name for name, _ in unfilled]
    )
    return "[未填的可选参数（本次未传，可按需使用）]\n" + "\n".join(lines)


def _action_visible_props(
    spec: ToolSpec,
    actions: ActionSchema,
    action_name: str,
    action_spec: ActionSpec,
) -> dict[str, Any]:
    props = dict(action_spec.properties)
    branch = _branch_for_action(spec, actions, action_name)
    bprops = (
        branch.get("properties", {})
        if branch is not None and isinstance(branch.get("properties"), Mapping)
        else {}
    )
    common = _common_top_required(spec, actions)
    for name in (*common, *action_spec.required):
        if name not in props and name in bprops:
            props[name] = dict(bprops[name])
    return props


def _render_one_action(
    spec: ToolSpec, actions: ActionSchema, wanted: str
) -> str:
    chosen = actions.actions.get(wanted)
    if chosen is None:
        known = ", ".join(sorted(actions.actions))
        return f"未知动作 '{wanted}'。{spec.name} 支持的 {actions.field}: {known}"
    props = _action_visible_props(spec, actions, wanted, chosen)
    required = (*chosen.required, *_common_top_required(spec, actions))
    lines = _field_lines(props, required)
    body = "\n".join(lines) or "- （无需额外参数）"
    return f"{spec.name} ({actions.field}='{wanted}') 字段:\n{body}"


def _render_action_sections(
    spec: ToolSpec, actions: ActionSchema
) -> list[str]:
    common = _common_top_required(spec, actions)
    lines: list[str] = []
    for action_name, action_spec in actions.actions.items():
        lines.append(f"[{actions.field}='{action_name}']")
        visible = _action_visible_props(spec, actions, action_name, action_spec)
        required = (*action_spec.required, *common)
        lines.extend(_field_lines(visible, required) or ["- （无需额外参数）"])
    return lines


def render_schema(
    spec: ToolSpec, actions: ActionSchema | None, refer: str | None
) -> str:
    """Render the full parameter guide or a single requested action guide."""
    wanted = (refer or "").strip()
    if actions is not None and wanted and wanted != "*":
        return _render_one_action(spec, actions, wanted)
    props = spec.parameters.get("properties", {})
    raw_req = spec.parameters.get("required", ())
    req: Iterable[str] = (
        raw_req if raw_req or actions is None else (actions.field,)
    )
    lines = [f"{spec.name} 字段说明:"]
    lines.extend(_field_lines(props, req) or ["- （无固定顶层字段）"])
    if actions is not None:
        lines.extend(_render_action_sections(spec, actions))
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


def _first_schema_error_message(
    spec: ToolSpec, schema: Mapping[str, Any], args: Mapping[str, Any]
) -> str:
    validator = _validator_for(schema)
    errors = sorted(validator.iter_errors(args), key=lambda e: list(e.path))
    if not errors:
        return ""
    first = errors[0]
    path = ".".join(str(p) for p in first.path) or "$"
    return tool_error(
        "SCHEMA_VALIDATION",
        f"参数校验失败 ({spec.name}.{path}): {first.message}",
        hint="请按参数说明修正类型/取值后重试",
    )


def _validate_oneof_types(
    spec: ToolSpec, actions: ActionSchema, args: Mapping[str, Any]
) -> str:
    allowed = _allowed_action_names(spec, actions)
    field = actions.field
    if field not in args:
        return ""
    raw_action = args.get(field)
    if not isinstance(raw_action, str) or raw_action not in allowed:
        return tool_error(
            "SCHEMA_VALIDATION",
            f"参数校验失败 ({spec.name}.{field}): 未知动作 {raw_action!r}，"
            f"合法取值 {list(allowed)}",
            hint=f"请填写 {field} 为合法动作并只传该动作参数",
        )
    branch = _branch_for_action(spec, actions, raw_action)
    if branch is None:
        return ""
    bprops = branch.get("properties")
    if not isinstance(bprops, Mapping):
        return ""
    extras = [str(key) for key in args if key not in bprops]
    if extras:
        extra = extras[0]
        valid = ", ".join(sorted(str(k) for k in bprops))
        return tool_error(
            "SCHEMA_VALIDATION",
            f"参数校验失败 ({spec.name}.{extra}): 参数 '{extra}' 不适用于 "
            f"{field}='{raw_action}'（该动作合法参数: {valid}）",
            hint=f"请仅传 {field}='{raw_action}' 允许的参数；"
            f"如需其他动作请修改 {field}",
        )
    return _first_schema_error_message(spec, branch, args)


def validate_types(
    spec: ToolSpec, actions: ActionSchema | None, args: Mapping[str, Any]
) -> str:
    """Validate top-level and selected-action types; return '' when valid."""
    if actions is not None and _oneof_branches(spec):
        return _validate_oneof_types(spec, actions, args)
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
    return tool_error(
        "SCHEMA_VALIDATION",
        f"参数校验失败 ({spec.name}.{path}): {first.message}",
        hint="请按参数说明修正类型/取值后重试",
    )


def action_schema_issues(
    spec: ToolSpec, actions: ActionSchema | None, args: Mapping[str, Any]
) -> list[str]:
    """Unified parameter contract check for action tools across all modes."""
    if actions is None:
        return []
    missing = missing_required_issue_message(spec, actions, args)
    if missing:
        return [missing]
    type_error = validate_types(spec, actions, args)
    return [type_error] if type_error else []


def narrow_oneof_branches(
    params: dict[str, Any], field: str, allowed: Iterable[str]
) -> None:
    """Restrict a discriminator enum and its ``oneOf`` branches in place."""
    allowed_set = set(allowed)
    props = params.get("properties")
    if isinstance(props, dict):
        disc = props.get(field)
        if isinstance(disc, dict) and isinstance(disc.get("enum"), list):
            props[field] = {
                **disc,
                "enum": [a for a in disc["enum"] if a in allowed_set],
            }
    oneof = params.get("oneOf")
    if not isinstance(oneof, list):
        return
    params["oneOf"] = [
        branch
        for branch in oneof
        if _branch_const(branch, field) in allowed_set
    ]


def _branch_const(branch: object, field: str) -> str:
    if not isinstance(branch, Mapping):
        return ""
    bprops = branch.get("properties")
    if not isinstance(bprops, Mapping):
        return ""
    disc = bprops.get(field)
    if not isinstance(disc, Mapping):
        return ""
    return str(disc.get("const", ""))
