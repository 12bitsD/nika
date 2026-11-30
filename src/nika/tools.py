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
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Protocol

import jsonschema  # type: ignore[import-untyped]
from nextloop import (
    Completed,
    ToolCall,
    ToolEffect,
    ToolOutcome,
    ToolRegistry,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)
from nextloop.execute.tools import ToolHandler, validate_calls

from .contracts import SessionIdentity, TaskKind

SpecRefiner = Callable[[ToolSpec, Mapping[str, Any]], ToolSpec]
PreToolHook = Callable[
    [str, Mapping[str, Any], str, str], Awaitable[tuple[bool, str]]
]

_PRE_TOOL_HOOK_ACTIVE: ContextVar[bool] = ContextVar(
    "nika_pre_tool_hook_active", default=False
)
WIKI_GIT_LOCK = "wiki_git_lock"
_CONSULT_ORCHESTRATION_TOOLS = frozenset({"consult_peer", "report_task"})


class ManagedToolRuntime(ToolRuntime, Protocol):
    async def start(self) -> None: ...

    async def close(self) -> None: ...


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
    ) -> None:
        self._parent = parent
        self._identity = identity
        self._visible: dict[str, ToolSpec] = {
            spec.name: spec
            for spec in parent.catalog()
            if spec.name in allowed_tools
            and (
                identity.kind != TaskKind.CONSULT
                or spec.effect == ToolEffect.READ_ONLY
                or spec.name in _CONSULT_ORCHESTRATION_TOOLS
                or parent.has_refiner(spec.name)
            )
        }

    def catalog(self) -> Sequence[ToolSpec]:
        """Return only ToolSpecs visible to this session's allowlist."""
        return tuple(self._visible.values())

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        """Validate calls against the scoped catalog and apply dynamic refiners."""
        validated, issues = validate_calls(calls, self._visible)
        return self._parent.refine_calls(validated), issues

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
        self._sessions: dict[str, SessionIdentity] = {}
        self._wiki_receipts: dict[str, list[str]] = {}
        self._cloud_locked: set[str] = set()
        self._approvals: dict[str, dict[str, int]] = {}
        self._pre_tool_hook: PreToolHook | None = None
        self._session_successors: dict[str, NikaToolRuntime] = {}

    def set_pre_tool_hook(self, hook: PreToolHook | None) -> None:
        """Attach an async pre_tool_use hook (returns (allowed, reason))."""
        self._pre_tool_hook = hook

    def register(
        self,
        spec: ToolSpec,
        handler: ToolHandler,
        *,
        refiner: SpecRefiner | None = None,
    ) -> None:
        """Register a tool handler with an optional dynamic ToolSpec refiner."""
        jsonschema.Draft202012Validator.check_schema(spec.parameters)
        self._registry.register(spec, handler)
        if refiner is not None:
            self._refiners[spec.name] = refiner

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

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        """Run JSON Schema validation via nextloop and apply dynamic refiners."""
        validated, issues = self._registry.validate(calls)
        return self.refine_calls(validated), issues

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
        if not _PRE_TOOL_HOOK_ACTIVE.get():
            veto = await self.run_pre_tool_hook(call, arguments, session_id)
            if veto is not None:
                return veto
        return await self._registry.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )

    async def run_pre_tool_hook(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        session_id: str,
    ) -> Completed | None:
        """Run the configured hook and return its veto, if any."""
        if self._pre_tool_hook is None:
            return None
        ident = self.get_identity(session_id)
        spec_name = str(ident.specialist) if ident is not None else ""
        allowed, reason = await self._pre_tool_hook(
            call.name, arguments, session_id, spec_name
        )
        if allowed:
            return None
        return Completed(
            f"[HOOK_VETO] {reason or 'Blocked by pre_tool_use hook'}",
            is_error=True,
        )

    def _session_successor(
        self, session_id: str
    ) -> NikaToolRuntime | None:
        return self._session_successors.get(session_id)

    def handoff_sessions_from(
        self,
        previous: NikaToolRuntime,
        session_ids: Iterable[str] | None = None,
    ) -> None:
        """Move session state and forward late writes from a replaced runtime."""
        if previous is self:
            return
        ids = (
            set(session_ids)
            if session_ids is not None
            else set(
                previous._sessions.keys()
                | previous._approvals.keys()
                | previous._wiki_receipts.keys()
                | previous._cloud_locked
            )
        )
        for session_id in ids:
            identity = previous._sessions.pop(session_id, None)
            if identity is not None and session_id not in self._sessions:
                self._sessions[session_id] = identity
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
            previous._session_successors[session_id] = self

    def bind_session(self, identity: SessionIdentity) -> None:
        """Bind a SessionIdentity for handler role/kind/depth lookups."""
        successor = self._session_successor(identity.session_id)
        if successor is not None:
            successor.bind_session(identity)
            return
        self._sessions[identity.session_id] = identity

    def get_identity(self, session_id: str) -> SessionIdentity | None:
        """Look up the active SessionIdentity for a running session."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.get_identity(session_id)
        return self._sessions.get(session_id)

    def record_wiki_receipt(self, session_id: str, receipt: str) -> None:
        """Record a Git commit receipt to guarantee delivery attachment."""
        successor = self._session_successor(session_id)
        if successor is not None:
            successor.record_wiki_receipt(session_id, receipt)
            return
        self._wiki_receipts.setdefault(session_id, []).append(receipt)

    def get_wiki_receipts(self, session_id: str) -> tuple[str, ...]:
        """Inspect recorded Wiki receipts without consuming them (retry-safe)."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.get_wiki_receipts(session_id)
        return tuple(self._wiki_receipts.get(session_id, ()))

    def pop_wiki_receipts(self, session_id: str) -> tuple[str, ...]:
        """Drain recorded Wiki receipts for a session after settled delivery."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.pop_wiki_receipts(session_id)
        return tuple(self._wiki_receipts.pop(session_id, ()))

    def record_cloud_locked(self, session_id: str) -> None:
        """Mark that a Pocket 409 CLOUD_LOCKED occurred in this session."""
        successor = self._session_successor(session_id)
        if successor is not None:
            successor.record_cloud_locked(session_id)
            return
        self._cloud_locked.add(session_id)

    def is_cloud_locked(self, session_id: str) -> bool:
        """Check Pocket 409 CLOUD_LOCKED flag without consuming it (retry-safe)."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.is_cloud_locked(session_id)
        return session_id in self._cloud_locked

    def pop_cloud_locked(self, session_id: str) -> bool:
        """Consume and return whether this session hit Pocket 409 CLOUD_LOCKED."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.pop_cloud_locked(session_id)
        if session_id in self._cloud_locked:
            self._cloud_locked.discard(session_id)
            return True
        return False

    def grant_approval(
        self, session_id: str, scope: str, *, uses: int = 1
    ) -> None:
        """Grant server-side approval uses for one session and action scope."""
        successor = self._session_successor(session_id)
        if successor is not None:
            successor.grant_approval(session_id, scope, uses=uses)
            return
        normalized_scope = scope.strip()
        if not normalized_scope:
            raise ValueError("Approval scope must be non-empty")
        if uses < 1:
            raise ValueError("Approval uses must be at least 1")
        grants = self._approvals.setdefault(session_id, {})
        grants[normalized_scope] = grants.get(normalized_scope, 0) + uses

    def has_approval(self, session_id: str, scope: str) -> bool:
        """Check exact-scope or wildcard approval without consuming it."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.has_approval(session_id, scope)
        normalized_scope = scope.strip()
        grants = self._approvals.get(session_id, {})
        return grants.get(normalized_scope, 0) > 0 or grants.get("*", 0) > 0

    def consume_approval(self, session_id: str, scope: str) -> bool:
        """Consume one exact-scope approval use, falling back to wildcard."""
        successor = self._session_successor(session_id)
        if successor is not None:
            return successor.consume_approval(session_id, scope)
        normalized_scope = scope.strip()
        grants = self._approvals.get(session_id)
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
                self._approvals.pop(session_id, None)
            return True
        return False

    def cleanup_execution(self, session_id: str) -> None:
        """Release execution state while preserving delivery recovery state."""
        successor = self._session_successor(session_id)
        if successor is not None:
            successor.cleanup_execution(session_id)
            return
        self._sessions.pop(session_id, None)
        self._approvals.pop(session_id, None)

    def cleanup_session(self, session_id: str) -> None:
        """Release all per-session state after a terminal outcome."""
        successor = self._session_successor(session_id)
        if successor is not None:
            successor.cleanup_session(session_id)
            return
        self.cleanup_execution(session_id)
        self._wiki_receipts.pop(session_id, None)
        self._cloud_locked.discard(session_id)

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
        """Bind session identity and return an allowlist-scoped runtime view."""
        self.bind_session(identity)
        return ScopedToolRuntime(self, identity, allowed_tools)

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
        if spec.name in _CONSULT_ORCHESTRATION_TOOLS:
            return False
        return not self._parent.has_refiner(spec.name)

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

    def _rebuild_routing(self) -> None:
        catalog: list[ToolSpec] = []
        specs: dict[str, ToolSpec] = {}
        routes: dict[str, ToolRuntime] = {}
        seen: set[str] = set()
        for runtime in (self._inner, *self._managed):
            for spec in runtime.catalog():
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
        return self._parent.refine_calls(validated), issues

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
