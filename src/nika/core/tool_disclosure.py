"""On-demand tool schema disclosure preserving prefix-cache stability.

Spec / Ownership:
- Projects a fixed minimal outer catalog (name + short description + optional
  `refer`) for non-pinned tools so top-level `tools` never change mid-session.
- Answers empty/`refer` probes and missing-required calls inline as normal tool
  results without executing side effects or consuming protocol corrections.
- Validates complete calls across the whole batch and appends a one-time
  per-session hint listing unfilled optional parameters.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from nextloop import (
    Completed,
    ToolCall,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)
from nextloop.execute.tools import validate_calls

from nika.tool_compact import compact_parameters, short_description

from .tool_actions import (
    ActionSchema,
    action_key,
    action_schema_issues,
    is_zero_arg_tool,
    missing_required_issue_message,
    missing_required_names,
    optional_hint,
    render_schema,
    tool_error,
    validate_types,
)


def _outer_parameters() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "refer": {
                "type": "string",
                "description": "可选：传入动作名或 '*' 查看需要填写的字段",
            }
        },
        "additionalProperties": True,
    }


def _should_disclose(
    spec: ToolSpec,
    actions: ActionSchema | None,
    args: Mapping[str, Any],
    refer: str | None,
    *,
    pinned: bool,
) -> bool:
    if pinned:
        return False
    if refer is not None:
        return True
    return not args and not is_zero_arg_tool(spec, actions)


class DisclosureToolRuntime:
    """Outermost ToolRuntime wrapper providing on-demand schema disclosure."""

    def __init__(
        self,
        inner: ToolRuntime,
        *,
        pinned: Iterable[str] = (),
        action_schemas: Mapping[str, ActionSchema] | None = None,
        hinted: dict[str, set[tuple[str, str]]] | None = None,
        refine: Callable[[tuple[ValidatedCall, ...]], tuple[ValidatedCall, ...]]
        | None = None,
    ) -> None:
        self._inner = inner
        self._raw_pinned = frozenset(pinned)
        self._actions = dict(action_schemas or {})
        self._hinted = hinted if hinted is not None else {}
        self._refine = refine
        self._full: dict[str, ToolSpec] = {}
        self._pinned: frozenset[str] = frozenset()
        self._outer: dict[str, ToolSpec] = {}
        self._sandbox: dict[str, ToolSpec] = {}
        self._catalog: tuple[ToolSpec, ...] = ()
        self._refresh_catalog()

    def _refresh_catalog(self) -> None:
        self._full = {s.name: s for s in self._inner.catalog()}
        self._pinned = self._raw_pinned & self._full.keys()
        self._outer = {
            name: self._project(spec) for name, spec in self._full.items()
        }
        self._sandbox = {
            name: (
                self._outer[name]
                if name in self._pinned
                else replace(spec, parameters=_outer_parameters())
            )
            for name, spec in self._full.items()
        }
        self._catalog = tuple(self._outer.values())

    async def start(self) -> None:
        start_fn = getattr(self._inner, "start", None)
        if callable(start_fn):
            await start_fn()
            self._refresh_catalog()

    async def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            await close_fn()

    def _project(self, spec: ToolSpec) -> ToolSpec:
        if spec.name in self._pinned or spec.name in self._actions:
            return replace(
                spec,
                description=short_description(spec.description),
                parameters=compact_parameters(spec.parameters),
            )
        return replace(
            spec,
            description=short_description(spec.description),
            parameters=_outer_parameters(),
        )

    def catalog(self) -> Sequence[ToolSpec]:
        return self._catalog

    def _type_issue(
        self, call: ToolCall, args: Mapping[str, Any]
    ) -> list[ValidationIssue]:
        type_error = validate_types(
            self._full[call.name], self._actions.get(call.name), args
        )
        if type_error:
            return [ValidationIssue(call.call_id, call.name, type_error)]
        return []

    def _deferred_type_issue(
        self, item: ValidatedCall
    ) -> list[ValidationIssue]:
        args = item.arguments
        if not args or "refer" in args:
            return []
        full = self._full[item.call.name]
        actions = self._actions.get(item.call.name)
        if missing_required_names(full, actions, args):
            if actions is None:
                return []
            msg = missing_required_issue_message(full, actions, args)
            return (
                [ValidationIssue(item.call.call_id, item.call.name, msg)]
                if msg
                else []
            )
        return self._type_issue(item.call, args)

    def _parse_call(
        self, index: int, call: ToolCall, seen: set[str]
    ) -> tuple[ValidatedCall | None, list[ValidationIssue]]:
        cid = call.call_id or f"unidentified_call_{index}"
        if not call.call_id or cid in seen:
            return None, [ValidationIssue(cid, call.name, "Invalid call_id")]
        seen.add(cid)
        if call.name in self._pinned:
            return self._validate_pinned(call)
        checked, issues = validate_calls([call], self._sandbox)
        if issues or not checked:
            return None, list(issues)
        type_issues = self._deferred_type_issue(checked[0])
        if type_issues:
            return None, type_issues
        return checked[0], []

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        validated: list[ValidatedCall] = []
        issues: list[ValidationIssue] = []
        seen: set[str] = set()
        for index, call in enumerate(calls):
            item, call_issues = self._parse_call(index, call, seen)
            issues.extend(call_issues)
            if item is not None:
                validated.append(item)
        if issues:
            return (), tuple(issues)
        final = tuple(validated)
        if self._refine is not None and final:
            final = self._refine(final)
        return final, ()

    def _validate_pinned(
        self, call: ToolCall
    ) -> tuple[ValidatedCall | None, list[ValidationIssue]]:
        full = self._full[call.name]
        actions = self._actions.get(call.name)
        checked, issues = validate_calls([call], {call.name: full})
        if not checked:
            return None, list(issues)
        if actions is not None:
            found = action_schema_issues(full, actions, checked[0].arguments)
            if found:
                return None, [
                    ValidationIssue(call.call_id, call.name, msg)
                    for msg in found
                ]
            return checked[0], []
        if issues:
            return None, list(issues)
        missing = missing_required_names(
            full, None, checked[0].arguments
        )
        if missing:
            names = ", ".join(missing)
            msg = tool_error(
                "MISSING_REQUIRED",
                f"Missing required: {names}",
                hint="请补充必填字段后重试",
            )
            return None, [ValidationIssue(call.call_id, call.name, msg)]
        type_issues = self._type_issue(call, checked[0].arguments)
        if type_issues:
            return None, type_issues
        return checked[0], []

    def _take_hint(
        self, session_id: str, spec: ToolSpec, args: Mapping[str, Any]
    ) -> str:
        actions = self._actions.get(spec.name)
        marker = (spec.name, action_key(actions, args))
        seen = self._hinted.setdefault(session_id, set())
        if marker in seen:
            return ""
        hint = optional_hint(spec, actions, args)
        if not hint:
            return ""
        seen.add(marker)
        return hint

    def _precheck(
        self, spec: ToolSpec, arguments: Mapping[str, Any], *, pinned: bool
    ) -> Completed | dict[str, Any]:
        args = dict(arguments)
        refer_raw = None if pinned else args.pop("refer", None)
        refer = None if refer_raw is None else str(refer_raw)
        actions = self._actions.get(spec.name)
        if _should_disclose(spec, actions, args, refer, pinned=pinned):
            return Completed(render_schema(spec, actions, refer))
        missing_msg = missing_required_issue_message(spec, actions, args)
        if missing_msg:
            return Completed(missing_msg, is_error=True)
        type_error = validate_types(spec, actions, args)
        if type_error:
            return Completed(type_error, is_error=True)
        return args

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
        spec = self._full.get(call.name)
        if spec is None:
            return Completed(f"Unknown Tool: {call.name}", is_error=True)
        is_pinned = call.name in self._pinned
        checked = self._precheck(spec, arguments, pinned=is_pinned)
        if isinstance(checked, Completed):
            return checked
        args: Mapping[str, Any] = checked
        outcome = await self._inner.execute(
            call,
            args,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )
        if (
            not is_pinned
            and isinstance(outcome, Completed)
            and not outcome.is_error
        ):
            hint = self._take_hint(session_id, spec, args)
            if hint:
                return replace(outcome, content=f"{outcome.content}\n\n{hint}")
        return outcome
