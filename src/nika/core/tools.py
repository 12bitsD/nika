"""Tool runtime, session-scoped allowlists, and single-entry schema airlock.

Spec / Ownership:
- Owns tool registration, dynamic ToolSpec refinement, per-session identity &
  allowlist scoping, and session-scoped receipts/lock flags.
- Single schema airlock: both AgentLoop and invoke_direct pass through
  `validate()`, so handlers trust JSON Schema types/enums and enforce only
  module-owned semantic invariants.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import jsonschema
from nextloop import (
    Completed,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolRegistry,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)
from nextloop.execute.tools import ToolHandler, validate_calls

from nika.contracts import (
    CONSULT_FORBIDDEN_TOOLS,
    CONSULT_GUARDED_TOOLS,
    SessionIdentity,
    TaskKind,
)
from nika.tool_compact import (
    DEFAULT_CORE_PINNED,
    CompactToolRuntime,
    select_disclosure_strategy,
)

from .tool_actions import (
    ActionSchema,
    action_schema_issues,
    build_oneof_parameters,
)
from .tool_disclosure import DisclosureToolRuntime
from .write_journal import FileWriteJournal

SpecRefiner = Callable[[ToolSpec, Mapping[str, Any]], ToolSpec]
PreToolHook = Callable[
    [str, Mapping[str, Any], str, str], Awaitable[tuple[bool, str]]
]
PostToolHook = Callable[[Mapping[str, Any]], Awaitable[str]]
TurnEndHook = Callable[[Mapping[str, Any]], Awaitable[None]]

logger = logging.getLogger(__name__)

_PRE_TOOL_HOOK_ACTIVE: ContextVar[bool] = ContextVar(
    "nika_pre_tool_hook_active", default=False
)
_POST_TOOL_HOOK_ACTIVE: ContextVar[bool] = ContextVar(
    "nika_post_tool_hook_active", default=False
)
_POST_TOOL_DEFAULT_TOOLS = frozenset({"write", "edit", "bash"})
_POST_TOOL_OUTPUT_LIMIT = 2000
WIKI_GIT_LOCK = "wiki_git_lock"
_CONSULT_ORCHESTRATION_TOOLS = frozenset({"consult_peer", "report_task"})
_CHECKED_SCHEMAS_BY_ID: dict[int, Mapping[str, Any]] = {}
_CHECKED_SCHEMAS_JSON: set[str] = set()


def _check_tool_schema(schema: Mapping[str, Any]) -> None:
    cached = _CHECKED_SCHEMAS_BY_ID.get(id(schema))
    if cached is schema:
        return
    try:
        serialized = json.dumps(schema, sort_keys=True)
    except TypeError:
        jsonschema.Draft202012Validator.check_schema(schema)
        return
    if serialized not in _CHECKED_SCHEMAS_JSON:
        jsonschema.Draft202012Validator.check_schema(schema)
        if len(_CHECKED_SCHEMAS_JSON) >= 512:
            _CHECKED_SCHEMAS_JSON.clear()
        _CHECKED_SCHEMAS_JSON.add(serialized)
    if len(_CHECKED_SCHEMAS_BY_ID) >= 512:
        _CHECKED_SCHEMAS_BY_ID.clear()
    _CHECKED_SCHEMAS_BY_ID[id(schema)] = schema


def read_only_refiner(
    read_actions: Iterable[str], *, field: str = "action"
) -> SpecRefiner:
    """Downgrade read-only sub-actions of a multi-action tool to PARALLEL."""
    allowed = frozenset(read_actions)

    def _refine(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
        if str(args.get(field, "")).strip() in allowed:
            return replace(
                spec,
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.READ_ONLY,
            )
        return spec

    return _refine


class ManagedToolRuntime(ToolRuntime, Protocol):
    async def start(self) -> None: ...

    async def close(self) -> None: ...


def _consult_allowed(parent: NikaToolRuntime, spec: ToolSpec) -> bool:
    if spec.name in CONSULT_FORBIDDEN_TOOLS:
        return False
    return (
        spec.effect == ToolEffect.READ_ONLY
        or spec.name in CONSULT_GUARDED_TOOLS
        or parent.has_refiner(spec.name)
    )


def _apply_refiners(
    validated: tuple[ValidatedCall, ...],
    refiners: Mapping[str, SpecRefiner],
) -> tuple[ValidatedCall, ...]:
    """Refine validated call specs (e.g. downgrade read-only actions to PARALLEL)."""
    refined: list[ValidatedCall] = []
    for item in validated:
        fn = refiners.get(item.call.name)
        if fn is not None:
            refined.append(replace(item, spec=fn(item.spec, item.arguments)))
        else:
            refined.append(item)
    return tuple(refined)


def _consult_execution_veto(
    parent: NikaToolRuntime,
    identity: SessionIdentity,
    call: ToolCall,
    spec: ToolSpec,
    arguments: Mapping[str, Any],
) -> Completed | None:
    if identity.kind != TaskKind.CONSULT:
        return None
    refined = parent.refine_calls(
        (ValidatedCall(call=call, spec=spec, arguments=arguments),)
    )[0]
    if refined.spec.effect == ToolEffect.READ_ONLY:
        return None
    return Completed(
        f"Consult peer review is read-only; tool '{call.name}' has "
        f"effect {refined.spec.effect.value}",
        is_error=True,
    )


class ScopedToolRuntime:
    """Session-bound view of NikaToolRuntime enforcing specialist allowlists."""

    def __init__(
        self,
        parent: NikaToolRuntime,
        identity: SessionIdentity,
        allowed_tools: frozenset[str],
        *,
        visible_names: frozenset[str] | None = None,
    ) -> None:
        self._parent = parent
        self._identity = identity
        names = (
            visible_names
            if visible_names is not None
            else parent.effective_tools(identity, allowed_tools)
        )
        self._visible: dict[str, ToolSpec] = {
            spec.name: spec for spec in parent.catalog() if spec.name in names
        }

    def catalog(self) -> Sequence[ToolSpec]:
        """Return only ToolSpecs visible to this session's allowlist."""
        return tuple(self._visible.values())

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        """Validate calls against the scoped catalog and apply dynamic refiners."""
        validated, issues = validate_calls(calls, self._visible)
        unified = self._parent.unify_action_issues(validated, issues)
        return self._parent.refine_calls(validated), unified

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
        """Guard session identity and allowlist before delegating to parent."""
        if session_id != self._identity.session_id:
            return Completed(
                f"Session identity mismatch: expected {self._identity.session_id}",
                is_error=True,
            )
        spec = self._visible.get(call.name)
        if spec is None:
            spec = next(
                (
                    candidate
                    for candidate in self._parent.catalog()
                    if candidate.name == call.name
                ),
                None,
            )
        if spec is not None and spec.name not in _CONSULT_ORCHESTRATION_TOOLS:
            veto = _consult_execution_veto(
                self._parent, self._identity, call, spec, arguments
            )
            if veto is not None:
                return veto
        if spec is None or call.name not in self._visible:
            return Completed(
                f"Tool '{call.name}' is not permitted for {self._identity.specialist}",
                is_error=True,
            )
        return await self._parent.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )


