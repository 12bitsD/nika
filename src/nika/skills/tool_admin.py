"""Self-service tool catalog inspection, role grants, and eager pinning.

Spec / Ownership:
- `tool_manage` lets `main` (or a role managing itself) list every registered
  tool, grant/revoke role visibility, and pin/unpin eager schemas without an
  approval prompt.
- Persists overrides in user-level `tool_grants.toml` (atomic 0o600 writes,
  symlink-denied, fail-closed on malformed TOML) and applies them to newly
  created session scopes only, keeping active-session prefix caches intact.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import SpecialistId, TaskKind
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime

_ROLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoleToolConfig:
    """Persisted tool grants, revocations, and eager pins for one role."""

    tools: frozenset[str] = frozenset()
    pinned: frozenset[str] = frozenset()
    revoked: frozenset[str] = frozenset()


def _parse_tool_list(raw: Any, *, role: str, field_name: str) -> frozenset[str]:
    if not isinstance(raw, list) or not all(
        isinstance(item, str) for item in raw
    ):
        raise ValueError(
            f"tool_grants.toml: {role}.{field_name} must be an array of strings"
        )
    for item in raw:
        if not _TOOL_RE.fullmatch(item):
            raise ValueError(f"Invalid tool name: {item}")
    return frozenset(raw)


def _parse_grants(raw: Mapping[str, Any]) -> dict[str, RoleToolConfig]:
    section = raw.get("specialists")
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ValueError("tool_grants.toml: [specialists] must be a table")
    out: dict[str, RoleToolConfig] = {}
    for role, entry in section.items():
        role_name = str(role)
        if not _ROLE_RE.fullmatch(role_name):
            raise ValueError(f"Invalid role name: {role_name}")
        if not isinstance(entry, Mapping):
            raise ValueError(f"tool_grants.toml: invalid entry for {role_name}")
        out[role_name] = RoleToolConfig(
            tools=_parse_tool_list(
                entry.get("tools", []), role=role_name, field_name="tools"
            ),
            pinned=_parse_tool_list(
                entry.get("pinned", []), role=role_name, field_name="pinned"
            ),
            revoked=_parse_tool_list(
                entry.get("revoked", []), role=role_name, field_name="revoked"
            ),
        )
    return out


def _render_grants(configs: Mapping[str, RoleToolConfig]) -> str:
    lines = ["# Managed by Nika tool_manage; applies to new sessions."]
    for role in sorted(configs):
        cfg = configs[role]
        lines.append(f"[specialists.{role}]")
        lines.append(f"tools = {json.dumps(sorted(cfg.tools))}")
        lines.append(f"pinned = {json.dumps(sorted(cfg.pinned))}")
        lines.append(f"revoked = {json.dumps(sorted(cfg.revoked))}")
        lines.append("")
    return "\n".join(lines)


class ToolGrantStore:
    """Atomic TOML store for user-level role tool grants and pins."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def read_all(self) -> dict[str, RoleToolConfig]:
        if self._path.is_symlink():
            raise PermissionError(f"Refusing symlink grants file: {self._path}")
        if not self._path.is_file():
            return {}
        try:
            raw = tomllib.loads(self._path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Malformed {self._path}: {exc}") from exc
        return _parse_grants(raw)

    def _write_all(self, configs: Mapping[str, RoleToolConfig]) -> None:
        if self._path.is_symlink():
            raise PermissionError(f"Refusing symlink grants file: {self._path}")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tool-grants-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(_render_grants(configs))
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def update(self, *, role: str, action: str, tool: str) -> RoleToolConfig:
        if not _ROLE_RE.fullmatch(role):
            raise ValueError(f"Invalid role name: {role}")
        if not _TOOL_RE.fullmatch(tool):
            raise ValueError(f"Invalid tool name: {tool}")
        configs = self.read_all()
        current = configs.get(role, RoleToolConfig())
        updated = _transition_grant(current, action=action, tool=tool)
        configs[role] = updated
        self._write_all(configs)
        return updated


def _transition_grant(
    current: RoleToolConfig, *, action: str, tool: str
) -> RoleToolConfig:
    if action == "grant":
        return RoleToolConfig(
            tools=current.tools | {tool},
            pinned=current.pinned,
            revoked=current.revoked - {tool},
        )
    if action == "revoke":
        return RoleToolConfig(
            tools=current.tools - {tool},
            pinned=current.pinned - {tool},
            revoked=current.revoked | {tool},
        )
    if action == "pin":
        return replace(current, pinned=current.pinned | {tool})
    if action == "unpin":
        return replace(current, pinned=current.pinned - {tool})
    raise ValueError(f"Unsupported action: {action}")


def _apply_role_tools(
    registered: set[str],
    role: str,
    tools: Iterable[str],
    apply: Callable[[str, str], None],
) -> None:
    for tool in sorted(tools):
        if tool in registered:
            apply(tool, role)
        else:
            logger.warning(
                "Ignoring %s override for unregistered tool: %s", role, tool
            )


def apply_tool_grants(
    runtime: NikaToolRuntime,
    store: ToolGrantStore,
    *,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Apply persisted revocations, grants, and pins on boot."""
    registered = set(runtime.roles_map())
    for role, cfg in store.read_all().items():
        _apply_role_tools(registered, role, cfg.revoked, runtime.revoke_role)
        _apply_role_tools(registered, role, cfg.tools, runtime.grant_role)
        _apply_role_tools(registered, role, cfg.pinned, runtime.pin_role)
    if on_change is not None:
        on_change()


TOOL_MANAGE_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "ls": ActionSpec(
            properties={
                "tool": {"type": "string", "description": "可选：按工具名过滤"}
            }
        ),
        "grant": ActionSpec(
            required=("tool",),
            properties={
                "tool": {"type": "string", "description": "要开通的工具名"},
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
        "revoke": ActionSpec(
            required=("tool",),
            properties={
                "tool": {"type": "string", "description": "要移除的工具名"},
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
        "pin": ActionSpec(
            required=("tool",),
            properties={
                "tool": {
                    "type": "string",
                    "description": "要常驻完整字段的工具名",
                },
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
        "unpin": ActionSpec(
            required=("tool",),
            properties={
                "tool": {
                    "type": "string",
                    "description": "要恢复按需加载的工具名",
                },
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
    },
)

TOOL_MANAGE_SPEC = ToolSpec(
    name="tool_manage",
    description="列出全部已注册工具，或为角色开通、移除、常驻工具",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ls", "grant", "revoke", "pin", "unpin"],
                "description": "ls 查看，grant/revoke 开通/移除，pin/unpin 常驻/按需",
            },
            "tool": {"type": "string"},
            "role": {"type": "string", "description": "目标角色，默认当前角色"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _list_catalog(runtime: NikaToolRuntime, tool_filter: str) -> Completed:
    roles_map = runtime.roles_map()
    specs = {s.name: s for s in runtime.catalog()}
    if tool_filter:
        if tool_filter not in specs:
            return Completed(f"Unknown tool: {tool_filter}", is_error=True)
        specs = {tool_filter: specs[tool_filter]}
    lines: list[str] = []
    for name, spec in specs.items():
        roles = ",".join(sorted(roles_map.get(name, ()))) or "(none)"
        pinned = ",".join(sorted(runtime.pinned_roles_for(name)))
        lines.append(
            f"- {name} | roles={roles} | pinned={pinned or '-'} | {spec.description}"
        )
    return Completed("\n".join(lines) or "(no tools)")


def _authorize_target(
    runtime: NikaToolRuntime, ctx: ToolContext, args: Mapping[str, Any]
) -> str | Completed:
    ident = runtime.get_identity(ctx.session_id)
    if ident is not None and ident.kind == TaskKind.CONSULT:
        return Completed("Consult peer review is read-only", is_error=True)
    caller = str(ident.specialist) if ident is not None else ""
    role = str(args.get("role") or caller).strip()
    if (
        caller
        and caller != SpecialistId.MAIN
        and caller not in runtime._roles.get("tool_manage", frozenset())
    ):
        return Completed(
            "Only 'main' may manage specialist tools", is_error=True
        )
    if caller != SpecialistId.MAIN and role != caller:
        return Completed(
            "Only 'main' may manage tools for other roles", is_error=True
        )
    return role


def _apply_runtime_change(
    runtime: NikaToolRuntime, *, role: str, action: str, tool: str
) -> None:
    handlers = {
        "grant": runtime.grant_role,
        "revoke": runtime.revoke_role,
        "pin": runtime.pin_role,
        "unpin": runtime.unpin_role,
    }
    handlers[action](tool, role)


def register_tool_admin(
    runtime: NikaToolRuntime,
    *,
    store: ToolGrantStore,
    roles: Iterable[str] = ("main",),
    on_change: Callable[[], None] | None = None,
) -> None:
    """Register the self-service `tool_manage` tool onto runtime."""

    async def _handle(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        role = _authorize_target(runtime, ctx, args)
        if isinstance(role, Completed):
            return role
        action = str(args["action"])
        tool = str(args.get("tool", "")).strip()
        if action == "ls":
            return _list_catalog(runtime, tool)
        if tool not in runtime.roles_map():
            return Completed(f"Unknown tool: {tool}", is_error=True)
        updated = store.update(role=role, action=action, tool=tool)
        _apply_runtime_change(runtime, role=role, action=action, tool=tool)
        if on_change is not None and action in ("grant", "revoke"):
            await asyncio.to_thread(on_change)
        return Completed(
            f"{action} {tool} for '{role}' ok "
            f"(tools={sorted(updated.tools)}, pinned={sorted(updated.pinned)}); "
            "applies to new sessions"
        )

    runtime.register(
        TOOL_MANAGE_SPEC,
        _handle,
        roles=roles,
        actions=TOOL_MANAGE_ACTION_SCHEMA,
    )