class NikaToolRuntime:
    """Shared tools plus per-session identity, receipts, locks, and approvals."""

    def __init__(self) -> None:
        self._registry = ToolRegistry()
        self._refiners: dict[str, SpecRefiner] = {}
        self._actions: dict[str, ActionSchema] = {}
        self._spec_by_name: dict[str, ToolSpec] = {}
        self._sessions: dict[str, SessionIdentity] = {}
        self._wiki_receipts: dict[str, list[str]] = {}
        self._cloud_locked: set[str] = set()
        self._approvals: dict[str, dict[str, int]] = {}
        self._unconsumed_task_grants: dict[str, list[str]] = {}
        self._roles: dict[str, frozenset[str]] = {}
        self._revoked: dict[str, set[str]] = {}
        self._pinned: dict[str, set[str]] = {}
        self._disclosure_hints: dict[str, set[tuple[str, str]]] = {}
        self._session_scopes: dict[
            str, tuple[frozenset[str], frozenset[str]]
        ] = {}
        self._session_strategies: dict[str, str] = {}
        self._pre_tool_hook: PreToolHook | None = None
        self._post_tool_hook: PostToolHook | None = None
        self._turn_end_hook: TurnEndHook | None = None
        self._guard_hooks: list[PreToolHook] = []
        self.plan_taint_for_task: Callable[[str], bool] | None = None
        self.plan_ledger: Any | None = None
        self.watch_runner: Any | None = None
        self.watch_ledger: Any | None = None
        self.workspace_mount: Any | None = None
        self.worktree_manager: Any | None = None
        self.session_worktree: Any = None
        self.device_link: Any | None = None
        self._btw_guard_registered: bool = False
        self._bash_guard_registered: bool = False
        self._session_successors: dict[str, NikaToolRuntime] = {}
        self._task_routes: dict[str, tuple[str | None, str | None]] = {}
        self.write_journal = FileWriteJournal()

    def bind_task_route(
        self, task_id: str, *, workspace: str | None, device: str | None
    ) -> None:
        """Cache the persisted (workspace, device) for one live task."""
        if not task_id:
            return
        self._task_routes[task_id] = (workspace, device)

    def task_route(self, task_id: str) -> tuple[str | None, str | None] | None:
        return self._task_routes.get(task_id) if task_id else None

    def clear_task_route(self, task_id: str) -> None:
        self._task_routes.pop(task_id, None)

    def drop_task_route(self, task_id: str) -> None:
        self._task_routes.pop(task_id, None)

    def set_pre_tool_hook(self, hook: PreToolHook | None) -> None:
        """Attach an async pre_tool_use hook (returns (allowed, reason))."""
        self._pre_tool_hook = hook

    def set_post_tool_hook(self, hook: PostToolHook | None) -> None:
        """Attach an async post_tool_use hook returning feedback text."""
        self._post_tool_hook = hook

    def set_turn_end_hook(self, hook: TurnEndHook | None) -> None:
        """Attach an async turn_end lifecycle hook."""
        self._turn_end_hook = hook

    async def run_turn_end_hook(self, payload: Mapping[str, Any]) -> None:
        """Invoke the configured turn_end hook without blocking turn settle."""
        if self._turn_end_hook is None:
            return
        try:
            await self._turn_end_hook(payload)
        except Exception as exc:
            logger.warning("turn_end hook failed: %s", exc)

    def add_guard_hook(self, hook: PreToolHook) -> None:
        """Register a built-in guard evaluated before the extension hook."""
        self._guard_hooks.append(hook)

    def register(
        self,
        spec: ToolSpec,
        handler: ToolHandler,
        *,
        refiner: SpecRefiner | None = None,
        roles: Iterable[str] = (),
        actions: ActionSchema | None = None,
    ) -> None:
        """Register a tool handler with optional refiner, roles, and actions."""
        registered = spec
        if actions is not None and "oneOf" not in spec.parameters:
            registered = replace(
                spec, parameters=build_oneof_parameters(spec, actions)
            )
        _check_tool_schema(registered.parameters)
        self._registry.register(registered, handler)
        self._spec_by_name[registered.name] = registered
        if refiner is not None:
            self._refiners[spec.name] = refiner
        if actions is not None:
            self._actions[spec.name] = actions
        self._roles[spec.name] = frozenset(
            str(r).strip() for r in roles if str(r).strip()
        )

    def action_schemas(self) -> Mapping[str, ActionSchema]:
        """Return registered multi-action parameter contracts per tool name."""
        return MappingProxyType(dict(self._actions))

    def roles_map(self) -> Mapping[str, frozenset[str]]:
        """Return registered role grants per tool name."""
        return MappingProxyType(dict(self._roles))

    def _validate_role_tool(self, tool_name: str, role: str) -> str:
        cleaned = role.strip()
        if not cleaned:
            raise ValueError("role must be non-empty")
        if tool_name not in self._roles:
            raise KeyError(f"Unknown tool: {tool_name}")
        return cleaned

    def grant_role(self, tool_name: str, role: str) -> None:
        """Grant a registered tool to a role for newly created scopes."""
        cleaned = self._validate_role_tool(tool_name, role)
        self._revoked.get(tool_name, set()).discard(cleaned)
        self._roles[tool_name] = self._roles[tool_name] | {cleaned}

    def revoke_role(self, tool_name: str, role: str) -> None:
        """Explicitly revoke a tool from a role, overriding pack defaults."""
        cleaned = self._validate_role_tool(tool_name, role)
        self._roles[tool_name] = self._roles[tool_name] - {cleaned}
        self._revoked.setdefault(tool_name, set()).add(cleaned)
        self.unpin_role(tool_name, cleaned)

    def effective_tools(
        self, identity: SessionIdentity, allowed_tools: frozenset[str]
    ) -> frozenset[str]:
        """Compute visible tool names honoring consult and revoke guards."""
        role_key = str(identity.specialist)
        is_consult = identity.kind == TaskKind.CONSULT
        return frozenset(
            spec.name
            for spec in self.catalog()
            if (not is_consult or _consult_allowed(self, spec))
            and role_key not in self._revoked.get(spec.name, set())
            and (
                spec.name in allowed_tools
                or role_key in self._roles.get(spec.name, frozenset())
            )
        )

    def pin_role(self, tool_name: str, role: str) -> None:
        """Keep a tool's full parameter schema eager for a role."""
        cleaned = self._validate_role_tool(tool_name, role)
        self._pinned.setdefault(tool_name, set()).add(cleaned)

    def unpin_role(self, tool_name: str, role: str) -> None:
        """Return a tool to on-demand schema loading for a role."""
        roles = self._pinned.get(tool_name)
        if roles is not None:
            roles.discard(role.strip())

    def pinned_for(self, role: str) -> frozenset[str]:
        """Return tool names pinned as eager for one role."""
        return frozenset(
            name for name, roles in self._pinned.items() if role in roles
        )

    def pinned_roles_for(self, tool_name: str) -> frozenset[str]:
        """Return role names that have pinned tool_name as eager."""
        return frozenset(self._pinned.get(tool_name, ()))

    def disclosure_hints(self) -> dict[str, set[tuple[str, str]]]:
        """Return shared per-session optional-parameter hint dedup state."""
        return self._disclosure_hints

    def _target_for(self, session_id: str) -> NikaToolRuntime:
        cur = self
        nxt = cur._session_successors.get(session_id)
        while nxt is not None:
            cur = nxt
            nxt = cur._session_successors.get(session_id)
        return cur

    def release_session_state(self, session_id: str) -> None:
        """Drop frozen tool snapshot and hint state when a session closes."""
        target = self._target_for(session_id)
        target._disclosure_hints.pop(session_id, None)
        target._session_scopes.pop(session_id, None)
        target._session_strategies.pop(session_id, None)

    def resolve_session_strategy(
        self, session_id: str, specs: Sequence[ToolSpec], mode: str | bool
    ) -> str:
        """Freeze the disclosure strategy for a session on first use."""
        target = self._target_for(session_id)
        existing = target._session_strategies.get(session_id)
        if existing is not None:
            return existing
        strategy = select_disclosure_strategy(specs, mode)
        target._session_strategies[session_id] = strategy
        return strategy

    def present_for_session(
        self, inner: ToolRuntime, identity: SessionIdentity, mode: str | bool
    ) -> ToolRuntime:
        """Wrap a session-scoped runtime with its frozen presentation strategy."""
        target = self._target_for(identity.session_id)
        strategy = target.resolve_session_strategy(
            identity.session_id, inner.catalog(), mode
        )
        if strategy == "compact":
            return CompactToolRuntime(inner, refine=target.refine_calls)
        if strategy == "pinned_disclosure":
            return DisclosureToolRuntime(
                inner,
                pinned=DEFAULT_CORE_PINNED
                | target.pinned_for_session(identity),
                action_schemas=target._actions,
                hinted=target._disclosure_hints,
                refine=target.refine_calls,
            )
        return inner

    def pinned_for_session(self, identity: SessionIdentity) -> frozenset[str]:
        """Return the frozen eager-pin set for an existing or new session."""
        target = self._target_for(identity.session_id)
        existing = target._session_scopes.get(identity.session_id)
        if existing is not None:
            return existing[1]
        forbidden = (
            CONSULT_FORBIDDEN_TOOLS
            if identity.kind == TaskKind.CONSULT
            else frozenset()
        )
        return target.pinned_for(str(identity.specialist)) - forbidden

    def refine_calls(
        self, validated: tuple[ValidatedCall, ...]
    ) -> tuple[ValidatedCall, ...]:
        """Apply registered dynamic refiners to already-validated calls."""
        return _apply_refiners(validated, self._refiners)

    def has_refiner(self, name: str) -> bool:
        """Return whether a native tool has argument-dependent effects."""
        return name in self._refiners

    def catalog(self) -> Sequence[ToolSpec]:
        """Return all registered ToolSpecs."""
        return self._registry.catalog()

    def unify_action_issues(
        self,
        validated: Sequence[ValidatedCall],
        issues: Sequence[ValidationIssue],
    ) -> tuple[ValidationIssue, ...]:
        """Replace raw schema issues for action tools with unified messages."""
        messages: dict[str, tuple[str, list[str]]] = {}
        for item in validated:
            actions = self._actions.get(item.spec.name)
            if actions is None:
                continue
            full = self._spec_by_name.get(item.spec.name, item.spec)
            found = action_schema_issues(full, actions, item.arguments)
            if found:
                messages[item.call.call_id] = (item.call.name, found)
        if not messages:
            return tuple(issues)
        out: list[ValidationIssue] = []
        emitted: set[str] = set()
        for issue in issues:
            entry = messages.get(issue.call_id)
            if entry is None:
                out.append(issue)
                continue
            if issue.call_id in emitted:
                continue
            name, found = entry
            out.extend(
                ValidationIssue(issue.call_id, name, msg) for msg in found
            )
            emitted.add(issue.call_id)
        for cid, (name, found) in messages.items():
            if cid in emitted:
                continue
            out.extend(ValidationIssue(cid, name, msg) for msg in found)
        return tuple(out)

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        """Run JSON Schema validation via nextloop and apply dynamic refiners."""
        validated, issues = self._registry.validate(calls)
        unified = self.unify_action_issues(validated, issues)
        return self.refine_calls(validated), unified

    def action_guard_error(
        self, call: ToolCall, arguments: Mapping[str, Any]
    ) -> Completed | None:
        """Fail closed on invalid action-tool arguments across all modes."""
        actions = self._actions.get(call.name)
        if actions is None:
            return None
        spec = self._spec_by_name.get(call.name)
        if spec is None:
            return None
        found = action_schema_issues(spec, actions, arguments)
        if not found:
            return None
        return Completed("; ".join(found), is_error=True)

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
        """Execute a validated tool call; unhandled exceptions become error Completed."""
        guard = self.action_guard_error(call, arguments)
        if guard is not None:
            return guard
        if not _PRE_TOOL_HOOK_ACTIVE.get():
            veto = await self.run_pre_tool_hook(call, arguments, session_id)
            if veto is not None:
                return veto
        outcome = await self._registry.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )
        if isinstance(outcome, Completed):
            return await self._apply_post_tool_hook(
                call.name, arguments, outcome
            )
        return outcome

    def _hook_roots(self) -> tuple[Path, ...]:
        mount = self.workspace_mount
        roots = tuple(getattr(mount, "roots", ()) or ())
        scratch = tuple(getattr(mount, "scratch_roots", ()) or ())
        return tuple(r.expanduser().resolve() for r in (*roots, *scratch))

    def _resolve_hook_cwd(
        self, tool_name: str, arguments: Mapping[str, Any]
    ) -> str:
        raw_cwd = str(arguments.get("cwd") or "").strip()
        roots = self._hook_roots()
        if tool_name == "bash":
            if raw_cwd:
                return raw_cwd
            return str(roots[0]) if roots else os.getcwd()
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return raw_cwd or (str(roots[0]) if roots else os.getcwd())
        target = Path(raw_path).expanduser()
        base = roots[0] if roots else Path(os.getcwd())
        resolved = (
            target.resolve()
            if target.is_absolute()
            else (base / target).resolve()
        )
        matching = [r for r in roots if resolved == r or r in resolved.parents]
        if matching:
            return str(max(matching, key=lambda r: len(r.parts)))
        return str(resolved.parent)

    async def _apply_post_tool_hook(
        self, tool_name: str, arguments: Mapping[str, Any], outcome: Completed
    ) -> Completed:
        if (
            self._post_tool_hook is None
            or tool_name not in _POST_TOOL_DEFAULT_TOOLS
            or _POST_TOOL_HOOK_ACTIVE.get()
        ):
            return outcome
        payload = {
            "tool": tool_name,
            "arguments": dict(arguments),
            "is_error": outcome.is_error,
            "cwd": self._resolve_hook_cwd(tool_name, arguments),
            "output": outcome.content[:_POST_TOOL_OUTPUT_LIMIT],
        }
        token = _POST_TOOL_HOOK_ACTIVE.set(True)
        try:
            feedback = await self._post_tool_hook(payload)
        except Exception as exc:
            logger.warning(
                "post_tool_use hook failed for %s: %s", tool_name, exc
            )
            return outcome
        finally:
            _POST_TOOL_HOOK_ACTIVE.reset(token)
        feedback = feedback.strip()
        if not feedback:
            return outcome
        return replace(
            outcome, content=f"{outcome.content}\n\n[post_tool_use] {feedback}"
        )

    async def run_pre_tool_hook(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        session_id: str,
    ) -> Completed | None:
        """Run built-in guard hooks first, then the configured extension hook."""
        ident = self.get_identity(session_id)
        spec_name = str(ident.specialist) if ident is not None else ""
        for guard in self._guard_hooks:
            allowed, reason = await guard(
                call.name, arguments, session_id, spec_name
            )
            if not allowed:
                return Completed(
                    f"[HOOK_VETO] {reason or 'Blocked by guard hook'}",
                    is_error=True,
                )
        if self._pre_tool_hook is None:
            return None
        allowed, reason = await self._pre_tool_hook(
            call.name, arguments, session_id, spec_name
        )
        if allowed:
            return None
        return Completed(
            f"[HOOK_VETO] {reason or 'Blocked by pre_tool_use hook'}",
            is_error=True,
        )

    def _inherit_presentation_state(
        self, previous: NikaToolRuntime, session_id: str
    ) -> None:
        scope = previous._session_scopes.pop(session_id, None)
        if scope is not None:
            self._session_scopes.setdefault(session_id, scope)
        strategy = previous._session_strategies.pop(session_id, None)
        if strategy is not None:
            self._session_strategies.setdefault(session_id, strategy)
        hints = previous._disclosure_hints.pop(session_id, None)
        if hints:
            self._disclosure_hints.setdefault(session_id, set()).update(hints)

    def handoff_sessions_from(
        self,
        previous: NikaToolRuntime,
        session_ids: Iterable[str] | None = None,
    ) -> None:
        """Move session state and forward late writes from a replaced runtime."""
        if previous is self:
            return
        self.write_journal = previous.write_journal
        if self._post_tool_hook is None:
            self._post_tool_hook = previous._post_tool_hook
        if self._turn_end_hook is None:
            self._turn_end_hook = previous._turn_end_hook
        ids = (
            set(session_ids)
            if session_ids is not None
            else set(
                previous._sessions.keys()
                | previous._approvals.keys()
                | previous._unconsumed_task_grants.keys()
                | previous._wiki_receipts.keys()
                | previous._cloud_locked
                | previous._session_scopes.keys()
                | previous._session_strategies.keys()
                | previous._disclosure_hints.keys()
            )
        )
        for session_id in ids:
            identity = previous._sessions.pop(session_id, None)
            if identity is not None and session_id not in self._sessions:
                self._sessions[session_id] = identity
            self._inherit_presentation_state(previous, session_id)
            receipts = previous._wiki_receipts.pop(session_id, [])
            if receipts:
                self._wiki_receipts[session_id] = [
                    *receipts,
                    *self._wiki_receipts.get(session_id, []),
                ]
            if session_id in previous._cloud_locked:
                self._cloud_locked.add(session_id)
                previous._cloud_locked.discard(session_id)
            grants = previous._approvals.pop(session_id, {})
            if grants:
                target = self._approvals.setdefault(session_id, {})
                for scope, uses in grants.items():
                    target[scope] = target.get(scope, 0) + uses
            pending = previous._unconsumed_task_grants.pop(session_id, [])
            if pending:
                self._unconsumed_task_grants.setdefault(session_id, []).extend(
                    pending
                )
            previous._session_successors[session_id] = self

    def bind_session(self, identity: SessionIdentity) -> None:
        """Bind a SessionIdentity for handler role/kind/depth lookups."""
        self._target_for(identity.session_id)._sessions[identity.session_id] = (
            identity
        )

    def get_identity(self, session_id: str) -> SessionIdentity | None:
        """Look up the active SessionIdentity for a running session."""
        return self._target_for(session_id)._sessions.get(session_id)

    def record_wiki_receipt(self, session_id: str, receipt: str) -> None:
        """Record a Git commit receipt to guarantee delivery attachment."""
        self._target_for(session_id)._wiki_receipts.setdefault(
            session_id, []
        ).append(receipt)

    def get_wiki_receipts(self, session_id: str) -> tuple[str, ...]:
        """Inspect recorded Wiki receipts without consuming them (retry-safe)."""
        return tuple(
            self._target_for(session_id)._wiki_receipts.get(session_id, ())
        )

    def pop_wiki_receipts(self, session_id: str) -> tuple[str, ...]:
        """Drain recorded Wiki receipts for a session after settled delivery."""
        return tuple(
            self._target_for(session_id)._wiki_receipts.pop(session_id, ())
        )

    def record_cloud_locked(self, session_id: str) -> None:
        """Mark that a Pocket 409 CLOUD_LOCKED occurred in this session."""
        self._target_for(session_id)._cloud_locked.add(session_id)

    def is_cloud_locked(self, session_id: str) -> bool:
        """Check Pocket 409 CLOUD_LOCKED flag without consuming it (retry-safe)."""
        return session_id in self._target_for(session_id)._cloud_locked

    def pop_cloud_locked(self, session_id: str) -> bool:
        """Consume and return whether this session hit Pocket 409 CLOUD_LOCKED."""
        cloud = self._target_for(session_id)._cloud_locked
        if session_id in cloud:
            cloud.discard(session_id)
            return True
        return False

    def grant_approval(
        self, session_id: str, scope: str, *, uses: int = 1
    ) -> None:
        """Grant server-side approval uses for one session and action scope."""
        normalized_scope = scope.strip()
        if not normalized_scope:
            raise ValueError("Approval scope must be non-empty")
        if uses < 1:
            raise ValueError("Approval uses must be at least 1")
        grants = self._target_for(session_id)._approvals.setdefault(
            session_id, {}
        )
        grants[normalized_scope] = grants.get(normalized_scope, 0) + uses

    def has_approval(self, session_id: str, scope: str) -> bool:
        """Check exact-scope or wildcard approval without consuming it."""
        normalized_scope = scope.strip()
        grants = self._target_for(session_id)._approvals.get(session_id, {})
        return grants.get(normalized_scope, 0) > 0 or grants.get("*", 0) > 0

    def bind_task_grant(self, session_id: str, scope: str) -> None:
        """Track one per-task grant as unconsumed until tool use/close."""
        normalized_scope = scope.strip()
        if not normalized_scope:
            return
        target = self._target_for(session_id)
        target._unconsumed_task_grants.setdefault(session_id, []).append(
            normalized_scope
        )

    def revoke_task_grant(self, session_id: str, scope: str) -> None:
        """Revoke a task grant only when it has not already been consumed."""
        normalized_scope = scope.strip()
        if not normalized_scope:
            return
        target = self._target_for(session_id)
        pending = target._unconsumed_task_grants.get(session_id)
        if not pending or normalized_scope not in pending:
            return
        pending.remove(normalized_scope)
        if not pending:
            target._unconsumed_task_grants.pop(session_id, None)
        self.revoke_approval(session_id, normalized_scope)

    def revoke_approval(
        self, session_id: str, scope: str, *, uses: int = 1
    ) -> None:
        """Revoke unconsumed exact-scope grants (never wildcard '*')."""
        normalized_scope = scope.strip()
        if not normalized_scope or uses < 1:
            return
        target = self._target_for(session_id)
        grants = target._approvals.get(session_id)
        if not grants:
            return
        remaining = grants.get(normalized_scope, 0)
        if remaining <= 0:
            return
        left = max(0, remaining - uses)
        if left == 0:
            grants.pop(normalized_scope, None)
        else:
            grants[normalized_scope] = left
        if not grants:
            target._approvals.pop(session_id, None)

    def consume_approval(self, session_id: str, scope: str) -> bool:
        """Consume one exact-scope approval use, falling back to wildcard."""
        target = self._target_for(session_id)
        normalized_scope = scope.strip()
        grants = target._approvals.get(session_id)
        if not grants:
            return False
        for candidate in (normalized_scope, "*"):
            remaining = grants.get(candidate, 0)
            if remaining < 1:
                continue
            if remaining == 1:
                grants.pop(candidate)
            else:
                grants[candidate] = remaining - 1
            if not grants:
                target._approvals.pop(session_id, None)
            pending = target._unconsumed_task_grants.get(session_id)
            if pending and candidate in pending:
                pending.remove(candidate)
                if not pending:
                    target._unconsumed_task_grants.pop(session_id, None)
            return True
        return False

    def cleanup_execution(self, session_id: str) -> None:
        """Release execution state while preserving delivery recovery state."""
        target = self._target_for(session_id)
        target._sessions.pop(session_id, None)
        target._approvals.pop(session_id, None)
        target._unconsumed_task_grants.pop(session_id, None)

    def cleanup_session(self, session_id: str) -> None:
        """Release all per-session state after a terminal outcome."""
        target = self._target_for(session_id)
        target.cleanup_execution(session_id)
        target._wiki_receipts.pop(session_id, None)
        target._cloud_locked.discard(session_id)

    def wrap_outermost(
        self,
        inner: ToolRuntime,
        identity: SessionIdentity,
        *,
        managed_runtimes: Sequence[ManagedToolRuntime] = (),
    ) -> OutermostToolRuntime:
        """Apply Nika refiners and hooks around a fully composed runtime."""
        return OutermostToolRuntime(self, inner, identity, managed_runtimes)

    def scope(
        self, identity: SessionIdentity, allowed_tools: frozenset[str]
    ) -> ScopedToolRuntime:
        """Bind session identity and return a frozen session-scoped view."""
        target = self._target_for(identity.session_id)
        target.bind_session(identity)
        snapshot = target._session_scopes.get(identity.session_id)
        if snapshot is None:
            visible = target.effective_tools(identity, allowed_tools)
            pinned = target.pinned_for_session(identity) & visible
            snapshot = (visible, pinned)
            target._session_scopes[identity.session_id] = snapshot
        return ScopedToolRuntime(
            target, identity, allowed_tools, visible_names=snapshot[0]
        )

    async def invoke_direct(
        self,
        name: str,
        arguments: Mapping[str, Any],
        session_id: str = "direct",
    ) -> Completed:
        """Validate via JSON Schema airlock and execute a single tool call directly."""
        call = ToolCall(
            call_id="direct_call",
            name=name,
            arguments=json.dumps(dict(arguments), ensure_ascii=False),
            operation_id="op_direct",
        )
        validated, issues = self.validate([call])
        if issues:
            msg = "; ".join(issue.message for issue in issues)
            return Completed(msg, is_error=True)
        outcome = await self.execute(
            validated[0].call,
            validated[0].arguments,
            session_id=session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        if not isinstance(outcome, Completed):
            raise TypeError(f"Expected Completed tool outcome, got {outcome!r}")
        return outcome


class OutermostToolRuntime:
    """Nika-wide validation and hook boundary around a composed runtime."""

    def __init__(
        self,
        parent: NikaToolRuntime,
        inner: ToolRuntime,
        identity: SessionIdentity,
        managed_runtimes: Sequence[ManagedToolRuntime],
    ) -> None:
        self._parent = parent
        self._inner = inner
        self._identity = identity
        self._managed = tuple(managed_runtimes)
        self._catalog: tuple[ToolSpec, ...] = ()
        self._specs: dict[str, ToolSpec] = {}
        self._routes: dict[str, ToolRuntime] = {}
        self._rebuild_routing()

    def _consult_spec_hidden(
        self, runtime: ToolRuntime, spec: ToolSpec
    ) -> bool:
        if self._identity.kind != TaskKind.CONSULT:
            return False
        if spec.effect == ToolEffect.READ_ONLY:
            return False
        if runtime is not self._inner:
            return True
        return not _consult_allowed(self._parent, spec)

    def _find_tool_spec(self, name: str) -> ToolSpec | None:
        spec = self._specs.get(name)
        if spec is not None:
            return spec
        spec = next(
            (
                candidate
                for runtime in (self._inner, *self._managed)
                for candidate in runtime.catalog()
                if candidate.name == name
            ),
            None,
        )
        if spec is not None:
            return spec
        return next(
            (
                candidate
                for candidate in self._parent.catalog()
                if candidate.name == name
            ),
            None,
        )

    def _keep_in_plan_mode(
        self, spec: ToolSpec, orchestration: frozenset[str]
    ) -> bool:
        if spec.effect == ToolEffect.READ_ONLY:
            return True
        if spec.name in orchestration:
            return True
        if spec.name == "bash":
            return True
        actions = self._parent.action_schemas()
        return spec.name in actions and self._parent.has_refiner(spec.name)

    def _rebuild_routing(self) -> None:
        catalog: list[ToolSpec] = []
        specs: dict[str, ToolSpec] = {}
        routes: dict[str, ToolRuntime] = {}
        seen: set[str] = set()
        plan_tainted = bool(
            self._parent.plan_taint_for_task
            and self._parent.plan_taint_for_task(self._identity.task_id)
        )
        plan_orchestration = frozenset(
            {
                "submit_plan",
                "report_task",
                "consult_peer",
                "dispatch_task",
                "message_peer",
            }
        )
        managed = () if plan_tainted else self._managed
        for runtime in (self._inner, *managed):
            for spec in runtime.catalog():
                if plan_tainted and not self._keep_in_plan_mode(
                    spec, plan_orchestration
                ):
                    continue
                if runtime is self._inner and spec.name == "read_tool_result":
                    spec = replace(spec, effect=ToolEffect.READ_ONLY)
                if spec.name in seen:
                    raise ValueError(
                        f"Duplicate tool name '{spec.name}' across tool "
                        "runtimes"
                    )
                seen.add(spec.name)
                if self._consult_spec_hidden(runtime, spec):
                    continue
                catalog.append(spec)
                specs[spec.name] = spec
                routes[spec.name] = runtime
        self._catalog = tuple(catalog)
        self._specs = specs
        self._routes = routes

    def catalog(self) -> Sequence[ToolSpec]:
        return self._catalog

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        validated, issues = validate_calls(calls, self._specs)
        unified = self._parent.unify_action_issues(validated, issues)
        return self._parent.refine_calls(validated), unified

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
        if session_id != self._identity.session_id:
            return Completed(
                f"Session identity mismatch: expected {self._identity.session_id}",
                is_error=True,
            )
        spec = self._find_tool_spec(call.name)
        if spec is not None and (
            spec.name not in _CONSULT_ORCHESTRATION_TOOLS
            or self._routes.get(call.name) is not self._inner
        ):
            consult_veto = _consult_execution_veto(
                self._parent, self._identity, call, spec, arguments
            )
            if consult_veto is not None:
                return consult_veto
        runtime = self._routes.get(call.name)
        if spec is None:
            return Completed(f"Unknown Tool name '{call.name}'", is_error=True)
        if runtime is None:
            return Completed(
                f"Tool '{call.name}' is not permitted for "
                f"{self._identity.specialist}",
                is_error=True,
            )
        veto = await self._parent.run_pre_tool_hook(call, arguments, session_id)
        if veto is not None:
            return veto
        token = _PRE_TOOL_HOOK_ACTIVE.set(True)
        try:
            return await runtime.execute(
                call,
                arguments,
                session_id=session_id,
                turn=turn,
                step=step,
                cancel=cancel,
            )
        finally:
            _PRE_TOOL_HOOK_ACTIVE.reset(token)

    async def start(self) -> None:
        for runtime in self._managed:
            await runtime.start()
        self._rebuild_routing()

    async def close(self) -> None:
        for runtime in reversed(self._managed):
            await runtime.close()
